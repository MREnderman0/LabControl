"""History list and per-device offline data workbench."""

from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lab_control.domain.processing import RecordingEntry
from lab_control.storage.processing import current_result, image_home, result_home
from lab_control.ui.pages.processing_viewer import ProcessingViewer
from lab_control.ui.widgets.workspace_combo import WorkspaceComboBox

_PROCESS_HELP = "整理数据并自动生成 PNG 图片"
_CSV_HELP = "从选中设备的原始帧重新导出至新目录，保留现有文件"
_TRASH_HELP = "将本次采集及处理结果一起移入系统回收站"


def processing_notice(results):
    errors = [f"{row['device']}：{row['error']}" for row in results if row.get("error")]
    empty = "、".join(row["device"] for row in results if row.get("frames") == 0 and not row.get("error"))
    parts = []
    if len(results) > 1 and any("missing" in item for item in results):
        missing = sum(bool(item.get("missing")) for item in results)
        parts.append(
            f"预期 {len(results)} 台 · 成功 {len(results) - len(errors)} · 失败 {len(errors) - missing} · 缺失 {missing}"
        )
    if errors:
        parts.append(("处理失败" if len(errors) == len(results) else "部分失败") + " · " + "；".join(errors))
    if empty:
        parts.append(f"{empty} 未采到数据（0 帧）" if errors else f"处理完成 · {empty} 未采到数据（0 帧）")
    parts.extend(f"{r['device']}：{r['warning']}" for r in results if r.get("warning") and not r.get("error"))
    return "；".join(parts)


