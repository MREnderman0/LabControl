"""Two angle axes plus an immutable constant-voltage channel."""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Any

from lab_control.domain.instruments import (
    ApplyResult,
    CapabilitySet,
    DeviceCommand,
    DeviceError,
    DeviceIdentity,
    DeviceStatus,
    ParameterReading,
    Quality,
    Unsupported,
    ValidationError,
)
from lab_control.instruments.base import ScpiAdapter
from lab_control.instruments.common.coremorrow import build_read, parse_frame
from lab_control.instruments.common.coremorrow_fixtures import HexFixtureTransport
from lab_control.transport.base import MockTransport

from . import protocol as wire
from .profile import MODEL, capability_schema


class E70Adapter(ScpiAdapter):
    SETTLE_TIMEOUT = 2.0
    SETTLE_INTERVAL = 0.1

    def __init__(self, transport, profile, config):
        super().__init__(transport, profile, config)
        self.wire_transport: Any = (
            HexFixtureTransport(transport) if isinstance(transport, MockTransport) else transport
        )
        options = [o.split("=", 1)[1] for o in config.options if o.startswith("address=")]
        if len(options) > 1:
            raise ValidationError("Only one E70 address is permitted")
        try:
            self.address = int(options[0], 0) if options else 1
        except ValueError as e:
            raise ValidationError("E70 address must be an integer") from e
        if not 1 <= self.address <= 255:
            raise ValidationError("E70 broadcast addresses are not permitted")
        self.settings: dict[str, Any] = {}
        self.ranges: dict[int, dict[str, float]] = {}
        self.modes: dict[int, str] = {}
        self.inputs: dict[int, str] = {}
        self.last_targets: dict[tuple[int, str], float] = {}
        self.verified = False
        self.uncertain = False

    def _query(self, command, channel=None):
        request = build_read(self.address, command, payload=b"" if channel is None else bytes((channel - 1,)))
        return parse_frame(
            self.wire_transport.query_frame(request), address=self.address, command_b3=command, command_b4=0
        )

    def identify(self):
        self.verified = False
        self.ranges.clear()
        self.modes.clear()
        self.inputs.clear()
        self.last_targets.clear()
        model = self._query(wire.READ_MODEL)
        if model.payload != bytes((wire.MODEL_CODE,)):
            raise DeviceError("Controller model is not E70.D3S-L", "identity_conflict")
        config = wire.power_config(self._query(wire.READ_CONFIG))
        stage = wire.stage_config(self._query(wire.READ_STAGE))
        if stage["channels"] != 3 or not stage["constant_voltage"] or stage["motion_type"] != 1:
            raise DeviceError("E70 angle/constant-voltage pairing does not match", "identity_conflict")
        if self._query(wire.READ_UNIT).payload != b"\0":
            raise DeviceError("E70 physical quantity is not angle", "identity_conflict")
        service = self._query(wire.READ_SERVICE_ID)
        if len(service.payload) != 20:
            raise DeviceError("Invalid E70 service identifier", "parse_error")
        label = service.payload.split(b"\0", 1)[0].decode("ascii", errors="strict").strip()
        # Vendor service ID is useful evidence, but not a proven nameplate serial.
        self.settings = {**config, "stage": stage, "service_identifier": label, "unit": "mrad"}
        self.identity = DeviceIdentity(
            "CoreMorrow",
            MODEL,
            serial="",
            firmware=config["firmware"],
            confidence="model",
            raw=f"model_code=26; service_id={label}",
        )
        self.verified = True
        self.refresh_capabilities()
        return self.identity

    def _channel(self, channel):
        if type(channel) is not int or channel not in (1, 2, 3):
            raise ValidationError("E70 channel must be 1, 2 or 3")

    def _flags(self, channel):
        previous = self.modes.get(channel)
        try:
            mode = wire.read_flag(self._query(wire.READ_MODE, channel), channel, wire.MODE_FLAGS)
            source = wire.read_flag(self._query(wire.READ_INPUT, channel), channel, wire.INPUT_FLAGS)
        except Exception:
            self.modes.pop(channel, None)
            self.inputs.pop(channel, None)
            raise
        if previous is not None and mode != previous:
            self.last_targets = {k: v for k, v in self.last_targets.items() if k[0] != channel}
        self.modes[channel], self.inputs[channel] = mode, source

    def refresh_capabilities(self):
        if not self.verified:
            return
        try:
            if self._query(wire.READ_UNIT).payload != b"\0":
                raise DeviceError("E70 unit changed", "configuration_changed")
            ranges = {}
            for ch in (1, 2, 3):
                ranges[ch] = {
                    name: wire.read_number(self._query(cmd, ch), ch)
                    for name, cmd in wire.RANGE_COMMANDS.items()
                }
                a, b = ranges[ch]["angle_min"], ranges[ch]["angle_max"]
                v, w = ranges[ch]["voltage_min"], ranges[ch]["voltage_max"]
                if not (0 <= a <= b <= 255.9999 and 0 <= v <= w <= 255.9999):
                    raise DeviceError("Invalid E70 range response", "parse_error")
                if ch < 3 and (a == b or v == w):
                    raise DeviceError("E70 axis has no usable range", "parse_error")
                self._flags(ch)
            if (
                ranges[3]["voltage_min"] != ranges[3]["voltage_max"]
                or ranges[3]["angle_min"] != ranges[3]["angle_max"]
            ):
                raise DeviceError("CH3 is no longer constant voltage", "identity_conflict")
            self.ranges = ranges
            self.capability_error = ""
        except Exception as e:
            self.capability_error = str(e)
            self.ranges.clear()
            raise
        self._details()

    def _details(self):
        self.capability_details["device_config"] = {**self.settings, "ranges": self.ranges}
        self.capability_details["mode_control"] = {
            "channels": {
                str(ch): {
                    "role": "axis" if ch < 3 else "constant_voltage",
                    "loop_mode": self.modes.get(ch),
                    "input_source": self.inputs.get(ch),
                    "ranges": self.ranges.get(ch, {}),
                    "setpoint_source": "session_command_only",
                }
                for ch in (1, 2, 3)
            }
        }

    def capabilities(self):
        self._details()
        return capability_schema(self.config)

    def capabilities_for_channel(self, channel):
        self._channel(channel)
        result = []
        ranges = self.ranges.get(channel, {})
        valid = self.verified and bool(ranges) and not self.capability_error and not self.uncertain
        mode = self.modes.get(channel)
        source = self.inputs.get(channel)
        for cap in capability_schema(self.config).operations:
            op = cap.name
            writable = cap.writable and valid and source == "DIGITAL" and channel != 3
            if op == "angle":
                writable = writable and mode == "CLOSED"
            elif op == "voltage":
                writable = writable and mode == "OPEN"
            parameters = cap.parameters
            quantity = (
                "angle"
                if op in {"angle", "measured_angle"}
                else "voltage"
                if op in {"voltage", "measured_voltage"}
                else ""
            )
            if quantity and ranges:
                parameters = {
                    "value": replace(
                        cap.parameters["value"],
                        minimum=ranges[quantity + "_min"],
                        maximum=ranges[quantity + "_max"],
                        range_source="instrument",
                    )
                }
            available = op != "measured_angle" or channel != 3
            result.append(
                replace(
                    cap,
                    parameters=parameters,
                    writable=bool(writable),
                    available=available,
                    reason="恒压通道仅允许电压回读"
                    if not available
                    else ("当前模式、输入来源或状态不允许写入" if cap.writable and not writable else ""),
                )
            )
        self._details()
        return CapabilitySet("power_supply", (1, 2, 3), tuple(result))

    def _number(self, operation, channel):
        return wire.read_number(
            self._query(wire.READ_ANGLE if operation == "measured_angle" else wire.READ_VOLTAGE, channel),
            channel,
        )

    def read(self, operation, channel=1):
        return self.read_settings((operation,), channel)[0].value

    def read_settings(self, operations, channel=1):
        self._channel(channel)
        if not self.verified:
            raise DeviceError("Identify E70 before reading", "disconnected")
        self._flags(channel)
        mode = self.modes[channel]
        source = self.inputs[channel]
        readings = []
        value: Any
        for op in operations:
            self.capabilities_for_channel(channel).get(op)
            if op in {"angle", "voltage"}:
                value = self.last_targets.get((channel, op))
                readings.append(
                    ParameterReading(
                        op,
                        channel,
                        value,
                        "session_command" if value is not None else "unavailable",
                        quality=Quality.STALE,
                        error="当前目标无独立仪器查询；实际反馈单独显示",
                    )
                )
                continue
            if op in {"measured_angle", "measured_voltage"}:
                value = self._number(op, channel)
            elif op == "loop_mode":
                value = mode
            elif op == "input_source":
                value = self.inputs[channel]
            elif op == "device_config":
                value = {**self.settings, "ranges": self.ranges}
            else:
                raise Unsupported(op)
            readings.append(
                ParameterReading(op, channel if op != "device_config" else 1, value, "instrument")
            )
        # A panel or another controller may change mode during the reads.
        self._flags(channel)
        if self.modes[channel] != mode or self.inputs[channel] != source:
            raise DeviceError("E70 mode/input source changed during readback", "configuration_changed")
        self._details()
        return tuple(readings)

    def read_status(self):
        self.refresh_capabilities()
        return DeviceStatus(
            {
                "device_config": self.capability_details["device_config"],
                "mode_control": self.capability_details["mode_control"],
            }
        )

    def validate_command(self, command):
        self._channel(command.channel)
        if command.channel == 3:
            raise ValidationError("CH3 is constant voltage and cannot be written")
        cap = self.capabilities_for_channel(command.channel).get(command.operation)
        if not cap.writable:
            raise Unsupported(cap.reason or "Operation is read-only in the current state")
        params = cap.validate(command.parameters)
        if cap.requires_confirmation and not command.confirmed:
            raise DeviceError("Explicit confirmation required", "confirmation_required")
        if command.operation in {"angle", "voltage"}:
            wire.encode_numeric(params["value"])
            limit = self.config.limits.get(command.operation)
            if limit is not None and params["value"] > limit:
                raise ValidationError(f"{command.operation} exceeds configured limit {limit}")
        return self.profile.commands[command.operation], params

    def apply(self, command: DeviceCommand):
        # Reject immutable channels and invalid values before any transport access.
        self.validate_command(command)
        self.refresh_capabilities()
        _, params = self.validate_command(command)
        ch, op, value = command.channel, command.operation, params["value"]
        packet = (
            wire.loop_mode(self.address, ch, value)
            if op == "loop_mode"
            else wire.single_point(self.address, ch, value, angle=op == "angle")
        )
        try:
            self.wire_transport.write_frame(packet)
        except Exception as e:
            self.uncertain = True
            return ApplyResult(
                "uncertain",
                op,
                params,
                error=f"Write outcome unknown; not retried: {e}",
                acknowledged=False,
                user_message="写入结果未知，未自动重发；请检查连接并重新读取状态。",
            )
        self.last_targets = {k: v for k, v in self.last_targets.items() if k[0] != ch}
        try:
            if op == "loop_mode":
                self._flags(ch)
                actual = self.modes[ch]
                settled = actual == value
            else:
                feedback = "measured_angle" if op == "angle" else "measured_voltage"
                tolerance = 0.003 if op == "angle" else 0.02
                deadline = time.monotonic() + self.SETTLE_TIMEOUT
                while True:
                    actual = self.read(feedback, ch)
                    expected_mode = "CLOSED" if op == "angle" else "OPEN"
                    if self.modes.get(ch) != expected_mode or self.inputs.get(ch) != "DIGITAL":
                        raise DeviceError("Mode or input source changed after write", "configuration_changed")
                    settled = math.isclose(actual, value, rel_tol=0, abs_tol=tolerance)
                    if settled or time.monotonic() >= deadline:
                        break
                    time.sleep(self.SETTLE_INTERVAL)
                self.last_targets[(ch, op)] = value
            if not settled:
                self.uncertain = True
                return ApplyResult(
                    "partial",
                    op,
                    params,
                    actual,
                    1,
                    "Readback did not settle; no write retry",
                    acknowledged=False,
                    user_message="已发送，但反馈未在等待时间内稳定；未自动重发。",
                )
            return ApplyResult(
                "success",
                op,
                params,
                actual,
                1,
                acknowledged=False,
                adaptation={"readback_source": "instrument_feedback", "setpoint_readback": False},
                user_message="已发送并核对反馈；目标寄存器无独立回读" if op != "loop_mode" else "模式已回读",
            )
        except Exception as e:
            self.uncertain = True
            return ApplyResult(
                "uncertain",
                op,
                params,
                completed_steps=1,
                error=f"Write sent; readback failed: {e}",
                acknowledged=False,
                user_message="已发送，但回读失败；当前位置未知，请检查连接。",
            )
