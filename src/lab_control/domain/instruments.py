"""Qt-independent contracts used by hardware, simulation, CLI and the desktop."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

import numpy as np


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class DeviceError(Exception):
    def __init__(self, message: str, code: str = "device_error") -> None:
        super().__init__(message)
        self.code = code


class ValidationError(DeviceError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "invalid_parameter")


class ResourceCleanupError(DeviceError):
    """A failed factory/probe must hand its uncertain handle back to its owner."""

    def __init__(self, resource: Any, cleanup: Exception, primary: Exception | None = None):
        super().__init__(f"Resource release unconfirmed: {cleanup}", "cleanup_failed")
        self.resource = resource
        self.primary = primary
        if primary is not None:
            self.add_note(f"Original operation failure: {primary}")


class Unsupported(DeviceError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "unsupported")


class Quality(StrEnum):
    GOOD = "good"
    SIMULATED = "simulated"
    TIMEOUT = "timeout"
    DISCONNECTED = "disconnected"
    PARSE_ERROR = "parse_error"
    OVERLOAD = "overload"
    SENSOR_MISSING = "sensor_missing"
    STALE = "stale"


def readable_serial(value: str) -> str:
    serial = value.strip()
    return "" if serial.upper() in {"0", "N/A", "UNKNOWN"} else serial


@dataclass(frozen=True)
class DeviceIdentity:
    manufacturer: str
    model: str
    serial: str = ""
    firmware: str = ""
    confidence: str = "exact"
    raw: str = ""
    last_known_firmware: str = ""

    @property
    def firmware_reference(self) -> str:
        """Last observed hardware version even when the current readback is unavailable."""
        return self.firmware or self.last_known_firmware

    def with_firmware_history(self, previous: DeviceIdentity) -> DeviceIdentity:
        """Carry forward a reference only when a trustworthy readback identifies the same physical unit."""
        if (
            not self.firmware
            and self.confidence in {"exact", "usb_descriptor"}
            and self.manufacturer.strip()
            and self.model.strip()
            and self.key
            and self.key == previous.key
            and previous.firmware_reference
        ):
            return replace(self, last_known_firmware=previous.firmware_reference)
        return self

    @property
    def key(self) -> str | None:
        if not readable_serial(self.serial):
            return None
        return "|".join((self.manufacturer.upper().strip(), self.model.upper().strip(), self.serial.strip()))


@dataclass(frozen=True)
class Parameter:
    kind: str = "number"
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    required: bool = True
    range_source: str = "model"
    resolution: float | None = None

    def validate(self, name: str, value: Any) -> Any:
        if self.kind in {"number", "integer"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValidationError(f"{name}: expected finite {self.kind} ({self.unit})")
            if self.kind == "integer" and int(value) != value:
                raise ValidationError(f"{name}: expected integer")
            if self.minimum is not None and value < self.minimum:
                raise ValidationError(f"{name}: below {self.minimum} {self.unit}")
            if self.maximum is not None and value > self.maximum:
                raise ValidationError(f"{name}: above {self.maximum} {self.unit}")
            if self.choices and value not in tuple(float(v) for v in self.choices):
                raise ValidationError(f"{name}: expected a supported discrete setting")
            return int(value) if self.kind == "integer" else float(value)
        if self.kind == "boolean":
            if type(value) is not bool:
                raise ValidationError(f"{name}: expected true or false")
            return value
        if self.kind == "enum":
            if not isinstance(value, str) or value.upper() not in self.choices:
                raise ValidationError(f"{name}: expected one of {self.choices}")
            return value.upper()
        if self.kind == "array":
            try:
                arr = np.asarray(value, dtype=float)
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"{name}: expected numeric array") from exc
            if arr.ndim != 1 or not arr.size or arr.size > 4_000_000 or not np.isfinite(arr).all():
                raise ValidationError(f"{name}: invalid or excessive array")
            if self.minimum is not None and np.any(arr < self.minimum):
                raise ValidationError(f"{name}: below {self.minimum}")
            if self.maximum is not None and np.any(arr > self.maximum):
                raise ValidationError(f"{name}: above {self.maximum}")
            return arr.tolist()
        if not isinstance(value, str) or not value or any(c in value for c in '\r\n;"'):
            raise ValidationError(f"{name}: invalid text")
        return value


@dataclass(frozen=True)
class Capability:
    name: str
    parameters: dict[str, Parameter] = field(default_factory=dict)
    readable: bool = False
    writable: bool = False
    requires_confirmation: bool = False
    channel_scoped: bool = False
    source: str = ""
    section: str = ""
    verification: str = "documented_pending_hardware"
    option: str = ""
    available: bool = True
    reason: str = ""
    partial_update: str = "none"
    safe_stop: bool = False

    def __post_init__(self) -> None:
        if self.safe_stop and (not self.writable or self.parameters or self.requires_confirmation):
            raise ValueError("Safe stop must be a parameterless write without output authorization")
        if self.partial_update not in {"none", "native", "read_merge"}:
            raise ValueError("Invalid partial update mode")
        if self.partial_update == "read_merge" and not (self.readable and self.writable):
            raise ValueError("Read-merge operations require readback and write support")

    def merge_update(self, baseline: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
        return self.validate({**baseline, **changes})

    def validate(self, parameters: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(parameters, dict):
            raise ValidationError("Parameters must be a JSON object/mapping")
        extra = parameters.keys() - self.parameters.keys()
        if extra:
            raise ValidationError(f"{self.name}: unexpected parameters {sorted(extra)}")
        result = {}
        for name, spec in self.parameters.items():
            if name not in parameters:
                if spec.required and self.partial_update != "native":
                    raise ValidationError(f"{self.name}: missing {name}")
            else:
                result[name] = spec.validate(name, parameters[name])
        return result


@dataclass(frozen=True)
class CapabilitySet:
    category: str
    channels: tuple[int, ...]
    operations: tuple[Capability, ...]

    def get(self, name: str) -> Capability:
        for item in self.operations:
            if item.name == name:
                if not item.available:
                    raise Unsupported(f"{name}: {item.reason or 'option not available'}")
                return item
        raise Unsupported(f"{self.category}: {name} is not implemented for this model")


@dataclass(frozen=True)
class CapabilitySnapshot:
    identity: DeviceIdentity
    channels: dict[int, CapabilitySet]
    options: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=utc_now)
    version: int = 1
    stale: bool = False
    error: str = ""


@dataclass(frozen=True)
class DeviceCommand:
    operation: str
    parameters: dict[str, Any] = field(default_factory=dict)
    channel: int = 1
    confirmed: bool = False


@dataclass(frozen=True)
class ControlUpdate:
    """Model-verified overlay; retained readings keep their original timestamp."""

    readings: tuple[ParameterReading, ...] = ()
    affected: tuple[tuple[int, str], ...] = ()
    complete: bool = False


@dataclass(frozen=True)
class ApplyResult:
    outcome: str
    operation: str
    requested: dict[str, Any]
    readback: Any = None
    completed_steps: int = 0
    error: str = ""
    timestamp: str = field(default_factory=utc_now)
    adaptation: dict[str, Any] = field(default_factory=dict)
    control_update: ControlUpdate | None = None
    acknowledged: bool | None = None
    user_message: str = ""


@dataclass(frozen=True)
class DeviceStatus:
    values: dict[str, Any]
    timestamp: str = field(default_factory=utc_now)
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParameterReading:
    operation: str
    channel: int
    value: Any = None
    source: str = "unavailable"
    timestamp: str = field(default_factory=utc_now)
    quality: Quality = Quality.GOOD
    error: str = ""


@dataclass(frozen=True)
class AcquisitionRequest:
    kind: str = "scalar"
    channels: tuple[int, ...] = (1,)
    points: int = 1000
    quantity: str = ""
    initiate: bool = False
    confirmed: bool = False
    consistency: str = "full"
    context_id: str = ""
    waveform_extent: str = "default"
    duration: float | None = None
    sample_rate: float | None = None
    # Internal policy: a passive request must not promote a setup-required read
    # into format-changing initialization. Existing local callers retain behavior.
    allow_setup: bool = True
    # Operator verified the analyzer is in linear sweep for this monitoring run.
    panel_linear_sweep: bool = False
    spectrum_display: bool = False
    # Session preparation can be authorized independently of per-frame setup.
    prepare_session: bool | None = None

    def validate(self) -> None:
        if not isinstance(self.spectrum_display, bool) or (self.spectrum_display and self.kind != "spectrum"):
            raise ValidationError("Spectrum panel scale requires a spectrum request")
        if not isinstance(self.panel_linear_sweep, bool) or (
            self.panel_linear_sweep and self.kind != "spectrum"
        ):
            raise ValidationError("Panel sweep confirmation requires a spectrum request")
        for name in ("duration", "sample_rate"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValidationError(f"{name} must be finite and positive")
        if self.waveform_extent not in {"default", "screen", "memory"}:
            raise ValidationError("waveform_extent must be default, screen or memory")
        if self.waveform_extent != "default" and self.kind != "waveform":
            raise ValidationError("Waveform extent is only valid for waveform requests")
        if self.waveform_extent == "memory" and (self.consistency != "full" or not self.confirmed):
            raise ValidationError("Memory reads require an explicit confirmed full request")
        if self.consistency not in {"full", "live", "stream"}:
            raise ValidationError("consistency must be full, live or stream")
        if self.consistency == "stream" and (not self.context_id or self.initiate):
            raise ValidationError("Stream reads require a run context and passive acquisition")
        if not self.channels or any(type(c) is not int or c < 1 for c in self.channels):
            raise ValidationError("channels must be positive integers")
        if len(set(self.channels)) != len(self.channels):
            raise ValidationError("Repeated acquisition channels are not allowed")
        if type(self.points) is not int or not 1 <= self.points <= 4_000_000:
            raise ValidationError("points must be in [1, 4000000]")
        if self.initiate and not self.confirmed:
            raise DeviceError("Starting acquisition requires explicit confirmation", "confirmation_required")


@dataclass(frozen=True)
class Measurement:
    quantity: str
    unit: str
    values: Any
    channel: int = 1
    axis: Any = None
    axis_unit: str = ""
    quality: Quality = Quality.GOOD
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def channel_overload(self) -> bool:
        return is_channel_overload(self.quality, self.values, self.axis, self.metadata)


def is_channel_overload(quality, values, axis, metadata) -> bool:
    """An identified scalar channel supplied a status in place of its numeric reading."""
    return (
        quality == Quality.OVERLOAD
        and axis is None
        and "display_value" in metadata
        and np.shape(values) == (0,)
    )


@dataclass(frozen=True)
class MeasurementBatch:
    identity: DeviceIdentity
    measurements: tuple[Measurement, ...]
    configuration: dict[str, Any]
    timestamp: str = field(default_factory=utc_now)
    time_basis: str = "host_utc_at_read; waveform axes from instrument"
    adapter_version: str = "0.2.0"
    validation: str = "legacy"
    settings_timestamps: dict[str, str] = field(default_factory=dict)
    performance: dict[str, Any] = field(default_factory=dict)
    timing: dict[str, Any] = field(default_factory=dict)


class InstrumentAdapter(Protocol):
    adapter_id: str

    def identify(self) -> DeviceIdentity: ...
    def capabilities(self) -> CapabilitySet: ...
    def read_status(self) -> DeviceStatus: ...
    def read_settings(
        self, operations: tuple[str, ...], channel: int = 1
    ) -> tuple[ParameterReading, ...]: ...
    def apply(self, command: DeviceCommand) -> ApplyResult: ...
    def acquire(self, request: AcquisitionRequest) -> MeasurementBatch: ...
    def close(self) -> None: ...


def jsonable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    if isinstance(value, np.ndarray):
        return jsonable(value.tolist())
    if isinstance(value, np.generic):
        return jsonable(value.item())
    if isinstance(value, complex):
        return {"real": value.real, "imag": value.imag}
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
