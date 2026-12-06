"""Shared power-channel view for mode-dependent physical quantities."""

from __future__ import annotations

import math
from typing import Any

import shiboken6
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QVBoxLayout

from lab_control.application.settings_sync import SettingsSync
from lab_control.domain.instruments import DeviceCommand, Quality
from lab_control.ui.kit import Card, Dot, ReadoutStrip, button, label
from lab_control.ui.kit.numeric import number_text
from lab_control.ui.pages.device_control.editors import ParameterEditor
from lab_control.ui.styles import tokens as tk
from lab_control.ui.widgets.workspace_combo import WorkspaceComboBox


class ModeControlledChannel(Card):
    """Separate user drafts from feedback; never infer a setpoint from a reading."""

    def __init__(self, controller, device_id, channel, parent=None):
        super().__init__(f"CH{channel}", parent)
        self.controller, self.device_id, self.channel = controller, device_id, channel
        self.editors: dict[str, Any] = {}  # Compatible with the shared page's editor iteration.
        self.busy = False
        self.mode = None
        self.last_mode = None
        self.context = None
        self.operation = "angle"
        self.field = None
        self.header().insertWidget(0, Dot(tk.channel_color(channel)))
        self.header().addStretch()
        self.count = self.add_status("等待同步", "warn")
        self.readout = ReadoutStrip({"actual": "实际角度"})
        self.body.addWidget(self.readout)
        self.actual = self.readout.cells["actual"].value
        self.row = QHBoxLayout()
        self.body.addLayout(self.row)
        self.row.addWidget(label("控制模式", "muted", self))
        self.mode_select = WorkspaceComboBox(self)
        self.mode_select.addItem("模式未知", None)
        self.mode_select.addItem("闭环 · 角度", "CLOSED")
        self.mode_select.addItem("开环 · 电压", "OPEN")
        self.mode_select.activated.connect(self.change_mode)
        self.row.addStretch()
        self.row.addWidget(self.mode_select, 1)
        self.row.addStrut(self.mode_select.sizeHint().height())
        self.constant_mode = label("恒压 · 只读", "", self)
        self.row.addWidget(self.constant_mode)
        self.target_title = label("目标角度", "", self)
        self.body.addWidget(self.target_title)
        self.fields = QVBoxLayout()
        self.body.addLayout(self.fields)
        self.send = button("发送", variant="primary")
        self.send.clicked.connect(self.submit_target)
        footer = self.footer()
        footer.addStrut(self.send.sizeHint().height())
        self.readonly_label = label("仅回读", "muted", self)
        footer.addStretch()
        footer.addWidget(self.readonly_label)
        footer.addWidget(self.send)
        self.note = QLabel("目标仅为本次输入，实际回读不代表当前设定值。", self)
        self.note.setObjectName("mutedText")
        self.note.setWordWrap(True)
        self.body.addWidget(self.note)
        self.body.addStretch()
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
            if self.field is not None:
                self.fields.removeWidget(self.field)
                self.field.hide()
                self.field.deleteLater()
                self.field = None
            if not constant:
                self.field = ParameterEditor(spec, self, label="目标值", clamp=False)
                self.field.changed.connect(self.validate_draft)
                self.fields.addWidget(self.field)
        self.mode_select.setCurrentIndex(max(0, self.mode_select.findData(self.mode)))
        self.mode_select.setVisible(not constant)
        self.constant_mode.setVisible(constant)
        self.target_title.setVisible(not constant)
        self.target_title.setText("目标电压" if self.operation == "voltage" else "目标角度")
        self.readonly_label.setVisible(constant)
        self.send.setVisible(not constant)
        feedback = "measured_voltage" if constant or self.last_mode == "OPEN" else "measured_angle"
        value = self.reading(feedback, state) if constant or self.mode else None
        unit = "V" if feedback == "measured_voltage" else "mrad"
        valid = isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)
        self.readout.set(
            "actual",
            f"{number_text(value) if valid else '—'} {unit}",
            "实际电压" if feedback == "measured_voltage" else "实际角度",
        )
        health, reason = self.controller.runtime.monitoring.settings_status(
            self.device_id,
            ((self.channel, "loop_mode"), (self.channel, "input_source"), (self.channel, feedback)),
        )
        display_health = "发送中" if self.busy else "任务占用" if state.get("controlsLocked") else health
        kind = "neutral" if not connected else "ok" if display_health == "正常" else "warn"
        if health in {"异常", "同步异常", "同步失败"}:
            kind = "err"
        self.count.set(display_health, kind)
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
        if self.field:
            self.field.setEnabled(self.ready and cap.writable)
        if constant:
            self.note.setText("恒压通道仅提供状态与电压回读，不接受设值和模式切换。")
        self.validate_draft()

    def validate_draft(self):
        valid = False
        if self.field:
            try:
                value = self.field.value()
                self.controller.capabilities(self.device_id, self.channel).get(self.operation).validate(
                    {"value": value}
                )
                valid = True
            except Exception as exc:
                if self.field.input.text():
                    self.field.feedback.setText(str(exc))
            if self.field.box:
                self.field.box.set_state("dirty", bool(self.field.input.text()))
                self.field.box.set_state("error", bool(self.field.input.text()) and not valid)
            if valid:
                self.field.feedback.clear()
        self.send.setEnabled(
            bool(getattr(self, "ready", False) and valid and self.field and self.field.isEnabled())
        )

    def submit_target(self):
        self.refresh()
        if not self.send.isEnabled() or self.field is None:
            return
        self.submit(DeviceCommand(self.operation, {"value": self.field.value()}, self.channel, True))

    def change_mode(self, *_):
        target = self.mode_select.currentData()
        self.mode_select.setCurrentIndex(max(0, self.mode_select.findData(self.mode)))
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
        self.refresh()
        if self.ready and self.context == context:
            self.submit(DeviceCommand("loop_mode", {"value": target}, self.channel, True))

    def submit(self, command):
        self.busy = True
        self.refresh()
        try:
            self.controller.apply(self.device_id, command, self.completed, self.failed)
        except Exception as e:
            self.failed(e)

    def completed(self, result):
        if not shiboken6.isValid(self):
            return
        self.busy = False
        self.note.setText(result.user_message or result.error or result.outcome)
        self.controller.runtime.monitoring.refresh_settings(self.device_id)
        self.refresh()

    def failed(self, error):
        if shiboken6.isValid(self):
            self.busy = False
            self.note.setText(str(error))
            self.controller.runtime.monitoring.refresh_settings(self.device_id)
            self.refresh()
