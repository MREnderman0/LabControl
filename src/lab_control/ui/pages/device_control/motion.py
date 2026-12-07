"""Shared absolute-motion workspace; all writes use the common session validator."""

from __future__ import annotations

import math

from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QMessageBox, QScrollArea, QVBoxLayout, QWidget

from lab_control.application.settings_sync import SettingsSync
from lab_control.domain.instruments import DeviceCommand, Parameter, Quality
from lab_control.ui.kit import BigReadout, Card, EmptyState, PageHeader, button, label
from lab_control.ui.pages.device_control.editors import ParameterEditor
from lab_control.ui.pages.monitoring.frame import page_layout
from lab_control.ui.widgets.device_selector import DeviceSelector


class MotionControlPage(QWidget):
    category = "motion_controller"

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.device_id = ""
        self.session_id = ""
        self.busy = False
        self.notice = ""
        layout = QVBoxLayout(self)
        page_layout(layout)
        header = PageHeader(self)
        self.selector = DeviceSelector(controller, self.category, self, compact=True)
        header.add_left(self.selector, 1)
        self.stop_button = button("停止运动", "danger")
        self.stop_button.clicked.connect(lambda: self.send("stop"))
        header.add_right(self.stop_button)
        layout.addWidget(header)
        self.empty = EmptyState("暂无运动控制器", "连接控制器并核对串号后可读取位置。")
        layout.addWidget(self.empty)
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        content = QWidget()
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 0, 0)
        self.readout_card = Card("实际位置", content)
        self.readout_card.header().addStretch()
        self.status = self.readout_card.add_status("等待同步", "warn")
        self.serial = label("序列号 —", "muted")
        self.readout_card.body.addWidget(self.serial)
        self.readout = BigReadout("控制器位置回读", self)
        self.readout_card.body.addWidget(self.readout)
        self.details = label("尚未读取坐标状态", "muted")
        self.details.setWordWrap(True)
        self.readout_card.body.addWidget(self.details)
        column.addWidget(self.readout_card)
        self.control_card = Card("角度定位", content)
        self.target = ParameterEditor(Parameter(unit="deg"), self, label="目标角度", clamp=False)
        assert isinstance(self.target.input, QLineEdit)
        self.target_input = self.target.input
        self.target.input.setPlaceholderText("输入绝对目标角度")
        self.target.input.clear()
        self.target.changed.connect(self.refresh)
        self.control_card.body.addWidget(self.target)
        self.feedback = label("输入目标后点击执行；编辑不会触发运动。", "muted")
        self.feedback.setWordWrap(True)
        self.control_card.body.addWidget(self.feedback)
        actions = QHBoxLayout()
        self.home_button = button("回零")
        self.home_button.clicked.connect(self.home)
        self.move_button = button("执行定位", "primary")
        self.move_button.clicked.connect(lambda: self.send("move_absolute"))
        actions.addWidget(self.home_button)
        actions.addStretch()
        actions.addWidget(self.move_button)
        self.control_card.body.addLayout(actions)
        column.addWidget(self.control_card)
        column.addStretch()
        self.scroll_area.setWidget(content)
        layout.addWidget(self.scroll_area, 1)
        self.selector.selected.connect(self.select_device)
        controller.refreshed.connect(self.refresh)
        self.select_device(self.selector.device_id)

    def select_device(self, device_id: str):
        self.device_id, self.session_id, self.notice = device_id, "", ""
        self.target_input.clear()
        self.controller.focus_settings(device_id, ((1, "position"), (1, "motion_status")))
        self.refresh()

    def refresh(self):
        key = self.device_id
        self.empty.setVisible(not key)
        self.scroll_area.setVisible(bool(key))
        state = self.controller.states.get(key, {})
        if self.session_id != state.get("sessionId", ""):
            self.session_id = state.get("sessionId", "")
            self.target_input.clear()
        connected = state.get("connectionState") in {"connected", "busy"}
        live = connected or state.get("connectionState") == "degraded"
        caps = {c.name: c for c in self.controller.capabilities(key).operations} if key else {}
        identity = self.controller.records.get(key, {}).get("identity", {})
        self.serial.setText("序列号  " + (identity.get("serial") or "—"))
        frames = self.controller.runtime.sessions.readback_frames(key)
        health, _ = self.controller.runtime.monitoring.settings_status(key, ((1, "motion_status"),))
        frame = frames.get((1, "motion_status"))
        current = bool(
            frame
            and SettingsSync.current(frame, state)
            and frame.reading.quality in {Quality.GOOD, Quality.SIMULATED}
            and health == "正常"
        )
        motion = frame.reading.value if current and frame and isinstance(frame.reading.value, dict) else {}
        if (
            current
            and not motion.get("moving")
            and not motion.get("pending")
            and self.notice.startswith("命令已受理")
        ):
            self.notice = "目标位置已核对" if motion.get("arrived") else "已停止，位置与状态已更新"
        angle = motion.get("angle")
        self.readout.set(
            f"{angle:.4f}" if isinstance(angle, (float, int)) and math.isfinite(angle) else "—", "°"
        )
        status = (
            "运动中"
            if motion.get("moving")
            else "命令已受理 · 待核对"
            if motion.get("pending")
            else "已到位"
            if motion.get("arrived")
            else "未回零"
            if current and not motion.get("coordinate_valid")
            else "静止"
            if current
            else health
        )
        self.status.set_text(status)
        self.status.set_kind(
            "err"
            if health == "同步异常"
            else "ok"
            if current and motion.get("coordinate_valid") and not motion.get("pending")
            else "warn"
        )
        self.details.setText(
            f"原始计数 {motion.get('raw_position', '—')}  ·  "
            + ("坐标已回零" if motion.get("coordinate_valid") else "坐标未核实 / 未回零")
        )
        normal = (
            connected
            and current
            and not self.busy
            and not state.get("controlsLocked")
            and not state.get("controlPending")
        )
        cap = caps.get("move_absolute")
        valid = False
        if cap:
            self.target.set_spec(cap.parameters["value"])
            try:
                cap.validate({"value": self.target.value()})
                valid = True
            except Exception:
                pass
        self.move_button.setEnabled(bool(normal and cap and cap.available and valid))
        has_draft = bool(self.target_input.text().strip())
        if self.target.box is not None:
            self.target.box.set_state("dirty", has_draft and valid)
            self.target.box.set_state("error", has_draft and not valid)
        self.target.feedback.setText("请输入允许范围内的有效角度" if has_draft and not valid else "")
        home = caps.get("home")
        self.home_button.setEnabled(bool(normal and home and home.available))
        stop = caps.get("stop")
        self.stop_button.setEnabled(bool(live and stop and stop.safe_stop and stop.available))
        self.target.setEnabled(bool(connected and not state.get("controlsLocked")))
        reason = cap.reason if cap and not cap.available else ""
        self.feedback.setText(self.notice or reason or "输入目标后点击执行；编辑不会触发运动。")

    def home(self):
        if (
            QMessageBox.question(self, "回零", "回零会使该轴移动至参考点。确认行程无障碍后执行？")
            == QMessageBox.StandardButton.Yes
        ):
            self.send("home")

    def send(self, operation: str):
        try:
            parameters = {"value": self.target.value()} if operation == "move_absolute" else {}
            self.busy = True
            key = self.device_id

            def done(result):
                self.busy = False
                if key == self.device_id:
                    self.notice = (
                        result.user_message if result.outcome == "success" else result.error or "设备状态未知"
                    )
                self.controller.runtime.monitoring.refresh_settings(key)
                self.refresh()

            def failed(exc):
                self.busy = False
                if key == self.device_id:
                    self.notice = str(exc)
                self.refresh()

            self.controller.apply(key, DeviceCommand(operation, parameters, confirmed=True), done, failed)
        except Exception as exc:
            self.busy = False
            self.notice = str(exc)
        self.refresh()
