"""PM100D2 CW power, using the installed TLPMX header ABI (channel 1)."""

from __future__ import annotations

import ctypes as ct
import math
from collections import deque
from dataclasses import replace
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
    Measurement,
    MeasurementBatch,
    Parameter,
    ParameterReading,
    Unsupported,
    ValidationError,
    utc_now,
)
from lab_control.transport.sdk import VendorLibrary

SOURCE = "https://media.thorlabscms.cn/globalassets/items/p/pm/pm1/pm100d2/doc-102793.pdf"
U32, I16, U16, F64, PTR = ct.c_uint32, ct.c_int16, ct.c_uint16, ct.c_double, ct.c_void_p


class PowerMeterAdapter:
    adapter_id = "thorlabs.pm100d2"
    supports_control_updates = True

    def __init__(self, config: ConnectionConfig, library: Any = None) -> None:
        self.config = config
        self.sdk = VendorLibrary(config.sdk_path, library)
        self.handle = U32()
        self.opened = False
        self.identity: DeviceIdentity | None = None
        self.sensor_identity: tuple[str, str] | None = None
        self.wavelength_range: Parameter | None = None
        self.capability_error = "Sensor range has not been read"
        self.capability_details: dict[str, Any] = {}
        self.io_trace: deque[dict[str, Any]] = deque(maxlen=4096)
        self.sequence = 0
        try:
            self.call(
                "init",
                [ct.c_char_p, U16, U16, PTR],
                config.resource.encode("ascii"),
                1,
                0,
                ct.byref(self.handle),
                session=False,
            )
            self.opened = True
        except Exception:
            self.sdk.close()
            raise

    def call(
        self, name: str, types: list[Any], *args: Any, session: bool = True, channel: bool = False
    ) -> None:
        if session:
            types, args = [U32, *types], (self.handle, *args)
        if channel:
            types, args = [*types, U16], (*args, 1)
        record: dict[str, Any] = {"time": utc_now(), "call": "TLPMX_" + name}
        record["sequence"] = self.sequence
        self.sequence += 1
        try:
            result = self.sdk.function("TLPMX_" + name, types)(*args)
            record["status"] = result
            record["values"] = [self._trace_value(arg) for arg in args]
            if result < 0:
                raise DeviceError(f"TLPMX_{name} returned {result:#x}", "sdk_error")
        except Exception as exc:
            record["error"] = str(exc)
            raise
        finally:
            self.io_trace.append(record)

    @staticmethod
    def _trace_value(arg: Any) -> Any:
        value = getattr(getattr(arg, "_obj", arg), "value", arg)
        return value.decode("ascii", errors="replace") if isinstance(value, bytes) else value

    def identify(self) -> DeviceIdentity:
        buffers = [ct.create_string_buffer(256) for _ in range(4)]
        self.call("identificationQuery", [PTR] * 4, *buffers)
        identity = DeviceIdentity(*(b.value.decode("ascii").strip() for b in buffers))
        if identity.model.upper() != "PM100D2" or identity.manufacturer.upper() != "THORLABS":
            raise DeviceError("Expected Thorlabs PM100D2", "identity_conflict")
        if not identity.serial or (
            self.config.expected_serial and identity.serial != self.config.expected_serial
        ):
            raise DeviceError("PM100D2 serial mismatch or missing", "identity_conflict")
        self.identity = identity
        return identity

    def sensor(self) -> dict[str, Any]:
        buffers = [ct.create_string_buffer(256) for _ in range(3)]
        flags = [I16() for _ in range(3)]
        self.call("getSensorInfo", [PTR] * 6, *buffers, *(ct.byref(f) for f in flags), channel=True)
        name, serial, message = (b.value.decode("ascii", errors="replace").strip() for b in buffers)
        if not name or name.upper() in {"NONE", "NO SENSOR"}:
            raise DeviceError("Power sensor absent", "sensor_missing")
        key = name, serial
        if self.sensor_identity is not None and key != self.sensor_identity:
            raise DeviceError("Sensor changed; reconnect to verify the new probe", "sensor_changed")
        self.sensor_identity = key
        return {
            "model": name,
            "serial": serial,
            "message": message,
            "type": flags[0].value,
            "subtype": flags[1].value,
            "flags": flags[2].value,
        }

    def _double(self, name: str, attribute: int | None = None) -> float:
        value = F64()
        self.call(
            name,
            [PTR] if attribute is None else [I16, PTR],
            *((ct.byref(value),) if attribute is None else (attribute, ct.byref(value))),
            channel=True,
        )
        if not math.isfinite(value.value):
            raise DeviceError("Non-finite instrument response", "parse_error")
        return value.value

    def unit(self) -> str:
        value = I16()
        self.call("getPowerUnit", [PTR], ct.byref(value), channel=True)
        if value.value not in {0, 1}:
            raise DeviceError("Unknown device power unit", "parse_error")
        return "W" if value.value == 0 else "DBM"

    @staticmethod
    def capability_schema(config: ConnectionConfig) -> CapabilitySet:
        return CapabilitySet(
            "optical_power_meter",
            (1,),
            (
                Capability(
                    "wavelength",
                    {"value": Parameter(unit="nm", minimum=0)},
                    readable=True,
                    writable=True,
                    channel_scoped=True,
                    source=SOURCE,
                    section="Wavelength; TLPMX_get/setWavelength",
                ),
                Capability(
                    "unit",
                    {"value": Parameter("enum", choices=("W", "DBM"))},
                    readable=True,
                    writable=True,
                    channel_scoped=True,
                    source=SOURCE,
                    section="Power units; TLPMX_get/setPowerUnit",
                ),
                Capability(
                    "power",
                    {"value": Parameter(unit="W", required=False)},
                    readable=True,
                    channel_scoped=True,
                    source=SOURCE,
                    section="Power measurement",
                ),
            ),
        )

    def capabilities(self) -> CapabilitySet:
        schema = self.capability_schema(self.config)
        return replace(
            schema,
            operations=tuple(
                replace(
                    cap,
                    available=not bool(self.capability_error),
                    reason=self.capability_error,
                    parameters={"value": self.wavelength_range or cap.parameters["value"]}
                    if cap.name == "wavelength"
                    else cap.parameters,
                )
                if cap.writable
                else cap
                for cap in schema.operations
            ),
        )

    def refresh_capabilities(self) -> None:
        try:
            sensor = self.sensor()
            low, high = self._double("getWavelength", 1), self._double("getWavelength", 2)
            if low <= 0 or low > high:
                raise ValidationError("Invalid probe wavelength range")
            self.wavelength_range = Parameter(unit="nm", minimum=low, maximum=high, range_source="instrument")
            self.capability_details = {"sensor": sensor}
            self.capability_error = ""
        except Exception as exc:
            self.capability_error = str(exc)
            raise

    def read_status(self) -> DeviceStatus:
        return DeviceStatus(
            {"sensor": self.sensor(), "wavelength_nm": self._double("getWavelength", 0), "unit": self.unit()}
        )

    def read_settings(self, operations: tuple[str, ...], channel: int = 1) -> tuple[ParameterReading, ...]:
        if channel != 1:
            raise ValidationError("PM100D2 has one sensor input")
        self.sensor()
        result = []
        for name in operations:
            self.capabilities().get(name)
            value = (
                self._double("getWavelength", 0)
                if name == "wavelength"
                else self.unit()
                if name == "unit"
                else self.acquire(AcquisitionRequest()).measurements[0].values[0]
            )
            result.append(ParameterReading(name, channel, value, "instrument"))
        return tuple(result)

    def apply(self, command: DeviceCommand) -> ApplyResult:
        if command.channel != 1:
            raise ValidationError("PM100D2 has one sensor input")
        self.refresh_capabilities()
        cap = self.capabilities().get(command.operation)
        if not cap.writable:
            raise Unsupported("Read-only capability")
        values = cap.validate(command.parameters)
        try:
            if command.operation == "wavelength":
                self.call("setWavelength", [F64], values["value"], channel=True)
            else:
                self.call("setPowerUnit", [I16], 0 if values["value"] == "W" else 1, channel=True)
            readings = self.read_settings((command.operation,))
            actual = readings[0].value
            matched = (
                math.isclose(actual, values["value"], rel_tol=0, abs_tol=1e-6)
                if command.operation == "wavelength"
                else actual == values["value"]
            )
            if not matched:
                return ApplyResult(
                    "partial",
                    command.operation,
                    values,
                    actual,
                    1,
                    "Instrument readback differs from request",
                    control_update=ControlUpdate(readings),
                )
            return ApplyResult(
                "success",
                command.operation,
                values,
                actual,
                1,
                control_update=ControlUpdate(readings),
                acknowledged=True,
            )
        except Exception as exc:
            return ApplyResult("uncertain", command.operation, values, error=str(exc))

    def acquire(self, request: AcquisitionRequest) -> MeasurementBatch:
        request.validate()
        if request.kind != "scalar" or request.channels != (1,):
            raise Unsupported("PM100D2 supports one scalar power input")
        if self.identity is None:
            raise DeviceError("Identify device first", "identity_required")
        sensor = self.sensor()
        wavelength, unit = self._double("getWavelength", 0), self.unit()
        raw = self._double("measPower")
        if abs(raw) >= 1e37:
            raise DeviceError("Power sensor overrange", "overload")
        if self.unit() != unit or self._double("getWavelength", 0) != wavelength:
            raise DeviceError("Power configuration changed during measurement", "configuration_changed")
        self.sensor()
        try:
            watts = raw if unit == "W" else 1e-3 * 10 ** (raw / 10)
        except OverflowError as exc:
            raise DeviceError("Power conversion overflow", "overload") from exc
        if not math.isfinite(watts):
            raise DeviceError("Invalid power measurement", "overload")
        metadata = {"raw_value": raw, "raw_unit": unit, "wavelength_nm": wavelength, "sensor": sensor}
        return MeasurementBatch(
            self.identity,
            (Measurement("power", "W", [watts], metadata=metadata),),
            {"wavelength": wavelength, "unit": unit, "sensor": sensor},
        )

    def acquisition_readings(self, batch: MeasurementBatch) -> tuple[ParameterReading, ...]:
        return tuple(
            ParameterReading(name, 1, batch.configuration[name], "instrument", batch.timestamp)
            for name in ("wavelength", "unit")
        )

    def close(self) -> None:
        try:
            if self.opened:
                self.call("close", [])
                self.opened = False
        finally:
            self.sdk.close()
