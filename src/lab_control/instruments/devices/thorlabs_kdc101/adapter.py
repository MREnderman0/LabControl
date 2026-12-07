"""Single-axis PRM1-Z8 motion, with nonblocking commands and explicit freshness."""

from __future__ import annotations

import ctypes as ct
import re
from dataclasses import asdict, replace
from typing import Any

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import (
    AcquisitionRequest,
    ApplyResult,
    Capability,
    CapabilitySet,
    ControlUpdate,
    DeviceCommand,
    DeviceError,
    DeviceIdentity,
    DeviceStatus,
    Parameter,
    ParameterReading,
    Unsupported,
    ValidationError,
)

from .profile import SOURCE, Stage, path_bounds, read_stage
from .protocol import I32, PTR, U16, U32, HardwareInfo, HomingParameters, Kinesis


class MotionAdapter:
    adapter_id = "thorlabs.kdc101"
    supports_control_updates = True

    def __init__(self, config: ConnectionConfig, library: Any = None, *, stage: Stage | None = None):
        self.config = config
        serial = config.resource.removeprefix("KINESIS::")
        if not re.fullmatch(r"27\d{6}", serial) or (
            config.expected_serial and config.expected_serial != serial
        ):
            raise ValidationError("Expected one explicit KDC101 serial")
        self.serial = serial
        self.stage = stage
        self.stage_error = ""
        if stage is None:
            try:
                self.stage = read_stage(serial)
            except Exception as exc:
                self.stage_error = str(exc)
        self.wire = Kinesis(config, library)
        self.io_trace = self.wire.io_trace
        self.identity: DeviceIdentity | None = None
        self.capability_details: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.target: int | None = None
        self.pending_motion = ""
        self.settings: dict[str, Any] = {}

    def identify(self) -> DeviceIdentity:
        info = HardwareInfo()
        self.wire.call("GetHardwareInfoBlock", [PTR], ct.byref(info))
        model = info.model.decode("ascii").strip()
        if model != "KDC101" or str(info.serial) != self.serial or info.channels != 1:
            raise DeviceError("KDC101 identity/serial/channel conflict", "identity_conflict")
        version = ".".join(str((info.firmware >> shift) & 255) for shift in (24, 16, 8, 0))
        self.identity = DeviceIdentity("Thorlabs", model, self.serial, version)
        return self.identity

    @staticmethod
    def capability_schema(config: ConnectionConfig) -> CapabilitySet:
        return CapabilitySet(
            "motion_controller",
            (1,),
            (
                Capability(
                    "position",
                    {"value": Parameter(unit="deg", required=False)},
                    readable=True,
                    source=SOURCE,
                    section="CC_RequestPosition / CC_GetPositionCounter",
                ),
                Capability("motion_status", readable=True, source=SOURCE, section="CC_RequestStatusBits"),
                Capability(
                    "move_absolute",
                    {"value": Parameter(unit="deg", minimum=0, maximum=360)},
                    writable=True,
                    requires_confirmation=True,
                    source=SOURCE,
                    section="CC_MoveToPosition",
                ),
                Capability(
                    "home", writable=True, requires_confirmation=True, source=SOURCE, section="CC_Home"
                ),
                Capability("stop", writable=True, safe_stop=True, source=SOURCE, section="CC_StopImmediate"),
            ),
        )

    def capabilities(self) -> CapabilitySet:
        reason = self.stage_error or self.settings.get("error", "")
        if not self.settings:
            reason = reason or "Waiting for controller configuration"
        schema = self.capability_schema(self.config)
        operations = []
        for cap in schema.operations:
            if cap.name in {"move_absolute", "home"}:
                blocked = reason
                if not self.state or not self.state.get("fresh"):
                    blocked = blocked or "Position/status is not fresh"
                elif not self.state.get("enabled"):
                    blocked = blocked or "Motor channel is disabled"
                elif self.state.get("moving") or self.pending_motion:
                    blocked = blocked or "Motion in progress or not yet confirmed"
                if cap.name == "move_absolute" and not self.state.get("homed"):
                    blocked = blocked or "Position coordinate not homed"
                cap = replace(cap, available=not bool(blocked), reason=blocked)
                if cap.name == "move_absolute" and self.stage:
                    cap = replace(
                        cap,
                        parameters={
                            "value": Parameter(
                                unit="deg",
                                minimum=self.stage.minimum,
                                maximum=self.stage.maximum,
                                resolution=1 / self.stage.counts_per_degree,
                                range_source="verified_stage_profile",
                            )
                        },
                    )
            operations.append(cap)
        return replace(schema, operations=tuple(operations))

    def capabilities_for_channel(self, channel: int) -> CapabilitySet:
        if channel != 1:
            raise ValidationError("KDC101 has one axis")
        return self.capabilities()

    def _configuration(self) -> dict[str, Any]:
        self.wire.request("RequestHomingParams")
        home = HomingParameters()
        self.wire.call("GetHomingParamsBlock", [PTR], ct.byref(home))
        self.wire.request("RequestVelParams")
        acceleration, velocity = I32(), I32()
        self.wire.call("GetVelParams", [PTR, PTR], ct.byref(acceleration), ct.byref(velocity))
        self.wire.request("RequestBacklash")
        backlash = self.wire.call("GetBacklash", result=I32, check=False)
        self.wire.request("RequestLimitSwitchParams")
        cw, ccw, maximum, minimum, soft = U16(), U16(), U32(), U32(), U16()
        self.wire.call(
            "GetLimitSwitchParams", [PTR] * 5, *(ct.byref(v) for v in (cw, ccw, maximum, minimum, soft))
        )
        result = {
            "home": {
                "direction": home.direction,
                "limit_switch": home.limit_switch,
                "velocity_raw": home.velocity,
                "offset_raw": home.offset,
            },
            "acceleration_raw": acceleration.value,
            "velocity_raw": velocity.value,
            "backlash_raw": backlash,
            "hardware_limits": [cw.value, ccw.value],
            "software_limits_raw": [minimum.value, maximum.value],
            "soft_limit_mode": soft.value,
            "sdk_motor_params": None,
            "conversion_source": "serial-specific installed PRM1-Z8 XML; SDK defaults not loaded",
            "stage": asdict(self.stage) if self.stage else None,
        }
        # Soft mode 1 ignores firmware software limits; enforce the verified stage
        # travel ourselves. Never replace the current firmware limits or backlash.
        if backlash < 0 or velocity.value <= 0 or acceleration.value <= 0 or (cw.value, ccw.value) != (4, 1):
            result["error"] = "Unexpected PRM1-Z8 motion/limit configuration"
        if soft.value != 1:
            result["error"] = "Additional firmware soft-limit policy requires verification"
        if (home.direction, home.limit_switch) != (2, 1) or home.velocity <= 0:
            result["error"] = "Homing direction/limit/speed inconsistent with paired PRM1-Z8"
        return result

    def refresh_capabilities(self) -> None:
        try:
            self.settings = self._configuration()
            self._position_status()
            self.capability_details = {
                "configuration": self.settings,
                "motion": self.state,
                "stage_error": self.stage_error,
            }
        except Exception:
            self.state = {**self.state, "fresh": False}
            raise

    def _position_status(self) -> dict[str, Any]:
        try:
            events = self.wire.events()
            self.wire.request("RequestPosition")
            counts = self.wire.call("GetPositionCounter", result=I32, check=False)
            self.wire.request("RequestStatusBits")
            bits = self.wire.call("GetStatusBits", result=U32, check=False)
            events += self.wire.events()
            moving = bool(bits & 0x2F0)
            homed = bool(bits & 0x400)
            arrived = not moving and self.target is not None and abs(counts - self.target) <= 2
            if (
                (self.pending_motion == "move_absolute" and arrived)
                or (
                    self.pending_motion == "home"
                    and not moving
                    and homed
                    and any(e[:2] == (2, 0) for e in events)
                )
                or (self.pending_motion == "stop" and not moving)
            ):
                self.pending_motion = ""
            self.state = {
                "raw_position": counts,
                "angle": self.stage.decode(counts) if self.stage else None,
                "status_bits": bits,
                "homed": homed,
                "moving": moving,
                "enabled": bool(bits & 0x80000000),
                "hardware_limit_active": bool(bits & 3),
                "fresh": True,
                "coordinate_valid": homed and self.stage is not None,
                "target_counts": self.target,
                "arrived": arrived,
                "pending": self.pending_motion,
                "events": events,
            }
            return dict(self.state)
        except Exception:
            self.state = {**self.state, "fresh": False}
            raise

    def read_status(self) -> DeviceStatus:
        return DeviceStatus(self._position_status())

    def read_settings(self, operations: tuple[str, ...], channel: int = 1) -> tuple[ParameterReading, ...]:
        if channel != 1 or set(operations) - {"position", "motion_status"}:
            raise ValidationError("KDC101 supports one axis: position and motion_status readback")
        status = self._position_status()
        return tuple(
            ParameterReading(
                name, channel, status if name == "motion_status" else status["angle"], "instrument"
            )
            for name in operations
        )

    def apply(self, command: DeviceCommand) -> ApplyResult:
        if command.channel != 1:
            raise ValidationError("KDC101 has one independent axis")
        if command.operation != "stop":
            self.refresh_capabilities()
        cap = self.capabilities().get(command.operation)
        values = cap.validate(command.parameters)
        if not cap.writable:
            raise Unsupported("Read-only motion operation")
        if cap.requires_confirmation and not command.confirmed:
            raise DeviceError("Motion requires explicit output authorization", "confirmation_required")
        target = None
        if command.operation == "move_absolute":
            if self.stage is None:
                raise ValidationError("Stage conversion unavailable")
            target = self.stage.encode(values["value"])
            low, high = path_bounds(self.state["raw_position"], target, self.settings["backlash_raw"])
            if low < self.stage.encode(self.stage.minimum) or high > self.stage.encode(self.stage.maximum):
                raise ValidationError("Backlash compensation path exceeds stage travel")
            if self.state["hardware_limit_active"]:
                raise ValidationError("Hardware limit is active")
        try:
            if command.operation == "move_absolute":
                self.wire.call("MoveToPosition", [I32], target)
                self.target = target
            elif command.operation == "home":
                self.wire.call("Home")
                self.target = None
            else:
                self.wire.call("StopImmediate")
                self.target = None
            self.pending_motion = command.operation
            self.state = {**self.state, "fresh": False, "arrived": False, "pending": command.operation}
            return ApplyResult(
                "success",
                command.operation,
                values,
                completed_steps=1,
                acknowledged=True,
                user_message="命令已受理，等待最新位置与停止状态核对",
                adaptation={"target_counts": target},
                control_update=ControlUpdate(affected=((1, "position"), (1, "motion_status"))),
            )
        except Exception as exc:
            self.state = {**self.state, "fresh": False}
            self.pending_motion = "unknown"
            return ApplyResult("uncertain", command.operation, values, error=str(exc))

    def acquire(self, request: AcquisitionRequest):
        raise Unsupported("KDC101 has no continuous acquisition source")

    def close(self) -> None:
        self.wire.close()
