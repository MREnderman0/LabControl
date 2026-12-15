"""Background environment inspection in the approved real workspace."""

from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lab_control.deployment.environment import export_report, inspect_environment, plan_repair
from lab_control.deployment.inspection_scope import apply_scope, runtime_configurations
from lab_control.ui.kit import Pill, button, label
from lab_control.ui.pages.environment_summary import (
    LABELS,
    MATERIALS,
    SCOPE,
    ResultCard,
    attention,
    description,
    local_time,
    merge_inspections,
    model_text,
)


class InspectionSignals(QObject):
    progress = Signal(object)
    finished = Signal(object)


class EnvironmentRepairPanel(QWidget):
    storage_requested = Signal()
    report_changed = Signal(object)

    def __init__(self, runtime, parent=None, *, inspector=inspect_environment):
        super().__init__(parent)
        self.runtime, self.inspector = runtime, inspector
        self.report: dict = {}
        self.cancel_event = threading.Event()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="environment-check")
        self.future = None
        self.disposed = False
        self._epoch = 0
        self._scope = ""
        self._expanded = False
        self._preparing = False
        self._refresh_after = False
        self._last_rows: dict[str, QTreeWidgetItem] = {}
        self._index: dict[str, dict] = {}
        self.signals = InspectionSignals()
        self.signals.progress.connect(self._progress)
        self.signals.finished.connect(self._finish)
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.timeout.connect(self._try_quick)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 4)
        layout.setSpacing(9)
        head = QHBoxLayout()
        head.addWidget(label("环境与修复", "heading"))
        head.addStretch()
        self.check_button = button("完整诊断")
        self.quick_button = button("快速检查")
        self.cancel_button = button("取消检查")
        for b in (self.cancel_button, self.check_button, self.quick_button):
            head.addWidget(b)
        layout.addLayout(head)
        summary = QHBoxLayout()
        self.badge = Pill("未检查", "neutral", dot=True)
        summary.addWidget(self.badge)
        self.status = label("检查当前设备的连接条件和采集保存位置。完整诊断还会核对可选组件和安装材料。")
        self.status.setWordWrap(True)
        summary.addWidget(self.status, 1)
        layout.addLayout(summary)
        self.warning = label("", "muted")
        self.warning.setWordWrap(True)
        self.warning.hide()
        layout.addWidget(self.warning)
        self.progress = label("", "muted")
        self.progress.setWordWrap(True)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.cards = QVBoxLayout()
        self.cards.setSpacing(6)
        layout.addLayout(self.cards)
        self.more = button("展开其他待处理项", "link", size="sm")
        self.more.hide()
        layout.addWidget(self.more, 0, Qt.AlignmentFlag.AlignLeft)
        self.all_button = button("其他设备支持与安装材料", "ghost", size="sm")
        self.all_button.setCheckable(True)
        self.all_button.hide()
        layout.addWidget(self.all_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.inspection = QWidget()
        expanded = QVBoxLayout(self.inspection)
        expanded.setContentsMargins(0, 0, 0, 0)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(["检查项", "本机状态", "使用范围", "离线材料", "检查时间"])
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setMinimumHeight(195)
        self.table.header().setStretchLastSection(False)
        self.table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in enumerate((0, 85, 96, 108, 135)):
            if col:
                self.table.setColumnWidth(col, width)
        expanded.addWidget(self.table)
        self.details = QTextBrowser()
        self.details.setFixedHeight(100)
        expanded.addWidget(self.details)
        layout.addWidget(self.inspection)
        self.inspection.hide()
        actions = QHBoxLayout()
        self.plan_button = button("查看修复方案", size="sm")
        self.export_button = button("导出报告", size="sm")
        self.prepare_button = button("准备设备组件", size="sm")
        for b in (self.prepare_button, self.plan_button, self.export_button):
            actions.addWidget(b)
        actions.addStretch()
        layout.addLayout(actions)
        self.foot = label("只检查本机环境。下载、安装和修改保存位置需单独确认。", "muted")
        self.foot.setWordWrap(True)
        layout.addWidget(self.foot)
        self._controls(False)
        self.check_button.clicked.connect(self.start)
        self.quick_button.clicked.connect(self.quick)
        self.cancel_button.clicked.connect(self.cancel)
        self.plan_button.clicked.connect(self.show_plan)
        self.export_button.clicked.connect(self.choose_export)
        self.table.currentItemChanged.connect(self.show_details)
        self.prepare_button.clicked.connect(lambda: self.prepare_components())
        self.all_button.toggled.connect(self._toggle)
        self.more.clicked.connect(self._more)

    def _controls(self, busy):
        self.cancel_button.setVisible(busy)
        self.cancel_button.setEnabled(busy)
        for b in (self.quick_button, self.check_button):
            b.setEnabled(not busy)
        broken = any(i["id"] == "manifest" and i["state"] == "error" for i in self.report.get("items", []))
        self.prepare_button.setEnabled(not busy and not broken)
        self.plan_button.setEnabled(not busy and bool(self.report.get("items")))
        self.export_button.setEnabled(not busy and bool(self.report))

    def startup_warning(self, message):
        self.warning.setText(message)
        self.warning.show()

    def schedule_quick(self, delay=1200):
        if not self.disposed and not self._preparing and not self._scope:
            self.idle.start(delay)

    def _try_quick(self):
        if self.disposed or self._scope or self._preparing:
            return
        runtime = self.runtime
        if getattr(runtime, "closed", False):
            return
        discovery = getattr(runtime, "discovery", None)
        scan = getattr(discovery, "future", None)
        # Never acquire the discovery/session locks here. The desktop owns the
        # cached status snapshot. Discovery and connection always take precedence.
        if (
            (scan is not None and not scan.done())
            or getattr(discovery, "connection_batch_active", False)
            or getattr(getattr(runtime, "sessions", None), "maintenance_active", False)
            or any(
                s.get("connectionState") == "connecting"
                for s in getattr(self.window(), "states", {}).values()
            )
        ):
            self.schedule_quick()
            return
        self.quick()

    def storage_changed(self, _message: str, success: bool):
        if success and not self.disposed:
            if self._scope:
                self._refresh_after = True
            else:
                self.schedule_quick(1)

    def prepare_components(self, component=None):
        from lab_control.ui.pages.component_preparation import show_preparation

        if self.disposed or self._preparing:
            return
        self.idle.stop()
        if self._scope:
            self.cancel_event.set()
            self._epoch += 1
            self._scope = ""
            if self._previous and not self.report.get("items"):
                self.show_report(self._previous)
            else:
                self.show_report(dict(self.report, state="cancelled", inspection_complete=False))
        self._preparing = True
        self.progress.hide()
        try:
            show_preparation(self.runtime, self, component=component, on_report=self.reconcile)
        except (ValueError, KeyError, OSError) as exc:
            self.startup_warning(f"无法读取组件信息，请重新诊断。{exc}")
        finally:
            self._preparing = False
            self._summarize()

    def start(self):
        if self._scope == "quick" and not self._preparing and not self.disposed:
            # Explicit diagnosis supersedes the idle pass. Late signals carry its old epoch.
            self.cancel_event.set()
            self._scope = ""
        self._begin("full")

    def quick(self):
        self._begin("quick")

    def _begin(self, scope):
        if self.disposed or self._scope or self._preparing:
            return
        self.idle.stop()
        self._refresh_after = False
        self._epoch += 1
        epoch = self._epoch
        self._scope = scope
        cancel = self.cancel_event = threading.Event()
        self._previous = self.report
        self.report = {"state": "running", "scope": scope, "items": []}
        self._controls(True)
        self.badge.set("检查中", "info")
        self.status.setText(f"正在进行{SCOPE[scope]}，设备扫描和连接可继续。")
        self.progress.setText("读取设备清单和当前保存位置…")
        self.progress.show()
        self._clear_cards()
        self.details.clear()
        self.all_button.setChecked(False)
        self.all_button.hide()
        self.more.hide()
        runtime, inspector = self.runtime, self.inspector

        def submit_progress(report):
            if not self.disposed and not cancel.is_set():
                self.signals.progress.emit((epoch, report))

        def work():
            result: dict
            try:
                root = runtime.repository.root
                sources: dict = {}
                configs = runtime_configurations(runtime, sources=sources)
                if cancel.is_set():
                    result = {"state": "cancelled", "items": []}
                else:
                    result = inspector(
                        root,
                        configs,
                        data_root=getattr(runtime.repository, "data_root", root / "data"),
                        scope=scope,
                        lan=runtime.hardware and runtime.lan_settings.enabled,
                        cancel=cancel,
                        progress=submit_progress,
                    )
                    apply_scope(result, sources)
            except Exception as exc:
                result = {
                    "schema_version": 1,
                    "kind": "environment_inspection",
                    "state": "error",
                    "error": str(exc),
                    "executor_available": False,
                }
            if not self.disposed:
                self.signals.finished.emit((epoch, result))

        self.future = self.executor.submit(work)

    def cancel(self):
        self.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.status.setText("正在取消检查，保留已完成的结果…")

    def _progress(self, event):
        epoch, report = event
        if epoch != self._epoch or not self._scope or self.disposed:
            return
        self.report = report
        items = report.get("items", [])
        if items:
            last = items[-1]
            stage = "正在核对 Windows 组件…" if last["id"] == "storage" else last["title"]
            self.progress.setText(f"已检查 {len(items)} 项　·　{stage}")
            # Keep  the view incremental. Only appended rows are built during progress.
            self._rows(items, final=False)

    def _finish(self, event):
        epoch, report = event
        if epoch == self._epoch and not self.disposed:
            self.completed(report)

    def completed(self, report):
        if self.disposed:
            return
        report = dict(report)
        if report.get("state") == "error" and not report.get("items"):
            report["items"] = self.report.get("items", [])
        report.setdefault("scope", self._scope or "full")
        if self._scope == "quick" and report.get("state") == "complete" and self._previous.get("items"):
            # Keep prior issues visible, but never carry a green hardware verdict
            # into a pass which did not verify the current device binding.
            checked = {
                i["id"]: dict(i, previous_check=True)
                for i in self._previous["items"]
                if not i.get("deferred") and i["state"] not in {"ok", "not_required"}
            }
            report["items"] = [
                checked[i["id"]]
                if i.get("deferred")
                and i["id"] in checked
                and checked[i["id"]].get("registered_models") == i.get("registered_models")
                else i
                for i in report.get("items", [])
            ]
        self._scope = ""
        self._previous = {}
        self.show_report(report)
        if self._refresh_after:
            self._refresh_after = False
            self.schedule_quick(1)

    def reconcile(self, report):
        if not self.disposed:
            self.show_report(merge_inspections(self.report, {"scope": "selected", **report}))

    def show_report(self, report):
        if self.disposed:
            return
        self.report = copy.deepcopy(report)
        self.report.setdefault("scope", "full")
        self.report["repair_plan"] = plan_repair(self.report)
        self.progress.hide()
        self._controls(False)
        self._rows(self.report.get("items", []), final=True)
        self._expanded = False
        self._summarize()  # Paint once, after a complete or partial result.
        self.report_changed.emit(self.report)

    def _rows(self, items, *, final):
        selected = self.table.currentItem()
        self._index = {item["id"]: item for item in items}
        if final:
            for key in self._last_rows.keys() - self._index.keys():
                removed = self._last_rows.pop(key)
                if removed is selected:
                    selected = None
                self.table.takeTopLevelItem(self.table.indexOfTopLevelItem(removed))
        for item in items:
            key = item["id"]
            row = self._last_rows.get(key)
            if row is not None and not final:
                continue
            if row is None:
                row = QTreeWidgetItem()
                row.setData(0, Qt.ItemDataRole.UserRole, key)
                self._last_rows[key] = row
                self.table.addTopLevelItem(row)
            material = item.get("payload", {}).get("state", "not_applicable")
            for col, text in enumerate(
                (
                    item["title"],
                    LABELS.get(item["state"], "待核实"),
                    "本机需要" if item.get("required", True) else "按需选用",
                    MATERIALS.get(material, "待核实"),
                    local_time(item) or local_time(self.report),
                )
            ):
                row.setText(col, text)
            row.setToolTip(0, item["title"])
            row.setToolTip(1, item["reason"])
        if final:
            actions = attention(items)
            if items and (selected is None or (actions and self.report.get("last_scope") != "selected")):
                selected = self._last_rows[(actions or items)[0]["id"]]
            if selected:
                self.table.setCurrentItem(selected)
            self.show_details()

    def _toggle(self, opened):
        self.inspection.setVisible(opened)
        total = len(self.report.get("items", []))
        self.all_button.setText("收起检查明细" if opened else f"展开检查明细与安装材料　·　{total} 项")
        current = self.table.currentItem()
        if opened and current:
            self.table.scrollToItem(current)

    def _clear_cards(self):
        while self.cards.count():
            part = self.cards.takeAt(0)
            if part is None:
                break
            widget = part.widget()
            if widget:
                widget.hide()
                widget.deleteLater()

    def _more(self):
        self._expanded = not self._expanded
        self._summarize()

    def _summarize(self):
        self._clear_cards()
        report = self.report
        if not report:
            return
        items = report.get("items", [])
        scope = report.get("last_scope", report.get("scope", "full"))
        issues = attention(items)
        required = [i for i in items if i.get("required", True)]
        optional = len(items) - len(required)
        postponed = sum(bool(i.get("deferred")) for i in required)
        self._toggle(self.all_button.isChecked())
        self.all_button.setVisible(bool(items))
        state = report.get("state")
        unavailable = any(i["id"] == "storage" and i["state"] in {"missing", "error"} for i in issues)
        if state == "error":
            self.badge.set("未完成", "err")
            error = report.get("error") or next(
                (i["reason"] for i in issues if i["state"] == "error"), "请重试检查"
            )
            self.status.setText("检查失败，未核实的项目不能作为安装依据。" + str(error)[:155])
        elif state == "cancelled":
            self.badge.set("已取消", "neutral")
            self.status.setText("检查已取消，仅保留已检查项目。")
        elif unavailable:
            self.badge.set("保存受限", "err")
            self.status.setText("请先恢复采集目录或更换保存位置。设备连接和监测可继续。")
        elif issues:
            self.badge.set(f"{len(issues)} 项待处理", "warn")
            self.status.setText("请核对下方项目。未使用的设备支持和安装材料已收起。")
        elif not required or postponed:
            self.badge.set("待核实", "info")
            self.status.setText(
                "快速检查未加载驱动。需要核对设备接口时，请点击“完整诊断”。"
                if postponed
                else "尚无已核实的必需项，请运行完整诊断。"
            )
        else:
            self.badge.set("检查通过", "ok")
            self.status.setText("当前无需修复。已检查的必需项未见异常，尚未执行安装或修复。")
        self.more.setVisible(len(issues) > 3)
        self.more.setText("收起待办" if self._expanded else f"展开其余 {max(0, len(issues) - 3)} 项")
        for index, item in enumerate(issues if self._expanded else issues[:3]):
            self._action_card(item, index == 0)
        if state == "complete":
            verified = [i for i in required if i["state"] == "ok"]
            for item in verified:
                if item["id"] == "storage":
                    self.cards.addWidget(ResultCard("采集保存位置", item["reason"], "可写", "ok"))
            if unavailable and any(i["id"] == "inventory-storage" for i in verified):
                self.cards.addWidget(
                    ResultCard("库存与日志", "本机应用目录可用，与采集位置分开检查。", "可写", "ok")
                )
            affected = {
                m for item in issues for m in item.get("problem_models", item.get("registered_models", ()))
            }
            confirmed = sorted({m for item in verified for m in item.get("registered_models", ())} - affected)
            if confirmed:
                names = model_text({"registered_models": confirmed, "state": "ok"})
                self.cards.addWidget(ResultCard("已核实的设备组件", names, "已检测", "ok"))
        timing = local_time(report)
        sources = report.get("sources", {})
        historical = sources.get("history_excluded", 0)
        conflicts = sources.get("identity_conflicts", 0)
        self.foot.setText(
            "　·　".join(
                filter(
                    None,
                    [
                        SCOPE.get(scope, "检查"),
                        timing,
                        f"按需选用 {optional} 项" if optional else "",
                        f"未计入历史记录 {historical} 条" if historical else "",
                        f"另有身份冲突 {conflicts} 条，请在设备池核对" if conflicts else "",
                        f"待完整诊断 {postponed} 项" if postponed else "",
                        "环境检查不验证仪器通信" if scope != "selected" else "其他项目沿用其原检查时间",
                    ],
                )
            )
        )

    def _action_card(self, item, primary):
        key = item["id"]
        state = item["state"]
        title = model_text(item) or {"serial-interface": "串口转接器", "gpib-interface": "GPIB 控制器"}.get(
            key, item["title"]
        )
        if key == "msvc-runtime":
            # A shared prerequisite can also be declared by a specific model.
            # Keep model names in the details so this never looks like a device fault.
            title = "Microsoft Visual C++ x64 运行库"
        if key == "storage":
            action = "更换保存位置"
        elif key == "manifest":
            action = "重新检查"
        elif item.get("scope") in {"common", "model"} and state not in {"error", "incompatible"}:
            action = "核对组件" if state == "unknown" else "查看处理办法"
        else:
            action = "查看详情"
        card = ResultCard(
            title,
            ("上次检查 · " if item.get("previous_check") else "") + description(item),
            "低于要求" if key == "msvc-runtime" and state == "incompatible" else LABELS.get(state, "待核实"),
            "err" if state == "error" or key == "storage" and state == "missing" else "warn",
            action,
            primary=primary,
        )
        if key == "storage":
            card.action.clicked.connect(lambda: self.storage_requested.emit())
        elif key == "manifest":
            card.action.clicked.connect(self.start)
        elif action == "查看详情":
            card.action.clicked.connect(lambda: self._locate(key))
        else:
            card.action.clicked.connect(lambda: self.prepare_components(key))
        self.cards.addWidget(card)

    def _locate(self, key):
        self.all_button.setChecked(True)
        self.table.setCurrentItem(self._last_rows[key])
        self.table.setFocus()
        self.table.scrollToItem(self._last_rows[key])

    def show_details(self, *_args):
        selected = self.table.currentItem()
        item = self._index.get(selected.data(0, Qt.ItemDataRole.UserRole)) if selected else None
        if not item:
            self.details.clear()
            return
        lines = [item["title"] + "　·　" + item["reason"]]
        if models := model_text(item):
            lines.append(("涉及型号　" if item.get("problem_models") else "已登记型号　") + models)
        if item.get("partial_group"):
            lines.append("本次只复查所选驱动，其他接口保留原有结果，未检查的接口仍需单独核实。")
        if item["id"] == "storage" and self.report.get("data_root"):
            lines.append("采集位置　" + self.report["data_root"])
        if item["state"] not in ("ok", "not_required"):
            lines.append("处理建议　" + item["action"])
        payload = item.get("payload", {})
        if payload and payload["state"] != "not_applicable":
            lines.append(
                "离线材料　" + MATERIALS.get(payload["state"], "待核实") + " " + str(payload.get("path", ""))
            )
        if item.get("requires_admin"):
            lines.append(
                "安装可能需要管理员权限" + ("，可能需要重启" if item.get("reboot", "no") != "no" else "")
            )
        self.details.setPlainText("\n".join(lines))

    def show_plan(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("环境修复方案")
        dialog.resize(760, 480)
        layout = QVBoxLayout(dialog)
        browser = QTextBrowser()
        plan = plan_repair(self.report)
        lines = [
            "检查未完成，以下仅包含已检查项目。"
            if not plan["inspection_complete"]
            else "下列建议尚未执行。打开安装程序前会重新核对。"
        ]
        visible = {i["id"] for i in attention(self.report.get("items", []))}
        for item in plan["actions"]:
            if item["id"] not in visible:
                continue
            lines.extend(["", item["title"], item["reason"], "建议　" + item["action"]])
            if item["payload"]["state"] not in {"not_applicable", "not_checked"}:
                lines.append("离线材料　" + MATERIALS.get(item["payload"]["state"], "待核实"))
            if item["requires_admin"]:
                lines.append("安装可能需要管理员权限")
        if not plan["actions"]:
            lines.append("已检查项目暂无修复建议。")
        browser.setPlainText("\n".join(lines))
        layout.addWidget(browser)
        dialog.exec()
        dialog.deleteLater()

    def save_report(self, path: Path):
        value = copy.deepcopy(self.report)
        value["repair_plan"] = plan_repair(value)
        export_report(value, path)

    def choose_export(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出环境检查报告", "environment-report.json", "JSON (*.json)"
        )
        if path:
            try:
                self.save_report(Path(path))
                self.foot.setText("报告已导出　" + path)
            except OSError as exc:
                self.foot.setText("导出失败　" + str(exc))

    def shutdown(self):
        self.disposed = True
        self.idle.stop()
        self.cancel_event.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
