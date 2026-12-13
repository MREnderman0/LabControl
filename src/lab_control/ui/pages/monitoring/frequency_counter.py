"""Frequency monitoring and recording with the instrument's existing settings."""

from __future__ import annotations

from contextlib import ExitStack

from PySide6.QtCore import QEvent, QSignalBlocker, QTimer
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lab_control.application.catalog import mode_applicable
from lab_control.application.controls import DataSource
from lab_control.domain.instruments import AcquisitionRequest, DeviceError
from lab_control.instruments.registry import DEVICE_DEFINITIONS
from lab_control.ui.kit import PageHeader
from lab_control.ui.pages.monitoring.channel_selection import selected_input, selection_key, single_input
from lab_control.ui.pages.monitoring.connection import refresh_reconnect_button
from lab_control.ui.pages.monitoring.frame import (
    chart_card,
    displayed_frame_saver,
    empty_label,
    page_layout,
    run_button,
    show_state,
)
from lab_control.ui.pages.monitoring.plot import LivePlot
from lab_control.ui.pages.monitoring.recording_state import (
    RecordingButton,
    recording_phase,
    recording_save_notice,
    update_recording_frame,
)
from lab_control.ui.pages.monitoring.timing import MonitoringInterval, actual_interval_text
from lab_control.ui.widgets.device_selector import DeviceSelector


