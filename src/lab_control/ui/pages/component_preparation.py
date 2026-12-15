"""User-directed checks, material preparation and vendor installation."""

from __future__ import annotations

import html
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lab_control.deployment.catalog import load_manifest, recommended_components, user_cache
from lab_control.deployment.environment import inspect_environment
from lab_control.deployment.inspection_scope import runtime_configurations
from lab_control.deployment.materials import (
    check_file,
    component_closure,
    prepare_components,
    safe_relative,
    sources,
    verify_component,
)
from lab_control.ui.kit import Pill, button, label, style_button
from lab_control.ui.pages._component_jobs import run_job
from lab_control.ui.styles import tokens
from lab_control.ui.widgets.workspace_combo import WorkspaceComboBox


def _verified_installer(component, cancel):
    cache = user_cache()
    verified = verify_component(component, (cache,), cancel)
    if verified["state"] != "verified":
        raise ValueError(verified.get("error") or verified.get("reason") or "安装材料未通过校验")
    entry = component["installer_entry"]
    path = cache / safe_relative(entry)
    expected = next((m for m in component.get("archive_members", []) if m["path"] == entry), component)
    check_file(path, expected, cancel)
    return path


def _material(component):
    if not (component.get("filename") and component.get("size") and component.get("sha256")):
        return "版本或材料待核实"
    return "可在线获取" if sources(component) else "需提供离线材料"


class PreparationSignals(QObject):
    inspected = Signal(object)
    progress = Signal(object)
    finished = Signal(object)


