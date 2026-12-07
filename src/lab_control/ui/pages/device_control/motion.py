"""Shared absolute-motion workspace; all writes use the common session validator.

Layout (frontend design system, "定位或单一设定量的通道卡"): a position card (status, large
reading, range bar with the draft target, serial / raw count / homing facts) beside a
positioning card (target field, hint, home and execute). Stop stays in the page header so it
is reachable whatever the scroll position or card state.
"""

from __future__ import annotations

import math

from PySide6.QtWidgets import (
    QBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from lab_control.application.settings_sync import SettingsSync
from lab_control.domain.instruments import DeviceCommand, Parameter, Quality
from lab_control.ui.kit import BigReadout, Card, Dot, EmptyState, PageHeader, RangeBar, ReadoutStrip, button
from lab_control.ui.kit.base import set_property
from lab_control.ui.pages.device_control.editors import ParameterEditor
from lab_control.ui.pages.monitoring.frame import page_layout
from lab_control.ui.styles import tokens as tk
from lab_control.ui.widgets.device_selector import DeviceSelector

IDLE_HINT = "输入目标后点击执行；编辑不会触发运动。"
DISPLAY_UNITS = {"deg": "°"}


def finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class MotionControlPage(QWidget):
    category = "motion_controller"
    # Page width under which the position and positioning cards stack.
    stacked_below = 720

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.device_id = ""
        self.session_id = ""
        self.busy = False
        self.notice = ""
        self.notice_kind = ""
        layout = QVBoxLayout(self)
        page_layout(layout)
        header = PageHeader(self)
        self.selector = DeviceSelector(controller, self.category, self, compact=True)
        header.add_left(self.selector, 1)
        self.stop_button = button("停止运动", "danger", "stop")
        self.stop_button.setToolTip("立即停止当前运动；连接可用时始终允许，不受普通操作门禁限制")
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
        self.cards_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.cards_row.setSpacing(12)

        self.readout_card = Card("实际位置", content, spacing=12)
        self.readout_card.header().insertWidget(0, Dot(tk.channel_color(1)))
        self.readout_card.header().addStretch()
        self.status = self.readout_card.add_status("等待同步", "warn")
        self.readout = BigReadout("实际角度 · 控制器回读", self)
        self.readout_card.body.addWidget(self.readout)
        self.bar = RangeBar(tk.channel_color(1))
        self.bar.setToolTip("回读在允许范围内的位置；琥珀三角为输入中的目标")
        self.readout_card.body.addWidget(self.bar)
        self.facts = ReadoutStrip({"serial": "序列号", "raw": "原始计数", "coordinate": "坐标"})
        self.serial = self.facts.cells["serial"].value
        self.readout_card.body.addWidget(self.facts)
        self.readout_card.body.addStretch(1)
        self.cards_row.addWidget(self.readout_card, 3)

        self.control_card = Card("绝对定位", content, spacing=10)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        target_title = QLabel("目标角度")
        target_title.setObjectName("controlTitle")
        title_row.addWidget(target_title)
        title_row.addStretch(1)
        self.target = ParameterEditor(Parameter(unit="deg"), self, label="目标角度", clamp=False)
        assert isinstance(self.target.input, QLineEdit)
        self.target_input = self.target.input
        # The range reads "low ～ high unit" on the title row; details stay in its tooltip.
        self.target.range_compact = True
        self.target.range_label.setWordWrap(False)
        title_row.addWidget(self.target.range_label)
        self.target.update_range_label()
        self.target.input.setPlaceholderText("输入绝对目标角度")
        self.target.input.clear()
        self.target.changed.connect(self.refresh)
        self.control_card.body.addLayout(title_row)
        self.control_card.body.addWidget(self.target)
        self.feedback = QLabel(IDLE_HINT)
        self.feedback.setObjectName("cardNote")
        self.feedback.setWordWrap(True)
        self.control_card.body.addWidget(self.feedback)
        self.control_card.body.addStretch(1)
        actions = self.control_card.footer()
        self.home_button = button("回零", icon="home")
        self.home_button.setToolTip("确认后移动到参考点并重建坐标")
        self.home_button.clicked.connect(self.home)
        self.move_button = button("执行定位", "primary")
        self.move_button.clicked.connect(lambda: self.send("move_absolute"))
        actions.addWidget(self.home_button)
        actions.addStretch(1)
        actions.addWidget(self.move_button)
        self.cards_row.addWidget(self.control_card, 2)

        column.addLayout(self.cards_row)
        # Stretch factor 1: leftover height goes below the cards instead of into them.
        column.addStretch(1)
        self.scroll_area.setWidget(content)
        layout.addWidget(self.scroll_area, 1)
        self.selector.selected.connect(self.select_device)
        controller.refreshed.connect(self.refresh)
        self.select_device(self.selector.device_id)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        direction = (
            QBoxLayout.Direction.TopToBottom
            if self.width() < self.stacked_below
            else QBoxLayout.Direction.LeftToRight
        )
        if self.cards_row.direction() != direction:
            self.cards_row.setDirection(direction)

    def select_device(self, device_id: str):
        self.device_id, self.session_id, self.notice, self.notice_kind = device_id, "", "", ""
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
        self.facts.set("serial", identity.get("serial") or "—")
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
            self.notice_kind = ""
        angle = motion.get("angle")
        self.readout.set(f"{angle:.4f}" if finite(angle) else "—", "°")
        self.readout.setEnabled(current)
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
        raw = motion.get("raw_position")
        self.facts.set("raw", str(raw) if raw is not None else "—")
        self.facts.set(
            "coordinate",
            "已回零" if motion.get("coordinate_valid") else "未核实 · 未回零" if current else "—",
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
        spec = cap.parameters["value"] if cap else None
        self.bar.set_range(
            spec.minimum if spec else None,
            spec.maximum if spec else None,
            DISPLAY_UNITS.get(spec.unit, spec.unit) if spec else "°",
        )
        self.bar.set_value(angle if finite(angle) else None)
        self.bar.setEnabled(current)
        self.move_button.setEnabled(bool(normal and cap and cap.available and valid))
        has_draft = bool(self.target_input.text().strip())
        target = None
        if has_draft:
            # Out-of-range drafts still get a (red) marker, so read the text, not the validator.
            try:
                target = float(self.target_input.text()) * (self.target.unit.currentData() or 1)
            except ValueError:
                target = None
        self.bar.set_target(target if finite(target) else None)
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
        text = self.notice or reason or IDLE_HINT
        kind = self.notice_kind if self.notice else "warn" if reason else ""
        set_property(self.feedback, "kind", kind or None)
        if self.feedback.text() != text:
            self.feedback.setText(text)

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
                    success = result.outcome == "success"
                    self.notice = result.user_message if success else result.error or "设备状态未知"
                    self.notice_kind = "" if success else "err"
                self.controller.runtime.monitoring.refresh_settings(key)
                self.refresh()

            def failed(exc):
                self.busy = False
                if key == self.device_id:
                    self.notice, self.notice_kind = str(exc), "err"
                self.refresh()

            self.controller.apply(key, DeviceCommand(operation, parameters, confirmed=True), done, failed)
        except Exception as exc:
            self.busy = False
            self.notice, self.notice_kind = str(exc), "err"
        self.refresh()
