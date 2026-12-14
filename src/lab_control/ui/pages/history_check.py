"""Review risky history in one queue. Never overwrite the original analysis."""

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from lab_control.storage.history_check import priority


class HistoryCheck(QDialog):
    def __init__(self, service, entries, parent):
        super().__init__(parent)
        self.setWindowTitle("异常记录核对与补导")
        self.resize(1080, 580)
        self.service = service
        self.pending = []
        self.active = None
        self.destination = None
        layout = QVBoxLayout(self)
        self.note = QLabel(
            "按风险列出摘要异常记录。核对帧数与标量 CSV 行数，波形不按行比较。另存仅写入新目录。"
        )
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(
            ["采集时间", "设备", "问题", "已提交", "原始帧", "CSV 行", "首末时间 / 结果"]
        )
        self.table.setRootIsDecorated(False)
        layout.addWidget(self.table)
        for col, width in enumerate((210, 155, 200, 75, 75, 75)):
            self.table.setColumnWidth(col, width)
        self.rows = []
        for entry in entries:
            for index, device in enumerate(entry.devices):
                rank = priority(device)
                if rank is not None:
                    self.rows.append((rank, entry, index))
        self.items = []
        for rank, entry, index in sorted(self.rows, key=lambda row: row[0]):
            device = entry.devices[index]
            reason = device.error or device.warning or str(device.summary.get("csv_error") or "核对摘要")
            item = QTreeWidgetItem(
                self.table,
                [
                    entry.started,
                    device.label,
                    reason,
                    str(device.summary.get("committed", "—")),
                    "—",
                    "—",
                    "",
                ],
            )
            item.setToolTip(0, str(device.folder))
            item.setToolTip(2, reason)
            item.setCheckState(0, Qt.CheckState.Checked if rank == 1 else Qt.CheckState.Unchecked)
            self.items.append((item, entry, index))
        bar = QHBoxLayout()
        self.check = QPushButton("核对勾选项")
        self.save = QPushButton("另存勾选项 CSV")
        self.stop = QPushButton("取消队列")
        for button in (self.check, self.save, self.stop):
            bar.addWidget(button)
        layout.addLayout(bar)
        self.stop.setEnabled(False)
        self.check.clicked.connect(lambda: self.start(None))
        self.save.clicked.connect(self.choose)
        self.stop.clicked.connect(self.cancel)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.setInterval(150)

    def choose(self):
        folder = QFileDialog.getExistingDirectory(self, "选择全部原始采集目录以外的位置")
        if folder:
            self.start(Path(folder))

    def start(self, target):
        self.pending = [row for row in self.items if row[0].checkState(0) == Qt.CheckState.Checked]
        if not self.pending:
            self.note.setText("请勾选需要核对的记录")
            return
        if target and any(
            target.resolve().is_relative_to(entry.folder.resolve()) for _, entry, _ in self.items
        ):
            self.note.setText("请选择原始采集目录以外的位置")
            self.pending = []
            return
        self.destination = target
        self.check.setEnabled(False)
        self.save.setEnabled(False)
        self.stop.setEnabled(True)
        self.timer.start()
        self.poll()

    def cancel(self):
        self.pending.clear()
        if self.active:
            self.service.cancel(self.active[1])

    def reject(self):
        self.cancel()
        self.timer.stop()
        super().reject()

    @staticmethod
    def outcome(item, text):
        item.setText(6, text)
        item.setToolTip(6, text)

    def poll(self):
        if self.active:
            item, entry, future = self.active
            if not future.done():
                return
            self.active = None
            try:
                result = future.result()
                if "exported" in result:
                    self.outcome(item, result["exported"] + " " + result.get("warning", ""))
                else:
                    item.setText(4, str(result["frames"]))
                    item.setText(5, "—" if result["csv"] is None else str(result["csv"]))
                    self.outcome(item, " ".join([*result["warnings"], result["first"], result["last"]]))
            except Exception as exc:
                self.outcome(item, str(exc))
        if not self.pending:
            self.check.setEnabled(True)
            self.save.setEnabled(True)
            self.stop.setEnabled(False)
            self.timer.stop()
            self.note.setText("队列已结束，请逐项核对结果。原文件未覆盖。")
            return
        item, entry, index = self.pending.pop(0)
        self.note.setText(f"正在处理 {entry.name}，后续 {len(self.pending)} 项")
        try:
            future = (
                self.service.export_csv(entry, index, self.destination)
                if self.destination
                else self.service.check_history(entry, index)
            )
            self.active = (item, entry, future)
            self.outcome(item, "处理中")
        except Exception as exc:
            self.outcome(item, str(exc))