class ComponentPreparationPanel(QWidget):
    def __init__(
        self,
        runtime,
        parent=None,
        *,
        preparer=prepare_components,
        inspector=inspect_environment,
        launcher=None,
        on_report=None,
        first_run=False,
    ):
        super().__init__(parent)
        self.runtime, self.preparer, self.inspector = runtime, preparer, inspector
        self.launcher = launcher or (lambda path: os.startfile(str(path)))
        self.on_report = on_report
        self.manifest = load_manifest()
        self.catalog = {c["id"]: c for c in self.manifest["components"]}
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="component-prepare")
        self.cancel_event = threading.Event()
        self.future = None
        self.disposed = False
        self.installing = False
        self._opened = ""
        self._reserved = False
        self._operation = ""
        self._ids: tuple[str, ...] = ()
        self._frozen: set[str] = set()
        self._incomplete: set[str] = set()
        self.results: dict = {}
        self.inspections: dict = {}
        # Keep the signal source alive independently while a cancelled worker winds down.
        self.signals = PreparationSignals()
        self.signals.progress.connect(self.update_item)
        self.signals.inspected.connect(self.inspected)
        self.signals.finished.connect(self.completed)
        configs = runtime_configurations(runtime)
        selected, self.recommended = recommended_components(self.manifest, configs)
        self.related = set(self.recommended)
        if first_run and not configs:
            selected.discard("rs-visa")
            self.related.add("rs-visa")
        for key in self.recommended:
            self.related.update(self.catalog[key].get("members", []))
        self._build(selected)
        self._filter()
        self._focus(next(iter(self.selected()), ""))
        self.selection_status()
        if first_run and not configs:
            self.status.setText(
                "可以直接进入工作台。当前没有登记设备，使用 USB 或 LAN 仪器时可选 VISA。只检查不会下载或安装。"
            )

    def _build(self, selected):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(label("设备组件", "title"))
        self.summary = Pill("待检查", "neutral", dot=True)
        header.addWidget(self.summary)
        header.addStretch()
        self.more = button("查看全部组件", "ghost", size="sm")
        self.more.setCheckable(True)
        self.more.toggled.connect(self._filter)
        header.addWidget(self.more)
        layout.addLayout(header)
        self.status = label()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.device_choice = WorkspaceComboBox()
        self.device_choice.addItem("按设备或接口添加组件", [])
        from lab_control.instruments.devices.catalog import load_definitions

        for definition in load_definitions().values():
            self.device_choice.addItem(definition.documentation.title, list(definition.deployment_components))
        for title, keys in (
            ("通用 VISA 设备（USB / LAN）", ["rs-visa"]),
            ("GPIB 接口（另需核对控制器型号）", ["rs-visa", "gpib-interface"]),
            ("串口接口（另需核对转换器型号）", ["serial-interface"]),
        ):
            self.device_choice.addItem(title, keys)
        self.device_choice.currentIndexChanged.connect(self.choose_device)
        layout.addWidget(self.device_choice)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(["组件", "材料版本", "本机与材料状态"])
        self.table.setMinimumHeight(142)
        self.table.setIndentation(16)
        self.table.setColumnWidth(0, 304)
        self.table.setColumnWidth(1, 150)
        self.rows = {}
        self.groups = {}
        for scope, title in (("common", "运行库与接口"), ("model", "型号专用组件")):
            self.groups[scope] = self._group(self.table, title)
        member_groups = {}
        for c in self.catalog.values():
            if c.get("members"):
                group = self._group(self.groups[c["scope"]], c["name"])
                self.groups[c["id"]] = group
                member_groups.update(dict.fromkeys(c["members"], group))
        for key, c in self.catalog.items():
            if c.get("members"):
                continue
            row = QTreeWidgetItem(
                member_groups.get(key, self.groups[c["scope"]]),
                [
                    c["name"],
                    c["version"] or "待核实",
                    ("推荐选用 · " if key in self.recommended and key not in selected else "待检查 · ")
                    + _material(c),
                ],
            )
            row.setToolTip(0, c["name"])
            row.setData(0, Qt.ItemDataRole.UserRole, key)
            row.setCheckState(0, Qt.CheckState.Checked if key in selected else Qt.CheckState.Unchecked)
            self.rows[key] = row
        self.table.expandAll()
        layout.addWidget(self.table, 1)
        self.details = QTextBrowser()
        self.details.setOpenExternalLinks(True)
        self.details.setMaximumHeight(108)
        layout.addWidget(self.details)
        buttons = QHBoxLayout()
        self.offline_button = button("从离线目录准备")
        self.cancel_button = button("取消本次任务")
        self.prepare_button = button("准备所选材料")
        self.install_button = button("打开安装向导")
        self.recheck_button = button("检查所选组件")
        buttons.addWidget(self.offline_button)
        buttons.addStretch()
        for widget in (self.cancel_button, self.prepare_button, self.install_button, self.recheck_button):
            buttons.addWidget(widget)
        layout.addLayout(buttons)
        self.prepare_button.clicked.connect(self.prepare)
        self.offline_button.clicked.connect(self.choose_offline)
        self.cancel_button.clicked.connect(self.cancel_preparation)
        self.install_button.clicked.connect(self.install)
        self.recheck_button.clicked.connect(self.recheck)
        self.table.currentItemChanged.connect(self.show_details)
        self.table.itemChanged.connect(self.selection_changed)

    @staticmethod
    def _group(parent, name):
        group = QTreeWidgetItem(parent, [name])
        # No "check all" for an interface family: these are alternative controllers.
        group.setFlags(group.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        return group

    def _filter(self):
        show_all = self.more.isChecked()
        keep = self.related.union(self.selected())
        self.more.setText("只看相关组件" if show_all else f"查看全部 {len(self.rows)} 项")
        for key, row in self.rows.items():
            row.setHidden(not show_all and key not in keep)
        for group in reversed(self.groups.values()):
            group.setHidden(all(group.child(i).isHidden() for i in range(group.childCount())))
        if self.current_id() not in keep and not show_all:
            self._focus(next(iter(self.selected()), ""))

    def _focus(self, key):
        if key in self.rows:
            row = self.rows[key]
            row.setHidden(False)
            parent = row.parent()
            while parent:
                parent.setHidden(False)
                parent.setExpanded(True)
                parent = parent.parent()
            self.table.setCurrentItem(row)
            self.table.scrollToItem(row)
        self.show_details()

    def selected(self):
        return [key for key, row in self.rows.items() if row.checkState(0) == Qt.CheckState.Checked]

    def choose_device(self, index):
        if index > 0 and not self.busy() and not self.installing:
            self._add(self.device_choice.itemData(index) or ())
            with QSignalBlocker(self.device_choice):
                self.device_choice.setCurrentIndex(0)

    def _add(self, keys, *, replace=False):
        selected = set() if replace else set(self.selected())
        if replace:
            self.related.clear()
        alternatives = []
        added: list[str] = []
        for key in keys:
            c = self.catalog[key]
            if c.get("members"):
                alternatives.extend(c["members"])
                continue
            added.extend(item["id"] for item in component_closure([key], self.manifest))
        selected.update(added)
        self.related.update([*alternatives, *added])
        self._set_checked(selected)
        self._filter()
        self._focus(next(iter(alternatives or added), ""))
        self.selection_status()
        if alternatives:
            self.status.setText("按实际控制器勾选对应的驱动。未勾选的备选套件不会下载。")
        elif not added:
            self.status.setText("该型号无需另选驱动。可按实际连接接口添加组件。")

    def _set_checked(self, selected):
        with QSignalBlocker(self.table):
            for key, row in self.rows.items():
                row.setCheckState(0, Qt.CheckState.Checked if key in selected else Qt.CheckState.Unchecked)

    def selection_changed(self, row, column):
        if column != 0:
            return
        key = row.data(0, Qt.ItemDataRole.UserRole)
        if key not in self.rows:
            return
        if self._opened or (self.busy() and self._operation != "install"):
            self._set_checked(self._frozen)
            return
        if row.checkState(0) == Qt.CheckState.Checked:
            self.related.add(key)
            for dependency in self.catalog[key].get("dependencies", []):
                self.rows[dependency].setCheckState(0, Qt.CheckState.Checked)
        else:
            for other, component in self.catalog.items():
                if key in component.get("dependencies", []):
                    self.rows[other].setCheckState(0, Qt.CheckState.Unchecked)
            if self.busy() and key in self._ids:
                self.cancel_preparation()
        self.selection_status()

    def selection_status(self):
        if self.busy() or self.installing:
            return
        components = [self.catalog[key] for key in self.selected()]
        total = sum(c.get("size") or 0 for c in components)
        manual = sum(_material(c) != "可在线获取" for c in components)
        note = f"其中 {manual} 项需手动提供或核实。" if manual else ""
        self.status.setText(
            f"已选 {len(components)} 项，材料合计约 {total / 1048576:.1f} MiB。{note}"
            "先检查本机，再按需准备材料。只检查不会下载或安装。"
        )
        self.show_details()

    def current_id(self):
        row = self.table.currentItem()
        return row.data(0, Qt.ItemDataRole.UserRole) if row else ""

    def _installable(self, key):
        return (
            key in self.selected()
            and key not in self._incomplete
            and self.catalog[key].get("installer_entry")
            and self.results.get(key, {}).get("state") == "prepared"
            and self.inspections.get(key, {}).get("state") == "missing"
        )

    def _buttons(self):
        busy = self.busy()
        idle = not busy and not self.installing
        ids = self.selected()
        ready = sum(self.inspections.get(key, {}).get("state") == "ok" for key in ids)
        missing = sum(self.inspections.get(key, {}).get("state") == "missing" for key in ids)
        incompatible = sum(self.inspections.get(key, {}).get("state") == "incompatible" for key in ids)
        unverified = len(ids) - ready - missing - incompatible
        counts = [f"已选 {len(ids)}"]
        if ready:
            counts.append(f"已具备 {ready}")
        if missing:
            counts.append(f"缺失 {missing}")
        if incompatible:
            counts.append(f"不符合要求 {incompatible}")
        if unverified:
            counts.append(f"待检查或核实 {unverified}")
        self.summary.set(
            "  ·  ".join(counts),
            "warn" if missing or incompatible else "ok" if ids and ready == len(ids) else "neutral",
        )
        self.table.setEnabled(idle)
        self.device_choice.setEnabled(idle)
        self.more.setEnabled(idle)
        self.offline_button.setEnabled(idle and bool(ids))
        self.cancel_button.setVisible(busy)
        self.cancel_button.setEnabled(busy and not self.cancel_event.is_set())
        self.prepare_button.setEnabled(idle and bool(ids))
        offline_only = bool(ids) and all(not sources(self.catalog[k]) for k in ids)
        self.prepare_button.setText("使用本机缓存" if offline_only else "准备所选材料")
        enabled = idle and bool(self._installable(self.current_id()))
        self.install_button.setEnabled(enabled)
        self.install_button.setVisible(enabled)
        self.recheck_button.setEnabled(not busy and (bool(ids) or bool(self._opened)))
        self.recheck_button.setText("已关闭向导，复查此项" if self._opened else "检查所选组件")
        for widget, primary in (
            (self.install_button, enabled),
            (self.offline_button, not enabled and missing and offline_only and not self._opened),
            (self.prepare_button, not enabled and missing and not offline_only and not self._opened),
            (self.recheck_button, not enabled and (not missing or bool(self._opened))),
        ):
            style_button(widget, "primary" if primary else "")

    def show_details(self, *_args):
        self._buttons()
        key = self.current_id()
        if key not in self.catalog:
            self.details.clear()
            return
        c = self.catalog[key]
        result, item = self.results.get(key, {}), self.inspections.get(key, {})
        parts = [f"<b>{html.escape(c['name'])}</b>"]
        for text in (result.get("error"), item.get("reason")):
            if text:
                parts.append(html.escape(str(text)))
        if key == "msvc-runtime" and item.get("state") == "incompatible":
            parts.append(html.escape(item.get("action") or "请在维护时更新 VC++ x64 运行库。"))
            if result.get("state") != "prepared":
                parts.append("点击“准备所选材料”可缓存已核验的更新包，不会启动安装。")
        elif item.get("state") in {"unknown", "incompatible"} and c.get("installer_entry"):
            parts.append("无法确认需要安装，请保留现有版本并核对兼容性。")
        if result.get("state") == "prepared":
            if c.get("installer_entry") and item.get("state") == "missing":
                parts.append("材料已校验。打开厂商向导后，设备连接与扫描将暂停。")
            elif not c.get("installer_entry") and item.get("state") != "ok":
                parts.append(html.escape(c.get("manual_steps", "")))
            if result.get("path"):
                parts.append("已校验材料 · " + html.escape(str(result["path"])))
        elif item.get("state") == "ok":
            parts.append("已检测到兼容组件，无需再准备材料。")
        elif _material(c) == "需提供离线材料":
            parts.append("没有在线来源。选择包含以下文件的离线目录，按清单校验后使用。")
            parts.append(html.escape(f"{c['filename']}  ·  {c['size']} 字节  ·  SHA256 {c['sha256']}"))
        elif _material(c) == "版本或材料待核实":
            parts.append("版本或校验信息尚未确认，请核对厂商说明。")
        elif item.get("state") not in {"unknown", "incompatible", "error"}:
            parts.append("准备时优先使用已校验的缓存，缺少时从官方来源下载。")
            if folder := c.get("cache_subdirectory"):
                parts.append("离线目录中应包含 " + html.escape(folder + "/" + c["filename"]))
        labels = {"official-domestic": "官方国内下载", "official-direct": "官方直连下载"}
        links = [(s["url"], labels.get(s["kind"], s["kind"])) for s in sources(c)]
        if c.get("source_page"):
            links.append((c["source_page"], "官方说明"))
        parts.append(
            "　".join(
                f'<a style="color:{tokens.INFO}" href="{html.escape(url, quote=True)}">{html.escape(text)}</a>'
                for url, text in links
            )
        )
        parts.append(html.escape(c["purpose"]))
        self.details.setHtml("<br>".join(filter(None, parts)))

    def busy(self):
        return self.future is not None

    def cancel_preparation(self):
        if self.busy():
            self.cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.status.setText("正在取消，已完成的检查结果与材料会保留。")

    def prepare(self):
        self._start("prepare", self.selected())

    def choose_offline(self):
        if self.busy() or self.installing:
            return
        path = QFileDialog.getExistingDirectory(self, "选择离线材料目录")
        if path:
            self._start("prepare", self.selected(), offline=Path(path))

    def install(self):
        key = self.current_id()
        if self._installable(key):
            self._start("install", [key])

    def recheck(self):
        if self.busy():
            return
        self._start("inspect", [self._opened] if self._opened else self.selected())

    def _start(self, operation, ids, offline=None):
        if self.disposed or self.busy() or (self.installing and operation != "inspect"):
            return
        if not ids:
            self.status.setText("请先按设备或接口选择组件。")
            return
        try:
            configs = runtime_configurations(self.runtime)
            root = self.runtime.repository.root
            data_root = getattr(self.runtime.repository, "data_root", root)
            if operation == "install" or (
                operation == "prepare" and any(self.catalog[k]["detection"].get("runtime_files") for k in ids)
            ):
                self.runtime.begin_maintenance()
                self._reserved = True
        except Exception as exc:
            self.status.setText(str(exc))
            return
        self._opened = ""
        self._operation = operation
        self.installing = operation == "install"
        self._ids = tuple(ids)
        self._frozen = set(self.selected())
        self.cancel_event = threading.Event()
        names = self.catalog[ids[0]]["name"] + (f" 等 {len(ids)} 项" if len(ids) > 1 else "")
        self.status.setText(
            {
                "prepare": f"正在检查 {names}，仅准备缺少的材料…",
                "install": f"正在复查 {names} 并校验安装程序，扫描与连接已暂停…",
                "inspect": f"正在检查 {names}…",
            }[operation]
        )
        signals = self.signals
        job = partial(
            run_job,
            operation=operation,
            ids=self._ids,
            catalog=self.catalog,
            root=root,
            data_root=data_root,
            configs=configs,
            inspector=self.inspector,
            preparer=self.preparer,
            verify=_verified_installer,
            cancel=self.cancel_event,
            signals=signals,
            offline=offline,
        )

        def work():
            try:
                result = job()
            except Exception as exc:
                result = {"state": "error", "error": str(exc)}
            signals.finished.emit(result)

        try:
            self.future = self.worker.submit(work)
        except RuntimeError as exc:
            self._release()
            self.installing = False
            self.status.setText(str(exc))
        self._buttons()

    def inspected(self, report):
        if self.disposed:
            return
        if report.get("state", "complete") == "complete":
            self._incomplete.difference_update(self._ids)
        else:
            self._incomplete.update(self._ids)
        items = {item["id"]: item for item in report.get("items", [])}
        for key in self._ids:
            item = items.get(key)
            if item is None and report.get("state") == "cancelled":
                continue
            if not item or not item.get("state"):
                item = {"state": "error", "reason": report.get("error", "没有取得检查结果")}
            self.inspections[key] = item
            self._render_row(key)
        if self.on_report:
            self.on_report(report)

    def update_item(self, result):
        if self.disposed:
            return
        key = result["id"]
        if key not in self.rows:
            return
        current = self.results.get(key, {})
        if result["state"] != "detected" or current.get("state") != "prepared":
            self.results[key] = result
        self._render_row(key)
        if result["state"] == "downloading":
            if not self.cancel_event.is_set():
                self.status.setText("正在下载 " + self.catalog[key]["name"] + " · " + self.rows[key].text(2))
        elif key == self.current_id():
            self.show_details()

    def _render_row(self, key):
        row, item, result = self.rows[key], self.inspections.get(key, {}), self.results.get(key, {})
        state = result.get("state")
        text = {
            "ok": "已检测到兼容组件，设备未验收",
            "unknown": "安装状态待核实",
            "missing": "未检测到组件",
            "incompatible": "低于版本要求" if key == "msvc-runtime" else "组件不兼容",
            "error": "组件检查失败",
            "not_required": "当前无需使用",
        }.get(item.get("state"), "待检查")
        if state == "prepared":
            if (
                self._operation == "prepare"
                and item.get("state") == "missing"
                and self.catalog[key].get("installer_entry")
            ):
                text = "材料已准备，未安装"
            else:
                text = "材料已准备 · " + text
        elif state == "downloading":
            text = f"下载 {result['received'] / max(1, result['total']):.0%}"
        elif item.get("state") != "ok":
            text = {"blocked": "材料准备失败", "busy": "其他任务正在准备", "cancelled": "准备已取消"}.get(
                state,
                text
                + " · "
                + (
                    "已缓存"
                    if item.get("payload", {}).get("state") == "verified"
                    else _material(self.catalog[key])
                ),
            )
        row.setText(2, text)
        row.setToolTip(2, result.get("error") or item.get("reason") or text)

    def _release(self):
        if self._reserved:
            self.runtime.end_maintenance()
            self._reserved = False

    def completed(self, result):
        if self.disposed:
            return
        self.future = None
        self.installing = False
        cancelled = self.cancel_event.is_set() or result.get("state") == "cancelled"
        key = self._ids[0]
        if result.get("installer") and not cancelled and key in self.selected():
            try:
                self.launcher(result["installer"])
            except Exception as exc:
                result = {"message": "未启动安装向导：" + str(exc)}
            else:
                self._opened = key
                self.installing = True
                self.status.setText(
                    f"请完成或关闭 {self.catalog[key]['name']} 安装向导，再复查此项。扫描与连接保持暂停。"
                )
                self.show_details()
                return
        self._release()
        if cancelled:
            message = "本次任务已取消，已完成的结果与材料保留。"
        elif error := result.get("verification_error"):
            self.update_item({"id": key, "state": "blocked", "error": error})
            message = "安装材料校验失败，请重新准备。" + error
        elif result.get("state") == "error":
            message = "检查或准备未完成，请核对原因后重试。" + result.get("error", "")
            key = next((k for k in self._ids if self.inspections.get(k, {}).get("state") == "error"), key)
        elif result.get("message"):
            message = result["message"]
        elif not result.get("passed"):
            key = next((k for k in self._ids if self.results.get(k, {}).get("error")), key)
            message = f"{self.catalog[key]['name']} 准备未完成。请查看材料要求与失败原因。"
        else:
            pending = [k for k in self.selected() if self.inspections.get(k, {}).get("state") != "ok"]
            available = next((k for k in pending if self._installable(k)), None)
            if available:
                key = available
                message = f"检查完成。{self.catalog[key]['name']} 材料已校验，点击“打开安装向导”继续。"
            elif (
                pending == ["msvc-runtime"]
                and self.inspections.get("msvc-runtime", {}).get("state") == "incompatible"
                and self.results.get("msvc-runtime", {}).get("state") == "prepared"
            ):
                key = "msvc-runtime"
                message = "VC++ 更新包已校验，路径见详情。请在维护时退出程序后更新，再复查此项。"
            elif pending:
                key = pending[0]
                message = (
                    f"检查完成，{len(pending)} 项需处理或核实。请查看 {self.catalog[key]['name']} 的详情。"
                )
            else:
                message = "检查完成，所选组件已具备。可返回工作台，实际设备仍需连接确认。"
        self.status.setText(message)
        self._focus(key)

    def shutdown(self):
        if self.disposed:
            return
        self.disposed = True
        self.cancel_event.set()
        if self._reserved and self.future is not None:
            # No UI callback is required after close. Release only once the worker is truly done.
            end = self.runtime.end_maintenance
            self._reserved = False
            self.future.add_done_callback(lambda _future: end())
        else:
            self._release()
        self.worker.shutdown(wait=False, cancel_futures=True)


def show_preparation(runtime, parent, *, first_run=False, component=None, on_report=None):
    marker = runtime.repository.root / "maintenance/first-run.json"
    if first_run and (marker.exists() or not runtime.hardware):
        return

    class PreparationDialog(QDialog):
        def done(self, result):
            if panel._opened:
                panel.status.setText("请先完成或关闭安装向导，并点击复查此项，再返回工作台。")
                return
            super().done(result)

    dialog = PreparationDialog(parent)
    dialog.setWindowTitle("首次运行 · 准备设备组件" if first_run else "准备设备组件")
    dialog.resize(850, 600)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(18, 16, 18, 14)
    layout.setSpacing(12)
    panel = ComponentPreparationPanel(runtime, dialog, on_report=on_report, first_run=first_run)
    if component is not None:
        panel._add([component], replace=True)
    layout.addWidget(panel)
    footer = QHBoxLayout()
    footer.addWidget(label("可随时从“系统设置 → 环境与修复”重新打开。", "caption"))
    footer.addStretch()
    skip = button("稍后准备，进入工作台" if first_run else "返回工作台", "primary" if first_run else "ghost")
    skip.clicked.connect(dialog.accept)
    footer.addWidget(skip)
    layout.addLayout(footer)
    dialog.exec()
    panel.shutdown()
    dialog.deleteLater()
    if first_run:
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text('{"schema_version": 1, "shown": true}\n', encoding="utf-8")
        except OSError as exc:
            return f"首次提示状态未保存，下次启动将重试。{exc}"
