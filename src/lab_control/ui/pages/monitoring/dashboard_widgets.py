"""Device cards and responsive layout for the monitoring overview."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from lab_control.domain.recording import capture_warning, recording_problem
from lab_control.ui.controller import WorkspaceController
from lab_control.ui.kit import Dot, Switch
from lab_control.ui.pages.monitoring.recording_state import (
    recording_phase,
    recording_save_notice,
    update_recording_frame,
)
from lab_control.ui.pages.monitoring.timing import MonitoringIntervalSpinBox
from lab_control.ui.styles import tokens as tk


class ResponsiveGrid(QScrollArea):
    """Stack groups using the same viewport width that determines their card rows."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.setWidget(self.body)
        self.items = []
        self._pending = False
        self.viewport().installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802
        if event.type() == QEvent.Type.LayoutRequest or (
            obj is self.viewport() and event.type() == QEvent.Type.Resize
        ):
            self._schedule()
        return super().eventFilter(obj, event)

    def _schedule(self):
        if not self._pending:
            self._pending = True
            QTimer.singleShot(0, self, self._arrange)

    def _arrange(self):
        self._pending = False
        width = self.viewport().width()
        y = 0
        for item in self.items:
            height = item.heightForWidth(width) if item.hasHeightForWidth() else item.sizeHint().height()
            height = max(height, item.minimumHeight())
            item.setGeometry(0, y, width, height)
            y += height + 16
        self.body.resize(width, max(0, y - 16))

    def set_items(self, items: Sequence[QWidget]) -> None:
        if self.items == list(items):
            return
        self.items = list(items)
        for item in self.items:
            if item.parentWidget() is not self.body:
                item.setParent(self.body)
                item.show()
            item.installEventFilter(self)
        self._arrange()


