"""Shared power-channel view for mode-dependent physical quantities.

One card per channel: the measured feedback is the primary reading, with its position inside the
writable range; the mode is a segmented choice; the target is a blank draft that is never inferred
from feedback. Devices without a target register read back only what this session sent.
"""

from __future__ import annotations

import math
from typing import Any

import shiboken6
from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QMessageBox, QVBoxLayout

from lab_control.application.settings_sync import SettingsSync
from lab_control.domain.instruments import DeviceCommand, Quality
from lab_control.ui.kit import BigReadout, Card, Dot, ElideLabel, RangeBar, Segmented, button, label
from lab_control.ui.kit.base import set_property
from lab_control.ui.kit.numeric import number_text
from lab_control.ui.pages.device_control.editors import ParameterEditor
from lab_control.ui.styles import tokens as tk

MODES = (("闭环 · 角度", "CLOSED"), ("开环 · 电压", "OPEN"))
HEALTH_LABELS = {"正常": "已同步"}
NO_TARGET = "本会话暂无已核对目标"
TARGET_TIP = "设备不提供目标寄存器回读；这里只显示本会话发送并核对过反馈的目标，实际值以上方回读为准。"


def finite(value: Any) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


class ModeControlledChannel(Card):
    """Separate user drafts from feedback; never infer a setpoint from a reading."""

    def __init__(self, controller, device_id, channel, parent=None, *, selector=None):
        super().__init__(f"CH{channel}", parent, spacing=12)
        self.controller, self.device_id, self.channel = controller, device_id, channel
        self.selector = selector
        self.editors: dict[str, Any] = {}  # Compatible with the shared page's editor iteration.
        self.busy = False
        self.ready = False
        self.mode = None
        self.last_mode = None
        self.context = None
        self.operation = "angle"
        self.field: ParameterEditor | None = None
        color = tk.channel_color(channel)
        self.header().insertWidget(0, Dot(color))
        self.header().addStretch()
        self.count = self.add_status("等待同步", "warn")

        self.readout = BigReadout("实际角度", self)
        self.actual = self.readout.value
        self.body.addWidget(self.readout)
        self.bar = RangeBar(color, self)
        self.body.addWidget(self.bar)

        self.row = QHBoxLayout()
        self.row.setSpacing(8)
        self.row.addWidget(label("控制模式", "muted", self))
        self.row.addStretch()
        self.mode_select = Segmented(MODES, self)
        self.mode_select.clear_current()
        self.mode_select.changed.connect(self.change_mode)
        self.row.addWidget(self.mode_select)
        self.constant_mode = label("恒压 · 只读", "", self)
        self.row.addWidget(self.constant_mode)
        self.row.addStrut(self.mode_select.sizeHint().height())
        self.body.addLayout(self.row)

        self.target_row = QHBoxLayout()
        self.target_row.setSpacing(8)
        self.target_title = label("目标角度", "", self)
        self.target_title.setObjectName("controlTitle")
        self.target_row.addWidget(self.target_title)
        self.target_row.addStretch()
        self.body.addLayout(self.target_row)
        self.fields = QVBoxLayout()
        self.fields.setSpacing(0)
        self.body.addLayout(self.fields)
        self.readonly_note = QLabel("恒压通道只回读电压，不接受设值和模式切换。", self)
        self.readonly_note.setObjectName("mutedText")
        self.readonly_note.setWordWrap(True)
        self.body.addWidget(self.readonly_note)
        # Outcome of the last write when it needs attention; success shows in the footer.
        self.note = QLabel(self)
        self.note.setObjectName("cardNote")
        self.note.setWordWrap(True)
        self.body.addWidget(self.note)
        self.note.hide()
        self.body.addStretch()

        self.send = button("应用", variant="primary")
        self.send.clicked.connect(self.submit_target)
        footer = self.footer()
        footer.addStrut(self.send.sizeHint().height())
        self.last_sent = ElideLabel(NO_TARGET, self)
        self.last_sent.setObjectName("cardMeta")
        self.last_sent.setToolTip(TARGET_TIP)
        footer.addWidget(self.last_sent, 1)
        footer.addWidget(self.send)
        controller.refreshed.connect(self.refresh)
        self.refresh()

    def reading(self, op, state):
        frame = self.controller.runtime.sessions.readback_frames(self.device_id).get((self.channel, op))
        health, _ = self.controller.runtime.monitoring.settings_status(self.device_id, ((self.channel, op),))
        if (
            health != "正常"
            or not frame
            or not SettingsSync.current(frame, state)
            or frame.reading.quality not in {Quality.GOOD, Quality.SIMULATED}
        ):
            return None
        value = frame.reading.value
        return value.get("value") if isinstance(value, dict) else value

    def _replace_field(self, spec, constant):
        if self.field is not None:
            # The compact range label sits on the title row, outside the editor's own layout.
            self.target_row.removeWidget(self.field.range_label)
            self.field.range_label.hide()
            self.field.range_label.deleteLater()
            self.fields.removeWidget(self.field)
            self.field.hide()
            self.field.deleteLater()
            self.field = None
        if constant:
            return
        self.field = ParameterEditor(spec, self, label="目标值", clamp=False)
        self.field.range_compact = True
        self.field.range_label.setWordWrap(False)
        self.target_row.addWidget(self.field.range_label)
        self.field.update_range_label()
        self.field.changed.connect(self.validate_draft)
        if isinstance(self.field.input, QLineEdit):
            self.field.input.returnPressed.connect(self.submit_target)
        self.fields.addWidget(self.field)

    def _show_note(self, text: str = "", kind: str = "") -> None:
        set_property(self.note, "kind", kind or None)
        if self.note.text() != text:
            self.note.setText(text)
        self.note.setVisible(bool(text))

    def refresh(self):
        state = self.controller.states.get(self.device_id, {})
        schema = self.controller.capabilities(self.device_id, self.channel)
        caps = {c.name: c for c in schema.operations}
        measured_angle = caps.get("measured_angle")
        constant = bool(measured_angle and not measured_angle.available)
        mode = self.reading("loop_mode", state)
        source = self.reading("input_source", state)
        self.mode = mode if isinstance(mode, str) and mode in {"OPEN", "CLOSED"} else None
        if self.mode is not None:
            self.last_mode = self.mode
        # A different channel's write temporarily invalidates all frame versions.
        # Keep this channel's draft disabled until fresh reads arrive; only an
        # actual mode/range/connection change makes that draft inapplicable.
        self.operation = "angle" if self.last_mode != "OPEN" else "voltage"
        cap = caps[self.operation]
        spec = cap.parameters["value"]
        connected = state.get("connectionState") in {"connected", "busy"}
        context = (state.get("sessionId"), self.last_mode, spec, constant, connected)
        if context != self.context:
            self.context = context
            self._replace_field(spec, constant)
        self.mode_select.show_current(self.mode)
        self.mode_select.setVisible(not constant)
        self.constant_mode.setVisible(constant)
        self.target_title.setVisible(not constant)
        self.target_title.setText("目标电压" if self.operation == "voltage" else "目标角度")
        self.readonly_note.setVisible(constant)
        self.send.setVisible(not constant)

        feedback = "measured_voltage" if constant or self.last_mode == "OPEN" else "measured_angle"
        value = self.reading(feedback, state) if constant or self.mode else None
        unit = "V" if feedback == "measured_voltage" else "mrad"
        valid = finite(value)
        self.readout.set(
            number_text(value) if valid else "—",
            unit,
            "实际电压" if feedback == "measured_voltage" else "实际角度",
        )
        target_spec = spec if not constant else None
        # Live writable range first; a fixed channel falls back to its feedback range.
        specs = [target_spec]
        for source_caps in (schema, self.controller.declared_capabilities(self.device_id, self.channel)):
            feedback_cap = next((c for c in source_caps.operations if c.name == feedback), None)
            specs.append(feedback_cap.parameters.get("value") if feedback_cap else None)
        low, high = next(
            (
                (s.minimum, s.maximum)
                for s in specs
                if s is not None and finite(s.minimum) and finite(s.maximum) and s.maximum > s.minimum
            ),
            (None, None),
        )
        self.bar.set_range(low, high, unit)
        self.bar.set_value(value if valid else None)
        self.bar.setEnabled(connected and valid)

        health, reason = self.controller.runtime.monitoring.settings_status(
            self.device_id,
            ((self.channel, "loop_mode"), (self.channel, "input_source"), (self.channel, feedback)),
        )
        display_health = "发送中" if self.busy else "任务占用" if state.get("controlsLocked") else health
        kind = "neutral" if not connected else "ok" if display_health == "正常" else "warn"
        if health in {"异常", "同步异常", "同步失败"}:
            kind = "err"
        self.count.set(HEALTH_LABELS.get(display_health, display_health), kind)
        self.count.setToolTip(reason)
        self.ready = bool(
            health == "正常"
            and self.mode
            and source == "DIGITAL"
            and not self.busy
            and not state.get("controlPending")
            and not state.get("controlsLocked")
            and not state.get("capabilityStale", True)
            and self.device_id not in self.controller.group_devices
            and state.get("activeTask") not in {"continuous_acquisition", "acquire", "observe"}
        )
        self.mode_select.setEnabled(self.ready and caps["loop_mode"].writable)
        if self.ready and source == "DIGITAL":
            self.mode_select.setToolTip("切换前会确认；无扰切换尚未验证")
        elif source == "ANALOG":
            self.mode_select.setToolTip("当前为模拟输入，软件不接管设值")
        else:
            self.mode_select.setToolTip(reason)
        if self.field:
            self.field.setEnabled(self.ready and cap.writable)
        # Receipts belong to the device session, including writes from other public entry points.
        # Recreating a card must not erase them or turn feedback into a target.
        receipt = self.controller.runtime.sessions.last_applied(self.device_id, self.channel)
        sent = NO_TARGET
        if receipt is not None and receipt.operation == self.operation:
            target = receipt.requested.get("value")
            if finite(target):
                when = QDateTime.fromString(receipt.timestamp, Qt.DateFormat.ISODateWithMs)
                local_time = when.toLocalTime().toString("HH:mm:ss") if when.isValid() else "时间未知"
                target_unit = "mrad" if receipt.operation == "angle" else "V"
                sent = f"本会话目标 {number_text(target)} {target_unit} · {local_time}"
        if constant:
            sent = "只读通道"
        if self.last_sent.text() != sent:
            self.last_sent.setText(sent)
        self.validate_draft()

    def validate_draft(self):
        valid = False
        target = None
        if self.field:
            text = self.field.input.text() if isinstance(self.field.input, QLineEdit) else ""
            # Drawing a draft does not authorize it: keep a finite out-of-range target
            # visible in red, while the validated value below still gates every write.
            try:
                draft = float(text) * (self.field.unit.currentData() or 1)
                if finite(draft):
                    target = draft
            except (ValueError, TypeError, OverflowError):
                pass
            try:
                value = self.field.value()
                self.controller.capabilities(self.device_id, self.channel).get(self.operation).validate(
                    {"value": value}
                )
                valid = True
            except Exception as exc:
                if text:
                    self.field.feedback.setText(str(exc))
            if self.field.box:
                self.field.box.set_state("dirty", bool(text))
                self.field.box.set_state("error", bool(text) and not valid)
            if valid:
                self.field.feedback.clear()
            if not text:
                target = None
        self.bar.set_target(target)
        self.send.setEnabled(bool(self.ready and valid and self.field and self.field.isEnabled()))

    def _current_target(self):
        # A queued click or an open confirmation may outlive the selected page.
        return (
            shiboken6.isValid(self)
            and self.isVisible()
            and (self.selector is None or self.selector.matches_device(self.device_id))
        )

    def submit_target(self):
        if not self._current_target():
            return
        self.refresh()
        if not self.send.isEnabled() or self.field is None:
            return
        self.submit(DeviceCommand(self.operation, {"value": self.field.value()}, self.channel, True))

    def change_mode(self, target=None):
        # The segmented control mirrors read-back state only; a click is a request.
        if not self._current_target():
            return
        self.mode_select.show_current(self.mode)
        if not self.ready or target not in {"OPEN", "CLOSED"} or target == self.mode:
            return
        context = self.context
        if (
            QMessageBox.question(
                self,
                "切换开闭环",
                f"切换 CH{self.channel} 模式可能改变位置。当前尚未验证无扰切换；确认切换？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        if not self._current_target():
            return
        self.refresh()
        if self.ready and self.context == context:
            self.submit(DeviceCommand("loop_mode", {"value": target}, self.channel, True))

    def submit(self, command):
        self.busy = True
        self._show_note()
        self.refresh()
        try:
            self.controller.apply(self.device_id, command, self.completed, self.failed)
        except Exception as e:
            self.failed(e)

    def completed(self, result):
        if not shiboken6.isValid(self):
            return
        self.busy = False
        operation = getattr(result, "operation", "")
        if result.outcome == "success":
            self._show_note()
            value = (getattr(result, "requested", None) or {}).get("value")
            if operation in {"angle", "voltage"} and finite(value):
                # The draft is applied; the footer keeps what was sent, the readout what was reached.
                if self.field is not None and isinstance(self.field.input, QLineEdit):
                    self.field.input.setText("")
        else:
            message = result.user_message or result.error or result.outcome
            self._show_note(message, "warn" if result.outcome == "partial" else "err")
        self.controller.runtime.monitoring.refresh_settings(self.device_id)
        self.refresh()

    def failed(self, error):
        if shiboken6.isValid(self):
            self.busy = False
            self._show_note(str(error), "err")
            self.controller.runtime.monitoring.refresh_settings(self.device_id)
            self.refresh()