class FrequencyCounterMonitoringPage(QWidget):
    """Display and record selected frequency channels without parameter editors."""

    source = DataSource("frequency", "频率", "scalar", "frequency", "frequency")

    def __init__(self, controller, add_card=None, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.device_id = ""
        self.channel_checks: dict[int, QCheckBox] = {}
        self.channel_notice = ""
        self.channel_group = QButtonGroup(self)
        self.channel_group.setExclusive(False)
        self.preferences = controller.runtime.repository.load_workspace(
            "monitoring_channels/frequency_counter", {}
        )
        if not isinstance(self.preferences, dict):
            self.preferences = {}

        layout = QVBoxLayout(self)
        page_layout(layout)
        header = PageHeader(self)
        self.selector = DeviceSelector(controller, "frequency_counter", self, compact=True)
        header.add_left(self.selector, 1)
        self.connection = QLabel(self)
        self.connection.setObjectName("sourceConnectionState")
        self.connection.hide()
        self.timing = MonitoringInterval(controller, self)
        header.add_right(self.timing)
        self.toggle_button = QPushButton("开始监测")
        self.toggle_button.clicked.connect(self.toggle_monitoring)
        header.add_right(self.toggle_button)
        layout.addWidget(header)

        self.empty = QLabel("请先从总览连接频率计数器，再选择设备。")
        empty_label(self.empty)
        layout.addWidget(self.empty, 1)

        self.channel_frame = QFrame()
        self.channel_frame.setObjectName("operationCard")
        # One compact row: what to choose on the left, the channels right after it.
        self.channel_layout = channel_layout = QHBoxLayout(self.channel_frame)
        self._channel_arrangement: tuple[QBoxLayout.Direction, int] | None = None
        self.channel_frame.installEventFilter(self)
        channel_layout.setContentsMargins(16, 10, 16, 10)
        channel_layout.setSpacing(20)
        self.channel_title = QLabel("等待通道识别")
        self.channel_title.setObjectName("mutedText")
        self.channel_title.setWordWrap(True)
        channel_layout.addWidget(self.channel_title)
        self.channel_grid = QGridLayout()
        self.channel_grid.setHorizontalSpacing(20)
        channel_layout.addLayout(self.channel_grid)
        channel_layout.addStretch(1)
        layout.addWidget(self.channel_frame)

        self.chart = QFrame()
        self.chart.setObjectName("spectrumChart")
        chart_layout = QVBoxLayout(self.chart)
        title_row = QHBoxLayout()
        title = QLabel("频率趋势（Hz）")
        title.setObjectName("powerMeterTitle")
        title_row.addWidget(title)
        title_row.addStretch()
        self.record_button = RecordingButton(self.chart)
        self.record_button.clicked.connect(self.record)
        title_row.addWidget(self.record_button)
        self.save_button = QPushButton("保存当前帧")
        self.save_button.clicked.connect(self.save)
        title_row.addWidget(self.save_button)
        chart_layout.addLayout(title_row)
        self.plot = LivePlot()
        self.plot.plot.frame_save_provider = lambda: displayed_frame_saver(self, self.device_id, "general")
        chart_layout.addWidget(self.plot, 1)
        self.status = QLabel("监测未开始。")
        self.status.setObjectName("mutedText")
        self.status.setWordWrap(True)
        chart_layout.addWidget(self.status)
        layout.addWidget(self.chart, 1)
        run_button(self.toggle_button)
        header.add_right(self.record_button)
        self.actual = QLabel("实际 — s/帧")
        self.status_dot = chart_card(self.chart, status=self.status, footer_extra=(self.actual,))
        self.selector.selected.connect(self.select_device)
        controller.refreshed.connect(self.refresh)
        controller.frame_ready.connect(self.refresh_frame)
        self.select_device(self.selector.device_id)

    def _key(self, device_id: str) -> str:
        return selection_key(self.controller, device_id)

    def request(self, channels: tuple[int, ...]) -> AcquisitionRequest:
        definition = DEVICE_DEFINITIONS.get(
            self.controller.records.get(self.device_id, {}).get("adapterId", "")
        )
        initiate = bool(definition and definition.acquisition_initiate_default)
        return AcquisitionRequest(
            kind="scalar",
            channels=channels,
            points=1,
            quantity="frequency",
            initiate=initiate,
            confirmed=initiate,
        )

    def channels(self) -> tuple[int, ...]:
        return tuple(channel for channel, check in self.channel_checks.items() if check.isChecked())

    def _save_channels(self) -> None:
        if self.device_id:
            saved = self.controller.runtime.repository.load_workspace(
                "monitoring_channels/frequency_counter", {}
            )
            self.preferences = saved if isinstance(saved, dict) else {}
            self.preferences[self._key(self.device_id)] = list(self.channels())
            self.controller.runtime.repository.save_workspace(
                "monitoring_channels/frequency_counter", self.preferences
            )

    def _clear_channels(self) -> None:
        while self.channel_grid.count():
            item = self.channel_grid.takeAt(0)
            widget = item.widget() if item else None
            if widget:
                if isinstance(widget, QCheckBox):
                    self.channel_group.removeButton(widget)
                widget.deleteLater()

    def select_device(self, device_id: str) -> None:
        self.device_id = device_id
        self.controller.focus_settings(device_id)
        self._clear_channels()
        self.channel_checks = {}
        self.channel_notice = ""
        self._sync_channels()
        self.plot.reset()
        self.chart.setVisible(bool(device_id))
        self.channel_frame.setVisible(bool(device_id))
        self.empty.setVisible(not device_id)
        self.timing.bind(device_id, "general")
        self.refresh()
        QTimer.singleShot(0, lambda: self.refresh_frame(device_id))

    def _sync_channels(self) -> None:
        snapshot = (
            self.controller.runtime.sessions.capability_snapshot(self.device_id) if self.device_id else None
        )
        channels = tuple(snapshot.channels) if snapshot is not None else ()
        self.channel_title.setText(
            f"选择显示与记录通道（已识别 {len(channels)} 路）" if channels else "等待通道识别"
        )
        single = single_input(self.controller, self.device_id)
        self.channel_group.setExclusive(single)
        if single:
            self.channel_title.setText("选择测量通道（每次仅测量一路）")
        if channels == tuple(self.channel_checks):
            return
        saved = self.preferences.get(self._key(self.device_id))
        saved_set = set(saved) if isinstance(saved, (list, tuple)) else set(channels)
        if single:
            saved_set = set(selected_input(self.controller, self.device_id, channels))
        task = self.controller.runtime.monitoring.snapshots().get(self.device_id, {})
        if task.get("running"):
            saved_set = set(task["channels"])
        missing = saved_set - set(channels)
        if missing:
            self.channel_notice = "已排除当前不可用的通道：" + "、".join(f"CH {ch}" for ch in sorted(missing))
        self._clear_channels()
        self.channel_checks = {}
        self._channel_arrangement = None
        for index, channel in enumerate(channels):
            check = QCheckBox(f"CH {channel}")
            self.channel_group.addButton(check)
            check.setChecked(channel in saved_set)
            check.toggled.connect(self.channels_changed)
            self.channel_checks[channel] = check
            self.channel_grid.addWidget(check, index // 8, index % 8)
        QTimer.singleShot(0, self, self._reflow_channels)

    def _reflow_channels(self) -> None:
        checks = list(self.channel_checks.values())
        if not checks:
            return
        margins = self.channel_layout.contentsMargins()
        available = self.channel_frame.width() - margins.left() - margins.right()
        gap = self.channel_grid.horizontalSpacing()
        cell = max(check.sizeHint().width() for check in checks)
        full_columns = min(8, len(checks))
        grid_width = full_columns * cell + (full_columns - 1) * gap
        inline_width = available - self.channel_title.sizeHint().width() - self.channel_layout.spacing()
        inline = inline_width >= grid_width
        direction = QBoxLayout.Direction.LeftToRight if inline else QBoxLayout.Direction.TopToBottom
        width = inline_width if inline else available
        columns = max(1, min(full_columns, (width + gap) // (cell + gap)))
        arrangement = (direction, columns)
        if arrangement == self._channel_arrangement:
            return
        self._channel_arrangement = arrangement
        self.channel_layout.setDirection(direction)
        for index, check in enumerate(checks):
            self.channel_grid.addWidget(check, index // columns, index % columns)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.channel_frame and event.type() == QEvent.Type.Resize:
            self._reflow_channels()
        return super().eventFilter(watched, event)

    def channels_changed(self) -> None:
        channels = self.channels()
        if single_input(self.controller, self.device_id) and len(channels) != 1:
            return
        self.channel_notice = ""
        self.plot.reset()
        self._save_channels()
        if self.device_id and self.controller.runtime.monitoring.snapshots().get(self.device_id, {}).get(
            "running"
        ):
            try:
                requests = (self.request(channels),) if channels else ()
                self.controller.runtime.monitoring.replace_requests(self.device_id, requests)
            except Exception as exc:
                self.controller.message.emit(str(exc))
        self.refresh()

    def start(self) -> None:
        if not self.device_id or not self.channels():
            return
        try:
            record = self.controller.records.get(self.device_id)
            if not record or not mode_applicable(record, "general"):
                raise DeviceError("此设备不支持频率监测", "unsupported")
            self.timing.interpretText()
            self.controller.start_monitoring(
                self.device_id,
                (self.request(self.channels()),),
                **self.timing.options(),
                mode="general",
            )
        except Exception as exc:
            self.controller.message.emit(str(exc))
        self.refresh()

    def toggle_monitoring(self) -> None:
        if self.controller.reconnect_if_needed(self.device_id):
            return
        task = self.controller.runtime.monitoring.snapshots().get(self.device_id, {})
        if task.get("running") or task.get("pending"):
            self.controller.watch(
                self.controller.runtime.monitoring.stop(self.device_id), lambda _result: self.refresh()
            )
        else:
            self.start()

    def record(self) -> None:
        try:
            task = self.controller.runtime.monitoring.snapshots().get(self.device_id, {})
            self.controller.set_recording(self.device_id, not task.get("recording"), mode="general")
        except Exception as exc:
            self.controller.message.emit(str(exc))
        self.refresh()

    def save(self) -> None:
        frame = self.plot.displayed_frame
        if frame is not None:
            self.controller.save_displayed_frame(self, self.device_id, frame, "general")

    def focus_card(self, spec: dict) -> None:
        self.selector.select(spec["device_id"])
        task = self.controller.runtime.monitoring.snapshots().get(self.device_id, {})
        wanted = set(task["channels"] if task.get("running") else spec.get("channels", ()))
        # An exclusive group can uncheck a second button when one is selected.
        with ExitStack() as blockers:
            for check in self.channel_checks.values():
                blockers.enter_context(QSignalBlocker(check))
            for channel, check in self.channel_checks.items():
                check.setChecked(channel in wanted)
        self.refresh()

    def refresh_frame(self, device_id: str) -> None:
        if device_id != self.device_id or not self.isVisible() or not self.channels():
            return
        service = self.controller.runtime.monitoring
        frames = service.recent(device_id, "scalar", "frequency")
        if not frames:
            latest = service.latest(device_id, "scalar", "frequency")
            frames = (latest,) if latest else ()
        for frame in frames:
            self.plot.show_frame(frame, self.source, self.channels())
        if self.plot.displayed_frame is not None:
            service.displayed(device_id, self.plot.displayed_frame)

    def refresh(self) -> None:
        self._sync_channels()
        state = self.controller.states.get(self.device_id, {})
        task = self.controller.runtime.monitoring.snapshots().get(self.device_id, {})
        update_recording_frame(self.chart, task)
        connected = state.get("connectionState") in {"connected", "busy"}
        self.connection.setText("已连接" if connected else state.get("connectionState", "未连接"))
        draining = recording_phase(task) == "draining"
        single = single_input(self.controller, self.device_id)
        locked = bool(task.get("running") or task.get("pending") or draining or state.get("controlsLocked"))
        for check in self.channel_checks.values():
            check.setEnabled(not task.get("recording") and not draining and not (single and locked))
        self.toggle_button.setText(
            "收尾中…" if draining else "停止监测" if task.get("running") else "开始监测"
        )
        run_button(self.toggle_button, bool(task.get("running")))
        show_state(self.status_dot, task, connected)
        self.toggle_button.setEnabled(
            bool((connected or task.get("running")) and self.channels() and not draining)
        )
        refresh_reconnect_button(self.toggle_button, self.controller, self.device_id, task)
        self.record_button.refresh(
            task,
            connected=connected,
            busy=draining,
            locked=bool(state.get("controlsLocked")),
        )
        self.save_button.setEnabled(self.plot.displayed_frame is not None and not task.get("display_saving"))
        waiting = bool(
            task.get("running")
            and self.controller.runtime.monitoring.latest(self.device_id, "scalar", "frequency") is None
        )
        self.status.setText(
            task.get("error")
            or task.get("notice")
            or self.channel_notice
            or task.get("recording_notice")
            or recording_save_notice(task)
            or ("等待有效频率读数…" if waiting else "")
            or (
                "监测中 · 正在逐帧记录"
                if task.get("recording")
                else "监测中 · 未保存数据"
                if task.get("running")
                else "监测未开始。"
            )
        )
        self.timing.refresh(task)
        self.actual.setText(actual_interval_text(task))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.controller.focus_settings(self.device_id)
        self.refresh()
        self.refresh_frame(self.device_id)
