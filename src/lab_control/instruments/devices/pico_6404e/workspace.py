"""PicoScope draft constraints and capture preparation for the shared oscilloscope page."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable

from lab_control.domain.instruments import DeviceCommand, DeviceError
from lab_control.domain.oscilloscope import engineering
from lab_control.ui.pages.monitoring.oscilloscope_drafts import DraftScopeControls


class PicoScopeControls(DraftScopeControls):
    def __init__(self, controller, device_id, draft, parent=None):
        super().__init__(controller, device_id, draft, parent, trigger_title="Pico 触发设置")
        self.session_id = ""
        self._on_ready: Callable[[], None] | None = None
        self._draft_commands = []
        self._current = {}
        self._reads: deque[tuple[int, list[str]]] = deque()
        self._commands: deque[DeviceCommand] = deque()
        self._stop_revision = 0

    def update_channel(self, ch):
        value = self.ranges[ch]
        maximum = (
            value.findData("5") if self.couplings[ch].currentData() == "DC50" else len(value.choices) - 1
        )
        value.setMaximum(maximum)
        input_range = float(value.currentData())
        self.range_labels[ch].setText("±" + engineering(input_range, "V"))
        limit = 1.25 if input_range <= 1 else 20
        self.offsets[ch].setRange(-limit, limit)
        self.sync_offset_slider(ch)
        for widget in (
            value,
            self.range_labels[ch],
            self.couplings[ch],
            self.offsets[ch],
            self.offset_sliders[ch],
        ):
            widget.setEnabled(self.checks[ch].isChecked())

    def desired_commands(self):
        values = self.draft()
        active = self.channels()
        if not active:
            raise DeviceError("请至少选择一个采集通道")
        commands = []
        for ch, params in values["channels"].items():
            commands.append(DeviceCommand("channel", params, ch))
        horizontal = (
            DeviceCommand("timebase", {"value": values["timebase"]})
            if values["kind"] == "waveform"
            else DeviceCommand("sample_interval", {"value": values["interval_us"] * 1e-6})
        )
        commands.append(horizontal)
        trigger = self.trigger_mode.currentData()
        if trigger is not None:
            ch = values["trigger_channel"]
            if ch not in active:
                raise DeviceError("请选择已勾选的通道作为触发通道")
            commands.append(
                DeviceCommand(
                    "trigger",
                    dict(
                        enabled=trigger,
                        threshold=values["threshold"],
                        direction=values["direction"],
                        timeout_us=values["timeout_us"],
                    ),
                    ch,
                )
            )
        for cmd in commands:
            self.controller.capabilities(self.device_id, cmd.channel).get(cmd.operation).validate(
                cmd.parameters
            )
        return commands

    def prepare(self, ready):
        if self.running:
            return
        try:
            self.error = ""
            self._draft_commands = self.desired_commands()
            self.controller.ensure_applicable(self.device_id)
            self.controller.begin_group(self.device_id)
            self.running = True
            self.session_id = self.controller.states[self.device_id]["sessionId"]
            self._stop_revision = self.controller.runtime.monitoring.stop_revision(self.device_id)
            self._on_ready = ready
            # Pico's native SDK supplies session-cached input settings. Read those
            # through the ordinary worker so other UI and SSH edits are respected.
            groups: dict[int, list[str]] = {}
            for cmd in self._draft_commands:
                groups.setdefault(cmd.channel, []).append(cmd.operation)
            self._reads = deque(groups.items())
            self._commands.clear()
            self._current = {}
            self.busy_changed.emit(True)
            self.next_step()
        except Exception as exc:
            self.failed(exc)

    def next_step(self):
        try:
            if self.controller.runtime.monitoring.stop_revision(self.device_id) != self._stop_revision:
                self.finish()
                return
            state = self.controller.states.get(self.device_id, {})
            if state.get("sessionId") != self.session_id or state.get("connectionState") not in {
                "connected",
                "busy",
            }:
                raise DeviceError("示波器会话已改变，请重新连接后采集")
            if self._reads:
                ch, names = self._reads.popleft()
                future = self.controller.runtime.sessions.submit(
                    self.device_id, "read_settings", (tuple(names), ch)
                )
                self.controller.watch(future, self.read_values, self.failed)
            elif self._draft_commands:
                for cmd in self._draft_commands:
                    current = self._current.get((cmd.channel, cmd.operation))
                    if cmd.operation == "channel" and not cmd.parameters["enabled"]:
                        if not isinstance(current, dict) or not current.get("enabled"):
                            continue
                    if not isinstance(current, dict):
                        current = {"value": current}
                    if current != cmd.parameters:
                        self._commands.append(cmd)
                self._draft_commands.clear()
                self.next_step()
            elif self._commands:
                self.controller.apply(
                    self.device_id, self._commands.popleft(), self.applied, self.failed, group_member=True
                )
            else:
                self.applied_draft = self.draft()
                ready = self._on_ready
                self.finish()
                if ready is not None:
                    ready()
        except Exception as exc:
            self.failed(exc)

    def read_values(self, readings):
        for reading in readings:
            self._current[(reading.channel, reading.operation)] = reading.value
        self.next_step()

    def applied(self, result):
        if result.outcome != "success":
            self.failed(DeviceError(result.error or "通道设置未确认"))
            return
        self.next_step()

    def finish(self):
        if self.running:
            self.running = False
            self.controller.end_group(self.device_id, refresh=False)
            self._on_ready = None
            self.busy_changed.emit(False)

    def failed(self, exc):
        self.error = f"采集准备失败：{exc}"
        self.finish()
        self.health.setText(self.error)
        self.controller.message.emit(self.error)