class DataProcessingPage(QWidget):
    open_device_requested = Signal(str, object, str)

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.service = controller.runtime.processing
        self.scope = "single_device"
        self.entries: tuple[RecordingEntry, ...] = ()
        self.entry: RecordingEntry | None = None
        self.scan_future: Future | None = None
        self.scan_again = False
        self.operations: list[Future] = []
        self.rows: dict[str, tuple] = {}
        self.date_groups: dict[tuple[str, str], QTreeWidgetItem] = {}
        self.date_expanded: dict[tuple[str, str], bool] = {}
        self._refresh_requested: set[str] = set()
        self._detail_reason = ""
        self.pending_destination: Path | None = None
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.title = QLabel("单设备采集")
        self.title.setObjectName("pageTitle")
        header.addWidget(self.title)
        header.addStretch()
        check = QPushButton("异常核对与补导")
        check.clicked.connect(self.review_history)
        header.addWidget(check)
        add = QPushButton("添加数据目录")
        add.clicked.connect(self.add_root)
        header.addWidget(add)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.refresh)
        header.addWidget(refresh)
        layout.addLayout(header)
        self.message = QLabel("历史记录离线处理，不访问仪器。")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setObjectName("mutedText")
        layout.addWidget(self.message)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["采集名称", "开始时间（含时区）", "参与设备", "处理状态", "操作"])
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        status_width = max(130, self.tree.fontMetrics().horizontalAdvance("原始数据库被占用…") + 28)
        for index, width in ((1, 225), (2, 180), (3, status_width), (4, 480)):
            self.tree.setColumnWidth(index, width)
        self.tree.itemClicked.connect(
            lambda item, column: (
                self.open_entry(item.data(0, Qt.ItemDataRole.UserRole))
                if column != 4 and isinstance(item.data(0, Qt.ItemDataRole.UserRole), RecordingEntry)
                else None
            )
        )
        self.stack.addWidget(self.tree)
        detail = QWidget()
        body = QVBoxLayout(detail)
        body.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        back = QPushButton("返回历史列表")
        back.clicked.connect(lambda: self.stack.setCurrentIndex(0))
        bar.addWidget(back)
        self.devices = WorkspaceComboBox()
        self.devices.currentIndexChanged.connect(self.show_device)
        bar.addWidget(self.devices, 1)
        self.open_device_button = QPushButton("打开设备工作页")
        self.open_device_button.setEnabled(False)
        self.open_device_button.clicked.connect(self.open_device_page)
        self.process_button = QPushButton("处理本次采集")
        self.process_button.setToolTip(_PROCESS_HELP)
        self.process_button.clicked.connect(lambda: self.process(self.entry) if self.entry else None)
        bar.addWidget(self.process_button)
        self.csv_button = QPushButton("另存 CSV")
        self.csv_button.setToolTip(_CSV_HELP)
        self.csv_button.clicked.connect(self.export_csv)
        bar.addWidget(self.csv_button)
        self.cancel_button = QPushButton("取消处理")
        self.cancel_button.clicked.connect(lambda: self.service.cancel(self.entry) if self.entry else None)
        self.cancel_button.hide()
        bar.addWidget(self.cancel_button)
        self.source_folder_button = QPushButton("打开文件夹")
        self.source_folder_button.clicked.connect(lambda: self.open_folder(self.entry))
        bar.addWidget(self.source_folder_button)
        open_results = QPushButton("打开处理目录")
        open_results.clicked.connect(self.open_results_folder)
        bar.addWidget(open_results)
        body.addLayout(bar)
        self.detail_label = QLabel()
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setWordWrap(True)
        detail_row = QHBoxLayout()
        detail_row.addWidget(self.detail_label, 1)
        detail_row.addWidget(self.open_device_button)
        body.addLayout(detail_row)
        self.progress = QProgressBar()
        self.progress.hide()
        body.addWidget(self.progress)
        self.viewer = ProcessingViewer(self.service)
        body.addWidget(self.viewer, 1)
        self.stack.addWidget(detail)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(200)

    def set_scope(self, scope: str) -> None:
        self.scope = scope if scope in {"single_device", "batch"} else "single_device"
        self.title.setText("单设备采集" if self.scope == "single_device" else "批量采集")
        self.message.setText("历史记录离线处理，不访问仪器。")
        self.stack.setCurrentIndex(0)
        self.refresh()

    def refresh(self) -> None:
        if self.scan_future is not None:
            self.scan_again = True
            return
        if not self.service.closed:
            self.scan_future = self.service.read_worker.submit(self.service.catalog.scan)

    def review_history(self) -> None:
        from lab_control.ui.pages.history_check import HistoryCheck

        if self.scan_future is not None:
            self.message.setText("正在读取历史记录，请等待列表加载完成。")
            return
        dialog = HistoryCheck(self.service, tuple(e for e in self.entries if e.scope == self.scope), self)
        dialog.exec()
        dialog.deleteLater()

    def add_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "添加历史采集目录")
        if folder:
            try:
                self.service.catalog.add_root(Path(folder))
                self.refresh()
            except Exception as exc:
                self.message.setText(str(exc))

    def rebuild(self) -> None:
        self.date_expanded.update({key: item.isExpanded() for key, item in self.date_groups.items()})
        self.date_groups.clear()
        self.tree.clear()
        self.rows.clear()
        groups: dict[str, list[tuple[RecordingEntry, str]]] = {}
        for entry in self.entries:
            if entry.scope != self.scope:
                continue
            try:
                moment = datetime.fromisoformat(entry.started)
                stamp = moment.isoformat(sep=" ", timespec="seconds")
                date = moment.date().isoformat()
            except ValueError:
                stamp = entry.started
                date = "时间未知"
            groups.setdefault(date, []).append((entry, stamp))
        for date in sorted(groups, key=lambda date: (date != "时间未知", date), reverse=True):
            group = QTreeWidgetItem([f"{date} · {len(groups[date])} 条采集"])
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            group.setSizeHint(0, QSize(0, 36))
            self.tree.addTopLevelItem(group)
            group.setFirstColumnSpanned(True)
            key = (self.scope, date)
            self.date_groups[key] = group
            group.setExpanded(self.date_expanded.get(key, True))
            for entry, stamp in groups[date]:
                self._add_row(group, entry, stamp)
        if self.entry is not None:
            row = self.rows.get(self.entry.key)
            # Refresh the selected device's summary without resetting its chart or channels.
            if row and [(d.folder, d.metadata) for d in row[0].devices] == [
                (d.folder, d.metadata) for d in self.entry.devices
            ]:
                self.entry = row[0]
            else:
                self.stack.setCurrentIndex(0)
                self.entry = None
                self.viewer.clear()
        self.update_states()
        if not self.rows:
            self.message.setText("此分类暂无采集记录，可添加历史数据目录。")

    def _add_row(self, group: QTreeWidgetItem, entry: RecordingEntry, stamp: str) -> None:
        item = QTreeWidgetItem([entry.name, stamp, "、".join(d.label for d in entry.devices), "", ""])
        item.setData(0, Qt.ItemDataRole.UserRole, entry)
        for i in range(3):
            item.setToolTip(i, item.text(i))
        group.addChild(item)
        actions = QWidget()
        row = QHBoxLayout(actions)
        row.setContentsMargins(4, 3, 4, 3)
        row.setSpacing(5)
        buttons = []
        for label, handler in (
            ("处理数据", self.process),
            ("移动", self.move_entry),
            ("移入回收站", self.trash),
            ("重命名", self.rename),
            ("打开文件夹", self.open_folder),
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, e=entry, action=handler: action(e))
            row.addWidget(button)
            buttons.append(button)
        cancel = QPushButton("取消")
        cancel.clicked.connect(lambda _checked=False, e=entry: self.service.cancel(e))
        row.addWidget(cancel)
        cancel.hide()
        self.tree.setItemWidget(item, 4, actions)
        item.setSizeHint(0, QSize(0, max(48, actions.sizeHint().height())))
        self.rows[entry.key] = (entry, item, buttons, cancel)

    @staticmethod
    def _result_status(entry: RecordingEntry) -> str:
        completed = 0
        for device in entry.devices:
            if device.error:
                return device.error
            try:
                completed += current_result(result_home(entry.folder, device)) is not None
            except (OSError, ValueError, TypeError) as exc:
                return f"结果索引损坏，可重新处理：{exc}"
        status = f"已处理 {completed}/{len(entry.devices)}" if completed else "未处理"
        if warnings := "；".join(f"{d.label}：{d.warning}" for d in entry.devices if d.warning):
            return f"采集有提示 · {status} · {warnings}"
        return status

    def update_states(self) -> None:
        jobs = self.service.snapshot()
        changed: set[str] = set()
        for key, (entry, item, buttons, cancel) in self.rows.items():
            job = jobs.get(key, {})
            busy = job.get("state") in {"queued", "running"}
            if busy:
                status = (
                    f"{job.get('device') or '后台任务'} · {job.get('stage', '整理数据')} · "
                    f"{job['done']}/{job['total'] or '…'}"
                )
                process_error = export_error = manage_error = status
                reason = ""
            else:
                try:
                    access = self.service.availability(entry)
                    process_error, export_error, manage_error = (
                        access.process_error,
                        access.export_error,
                        access.manage_error,
                    )
                    reason = process_error or export_error or access.warning or manage_error
                    if access.refresh_required:
                        changed.add(key)
                        reason = reason or "正在更新采集摘要"
                except Exception as exc:
                    reason = process_error = export_error = manage_error = f"暂时无法核实记录状态，{exc}"
                status = reason or self._result_status(entry)
            # A previous failure is useful context, not a lock on the current recording.
            previous = ""
            if not busy and not reason:
                previous = processing_notice(job.get("results", [])) or job.get("error", "")
            item.setText(3, status)
            item.setToolTip(3, f"{status}\n上次任务 · {previous}" if previous else status)
            buttons[0].setEnabled(not process_error)
            buttons[0].setToolTip(process_error or _PROCESS_HELP)
            for button, tip in zip(buttons[1:4], ("", _TRASH_HELP, ""), strict=True):
                button.setEnabled(not manage_error)
                button.setToolTip(manage_error or tip)
            buttons[-1].setEnabled(entry.folder.is_dir())
            cancel.setVisible(busy and job.get("action") == "process")
            if self.entry and self.entry.key == key:
                self._detail_reason = reason
                self._update_detail_label()
                self.process_button.setEnabled(not process_error)
                self.process_button.setToolTip(process_error or _PROCESS_HELP)
                self.csv_button.setEnabled(not export_error and self.devices.currentIndex() >= 0)
                self.csv_button.setToolTip(export_error or _CSV_HELP)
                self.cancel_button.setVisible(busy and job.get("action") == "process")
                self.progress.setVisible(busy)
                if busy:
                    self.progress.setRange(0, max(0, job["total"]))
                    self.progress.setValue(job["done"])
                    self.progress.setFormat(
                        f"{job.get('device') or '后台任务'} · {job.get('stage', '整理数据')} · "
                        f"{job['done']:,}/{job['total']:,} {job.get('unit', '帧')}"
                    )
        # One asynchronous catalogue refresh per transition, not per row or timer tick.
        self._refresh_requested.intersection_update(changed)
        if changed - self._refresh_requested and self.scan_future is None:
            self._refresh_requested.update(changed)
            self.refresh()

    def poll(self) -> None:
        if self.service.closed:
            self.timer.stop()
            return
        rebuilt = False
        if self.scan_future is not None and self.scan_future.done():
            task, self.scan_future = self.scan_future, None
            try:
                self.entries = task.result()
                self.rebuild()
                rebuilt = True
                if self.pending_destination is not None:
                    target = next((e for e in self.entries if e.folder == self.pending_destination), None)
                    if target:
                        self.open_entry(target)
                    self.pending_destination = None
            except Exception as exc:
                self.message.setText(f"历史记录读取失败：{exc}")
            if self.scan_again:
                self.scan_again = False
                self.refresh()
        remaining = []
        for task in self.operations:
            if not task.done():
                remaining.append(task)
                continue
            try:
                result = task.result()
                if isinstance(result, list):
                    self.message.setText(
                        processing_notice(result)
                        or "处理完成，PNG 图片已自动保存，可点击“打开处理目录”查看。"
                    )
                elif isinstance(result, dict) and result.get("exported"):
                    self.message.setText(
                        f"另存完成 · {result['exported']}"
                        + (f"\n{result['warning']}" if result.get("warning") else "")
                    )
                else:
                    self.message.setText("操作完成")
                if isinstance(result, dict) and result.get("destination") and self.stack.currentIndex() == 1:
                    self.pending_destination = Path(result["destination"])
                if isinstance(result, dict) and "trash" in result:
                    self.stack.setCurrentIndex(0)
                    self.entry = None
                    self.viewer.clear()
                if self.entry and self.stack.currentIndex() == 1:
                    self.show_device()
            except Exception as exc:
                self.message.setText(f"上次操作失败 · {exc}")
            self.refresh()
        self.operations = remaining
        if self.isVisible() and not rebuilt:
            self.update_states()

    def open_entry(self, entry: RecordingEntry) -> None:
        self.entry = entry
        self._detail_reason = ""
        self.detail_label.setToolTip(str(entry.folder))
        self.devices.blockSignals(True)
        self.devices.clear()
        for index, device in enumerate(entry.devices):
            identity = device.metadata.get("identity") or {}
            self.devices.addItem(f"{device.label} · {identity.get('serial') or device.folder.name}", index)
        self.devices.blockSignals(False)
        self.stack.setCurrentIndex(1)
        self.show_device()
        self.update_states()

    def open_folder(self, entry: RecordingEntry | None) -> None:
        if entry is not None:
            self._open_path(entry.folder)

    def _open_path(self, folder: Path) -> None:
        if not folder.is_dir():
            self.message.setText("文件夹已不存在，请刷新历史列表。")
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.message.setText("无法打开文件夹，请检查文件资源管理器。")

    def open_results_folder(self) -> None:
        if self.entry is None:
            return
        folder = self.entry.folder / "数据处理"
        if self.devices.currentIndex() >= 0:
            selected = image_home(self.entry.folder, self.entry.devices[self.devices.currentIndex()])
            if selected.is_dir():
                folder = selected
        self._open_path(folder if folder.is_dir() else self.entry.folder)

    def selected_device_id(self) -> str:
        index = self.devices.currentIndex()
        if self.entry is None or index < 0:
            return ""
        key = self.entry.devices[index].metadata.get("device_id")
        return key if isinstance(key, str) and key in self.controller.records else ""

    def open_device_page(self) -> None:
        if device_id := self.selected_device_id():
            selected = self.viewer.selected()
            current = self.viewer.channels.currentItem()
            series = current.data(0, Qt.ItemDataRole.UserRole) if current and current.isSelected() else None
            if series not in selected:
                channels = {row.get("channel") for row in selected}
                channel = next(iter(channels)) if len(channels) == 1 else None
                quantities = {row.get("quantity") for row in selected}
                quantity = next(iter(quantities)) if len(quantities) == 1 else None
            else:
                channel = series.get("channel")
                quantity = series.get("quantity")
            category = {"spectrum": "spectrum_analyzer", "voltage": "oscilloscope"}.get(quantity or "", "")
            self.open_device_requested.emit(device_id, channel if type(channel) is int else None, category)

    def _update_detail_label(self) -> None:
        if self.entry is None or self.devices.currentIndex() < 0:
            return
        notice = self._detail_reason or self.entry.devices[self.devices.currentIndex()].warning
        self.detail_label.setText(
            f"{self.entry.name}\n采集开始：{self.entry.started} · {len(self.entry.devices)} 台设备"
            + (f"\n采集提示：{notice}" if notice else "")
        )

    def show_device(self) -> None:
        if self.entry is None or self.devices.currentIndex() < 0:
            self.open_device_button.setEnabled(False)
            return
        device = self.entry.devices[self.devices.currentIndex()]
        self._update_detail_label()
        self.open_device_button.setEnabled(bool(self.selected_device_id()))
        try:
            result = current_result(result_home(self.entry.folder, device))
            if result:
                self.viewer.open_result(result)
            else:
                outcomes = self.service.snapshot().get(self.entry.key, {}).get("results", [])
                error = next((r.get("error") for r in outcomes if r.get("source") == str(device.folder)), "")
                previous = f"上次处理失败 · {error}" if error else ""
                self.viewer.clear(
                    device.error or previous or "该设备尚无处理结果。处理完成后会在这里显示图表。"
                )
        except Exception as exc:
            self.viewer.clear(str(exc))

    def process(self, entry: RecordingEntry) -> None:
        self._run(lambda: self.service.process(entry))

    def export_csv(self) -> None:
        entry, index = self.entry, self.devices.currentIndex()
        if entry is None or index < 0:
            return
        parent = QFileDialog.getExistingDirectory(self, "另存选中设备的 CSV · 请选择原采集目录外的位置")
        if parent:
            self._run(lambda: self.service.export_csv(entry, index, Path(parent)))

    def _run(self, action) -> None:
        try:
            self.operations.append(action())
        except Exception as exc:
            self.message.setText(f"上次操作失败 · {exc}")
        self.update_states()

    def move_entry(self, entry: RecordingEntry) -> None:
        destination = QFileDialog.getExistingDirectory(
            self, f"移动整次采集（{len(entry.devices)} 台设备） {entry.folder} 到…"
        )
        if destination:
            self._run(lambda: self.service.move(entry, Path(destination)))

    def rename(self, entry: RecordingEntry) -> None:
        name, accepted = QInputDialog.getText(
            self,
            "重命名采集文件夹",
            f"{entry.folder}\n共 {len(entry.devices)} 台设备，输入新名称",
            text=entry.name,
        )
        if accepted:
            self._run(lambda: self.service.rename(entry, name))

    def trash(self, entry: RecordingEntry) -> None:
        answer = QMessageBox.question(
            self,
            "移入回收站",
            f"将整个目录移入系统回收站？\n{entry.folder}\n包含 {len(entry.devices)} 台设备的原始数据、处理结果和目录内其他文件。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._run(lambda: self.service.trash(entry))