class RecordingDeviceCard(QFrame):
    """One connected, recordable device in the monitoring overview."""

    changed = Signal(str, bool)
    open_requested = Signal(str)

    def __init__(self, controller: WorkspaceController, spec: dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.spec = spec
        self.start_error = ""
        self.setObjectName("monitorCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        heading = QHBoxLayout()
        self.title = QPushButton()
        self.title.setObjectName("cardLink")
        self.title.clicked.connect(lambda: self.open_requested.emit(self.spec["device_id"]))
        heading.addWidget(self.title, 1)
        self.category = QLabel()
        self.category.setObjectName("eyebrow")
        heading.addWidget(self.category)
        layout.addLayout(heading)

        self.slot = QLabel()
        self.slot.setObjectName("monitorSlot")
        self.slot.setTextFormat(Qt.TextFormat.PlainText)
        self.slot.setWordWrap(True)
        layout.addWidget(self.slot)
        controls = QHBoxLayout()
        self.enabled: QCheckBox = Switch("参与采样")
        self.enabled.setToolTip("取消勾选将停止此设备当前的监测，包括从设备页启动的监测")
        self.enabled.toggled.connect(lambda _checked: self._changed())
        controls.addWidget(self.enabled)
        controls.addStretch()
        controls.addWidget(QLabel("采样间隔"))
        self.interval = MonitoringIntervalSpinBox()
        self.interval.setSingleStep(0.5)
        self.interval.setSuffix(" 秒")
        self.interval.valueChanged.connect(lambda _value: self._changed(interval_edited=True))
        self.interval.setToolTip("目标间隔 0～60 秒，0 表示上一帧读完即继续。")
        controls.addWidget(self.interval)
        layout.addLayout(controls)

        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        self.state_dot = Dot("idle", 7)
        status_row.addWidget(self.state_dot)
        self.state = QLabel()
        self.state.setObjectName("monitorState")
        self.state.setWordWrap(False)
        status_row.addWidget(self.state)
        status_row.addStretch()
        self.details_link = QLabel(
            f'<a href="#details" style="color:{tk.ACCENT}; text-decoration:none;">详情</a>'
        )
        self.details_link.setObjectName("monitorDetailsLink")
        self.details_link.setTextFormat(Qt.TextFormat.RichText)
        self.details_link.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.details_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_link.linkActivated.connect(lambda _link: self.show_details())
        status_row.addWidget(self.details_link)
        layout.addLayout(status_row)

        self.details_dialog = QDialog(self)
        self.details_dialog.setObjectName("monitorDetailsDialog")
        self.details_dialog.setWindowTitle("监测详情")
        self.details_dialog.setModal(False)
        details_layout = QVBoxLayout(self.details_dialog)
        details_layout.setContentsMargins(18, 16, 18, 16)
        details_layout.setSpacing(8)
        self.identity = QLabel()
        self.identity.setObjectName("mutedText")
        self.identity.setWordWrap(True)
        details_layout.addWidget(self.identity)
        runtime_title = QLabel("采样运行信息")
        runtime_title.setObjectName("monitorDetailsHeading")
        details_layout.addWidget(runtime_title)
        self.detail_state = QLabel()
        self.detail_state.setObjectName("mutedText")
        self.detail_state.setWordWrap(True)
        details_layout.addWidget(self.detail_state)
        self.detail_path = QLabel()
        self.detail_path.setObjectName("monitorDetailsPath")
        self.detail_path.setWordWrap(True)
        details_layout.addWidget(self.detail_path)
        self.detail_frames = QLabel()
        self.detail_frames.setObjectName("monitorDetailsMeta")
        self.detail_frames.setWordWrap(True)
        details_layout.addWidget(self.detail_frames)
        details_layout.addStretch()
        self.set_spec(spec)

    def _changed(self, *, interval_edited: bool = False) -> None:
        self.spec["enabled"] = self.enabled.isChecked()
        self.spec["interval"] = self.interval.value()
        self.changed.emit(self.spec["device_id"], interval_edited)

    def set_spec(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.title.setText(spec["title"])
        self.category.setText(spec["category_label"])
        self.identity.setText(spec["identity"])
        self.slot.setText(f"功能槽位：{spec['slot_label']}")
        self.details_dialog.setWindowTitle(f"{spec['title']} · 监测详情")
        self.setToolTip(f"本设备：{spec['title']}\n{spec['identity']}")
        self.enabled.blockSignals(True)
        self.enabled.setChecked(bool(spec.get("enabled", True)))
        self.enabled.blockSignals(False)
        if not self.interval.hasFocus():
            self.interval.blockSignals(True)
            self.interval.setValue(float(spec.get("interval", 0.5)))
            self.interval.blockSignals(False)

    def show_details(self) -> None:
        self.details_dialog.adjustSize()
        self.details_dialog.setMinimumWidth(390)
        self.details_dialog.show()
        self.details_dialog.raise_()
        self.details_dialog.activateWindow()

    def refresh(self, task: dict | None = None) -> None:
        device_id = self.spec["device_id"]
        record = self.controller.records.get(device_id)
        if not record or not self.controller.has_connected_session(device_id):
            self.hide()
            return
        if self.isHidden():
            self.show()
        if task is None:
            task = self.controller.acquisition_tasks(fresh=True).get(device_id, {})
        session = self.controller.states.get(device_id, {})
        phase = recording_phase(task)
        state = task.get("recording_state", {})
        notice = recording_save_notice(task)
        if task.get("running"):
            self.start_error = ""
        if self.start_error:
            detail = self.start_error
            status = "未开始"
        elif task.get("error"):
            detail = task["error"]
            status = "异常"
        elif task.get("recovering"):
            detail = task.get("notice") or "通信中断 · 正在自动重连，记录任务保留"
            status = "自动重连"
        elif session.get("connectionState") == "degraded":
            detail = session.get("lastError") or "连接异常"
            status = "异常"
        elif phase == "preparing":
            detail = notice
            status = "准备中"
        elif state.get("error") or state.get("csv_error"):
            detail = notice
            status = "保存异常"
        elif state.get("binary_done") and state.get("committed") == 0:
            detail = notice
            status = "无有效帧"
        elif recording_problem(state) or capture_warning(state):
            detail = notice
            status = "记录不完整"
        elif state.get("capacity_warning") and not state.get("binary_done"):
            detail = notice
            status = "空间预警"
        elif phase == "draining":
            detail = notice
            status = "收尾中"
        elif notice:
            detail = notice
            if task.get("recording_failures"):
                status = "保存异常"
            elif task.get("recording"):
                status = "记录中"
            elif state.get("binary_done") and state.get("converted", 0) >= state.get("committed", 0):
                status = "已保存" if state.get("committed") else "无有效帧"
            else:
                status = "转换中"
        elif task.get("recording"):
            detail = "正在连续记录有效采集帧"
            status = "记录中"
        elif task.get("running"):
            detail = "监测中 · 尚未开启记录"
            status = "监测中"
        else:
            detail = "待开始采样"
            status = "待开始"
        self.state.setText(status)
        self.state.setToolTip(detail)
        self.state_dot.set_status(
            "err"
            if status in {"异常", "保存异常", "记录不完整", "记录中", "无有效帧"}
            else "warn"
            if status in {"自动重连", "准备中", "收尾中", "转换中", "空间预警"}
            else "ok"
            if status in {"监测中", "已保存"}
            else "idle",
            live=bool(task.get("running")),
        )
        self.detail_state.setText(detail)
        folder = state.get("folder") or task.get("last_path") or ""
        self.detail_path.setText(f"保存位置：{folder}" if folder else "保存位置：尚未开始记录")
        committed = state.get("committed")
        self.detail_frames.setText(f"已保存帧数：{committed}" if committed is not None else "")
        update_recording_frame(self, task)


class DeviceCategoryGroup(QFrame):
    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("monitorCategory")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 6)
        layout.setSpacing(6)
        self.heading = QLabel(title)
        self.heading.setObjectName("monitorCategoryTitle")
        self.heading.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.heading, 0, Qt.AlignmentFlag.AlignTop)
        self.grid = CategoryGrid()
        layout.addLayout(self.grid)

    def set_cards(self, cards: Sequence[QWidget]) -> None:
        self.grid.set_items(cards)


class CategoryGrid(QLayout):
    """Use the same width and card measurements for both scroll sizing and placement."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(12)
        self._items: list[QLayoutItem] = []

    @property
    def items(self):
        return [item.widget() for item in self._items]

    def set_items(self, cards: Sequence[QWidget]) -> None:
        if self.items == list(cards):
            return
        while self.count():
            self.takeAt(0)
        for card in cards:
            self.addWidget(card)
        self.invalidate()

    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)
        self.invalidate()

    def count(self):
        return len(self._items)

    def itemAt(self, index):  # noqa: N802
        return self._items[index] if 0 <= index < self.count() else None

    def takeAt(self, index):  # noqa: N802
        if 0 <= index < self.count():
            item = self._items.pop(index)
            self.invalidate()
            return item
        return None

    def _column_count(self, width):
        # Columns follow the width only: a lone device in its category keeps a card's width
        # instead of stretching across the row.
        return max(1, min(3, (width + self.spacing()) // (320 + self.spacing())))

    @property
    def columns(self):
        return self._column_count(self.geometry().width())

    def hasHeightForWidth(self):  # noqa: N802
        return True

    def sizeHint(self):  # noqa: N802
        return QSize(360, self.heightForWidth(360))

    def minimumSize(self):  # noqa: N802
        return QSize(0, 0)

    def heightForWidth(self, width):  # noqa: N802
        return self._arrange(QRect(0, 0, width, 0), place=False)

    def setGeometry(self, rect):  # noqa: N802
        super().setGeometry(rect)
        self._arrange(rect, place=True)

    def _arrange(self, rect, *, place):
        spacing = self.spacing()
        columns = self._column_count(rect.width())
        space = max(columns, rect.width() - (columns - 1) * spacing)
        y = rect.y()
        for first in range(0, self.count(), columns):
            cells = []
            for column, item in enumerate(self._items[first : first + columns]):
                left = space * column // columns
                width = space * (column + 1) // columns - left
                card = item.widget()
                if card is None:
                    height = item.sizeHint().height()
                else:
                    height = (
                        card.heightForWidth(width) if card.hasHeightForWidth() else card.sizeHint().height()
                    )
                cells.append(
                    (
                        item,
                        rect.x() + left + column * spacing,
                        width,
                        max(height, item.minimumSize().height()),
                    )
                )
            height = max(cell[3] for cell in cells)
            if place:
                for item, x, width, _ in cells:
                    item.setGeometry(QRect(x, y, width, height))
            y += height + spacing
        return max(0, y - rect.y() - spacing)
