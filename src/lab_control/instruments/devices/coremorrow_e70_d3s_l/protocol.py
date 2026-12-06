"""E70.D3S-L binary commands verified against the installed vendor SDK.

Read command 78 (not the obsolete 100 header comment) identifies model code
26. Numeric payloads have a sign byte, integer byte and 1e-4 fractional word.
The serial library was exercised offline with CreateFile denied and WriteFile
captured; no vendor DLL is required by the runtime.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal

from lab_control.domain.instruments import DeviceError, ValidationError
from lab_control.instruments.common.coremorrow import XmtFrame, build_frame

MODEL_CODE = 26
READ_MODEL = 78
READ_CONFIG = 80
READ_STAGE = 82
READ_SERVICE_ID = 45
READ_UNIT = 53
READ_MODE = 19
READ_INPUT = 21
SET_MODE = 18
READ_VOLTAGE = 5
READ_ANGLE = 6
SET_VOLTAGE = 0
SET_ANGLE = 1
RANGE_COMMANDS = {"voltage_min": 31, "voltage_max": 33, "angle_min": 35, "angle_max": 27}
MODE_FLAGS = {ord("O"): "OPEN", ord("C"): "CLOSED"}
INPUT_FLAGS = {ord("D"): "DIGITAL", ord("A"): "ANALOG"}


def numeric(data: bytes) -> float:
    if len(data) != 4 or data[0] not in (0, 128):
        raise DeviceError("Invalid E70 numeric payload", "parse_error")
    fraction = int.from_bytes(data[2:], "big")
    if fraction >= 10_000:
        raise DeviceError("Invalid E70 fractional digits", "parse_error")
    return (-1 if data[0] == 128 else 1) * (data[1] + fraction / 10_000)


def encode_numeric(value: float) -> bytes:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValidationError("E70 target must be finite")
    if not 0 <= value <= 255.9999:
        raise ValidationError("E70 target outside supported positive wire range")
    raw = int((Decimal(str(value)) * 10_000).to_integral_value(rounding=ROUND_HALF_UP))
    if abs(raw / 10_000 - value) > 1e-9:
        raise ValidationError("E70 target must be representable in increments of 0.0001")
    integer, fraction = divmod(raw, 10_000)
    return bytes((0, integer)) + fraction.to_bytes(2, "big")


def channel_payload(frame: XmtFrame, channel: int, size: int) -> bytes:
    if len(frame.payload) != size + 1 or frame.payload[0] != channel - 1:
        raise DeviceError("E70 channel echo or payload length mismatch", "parse_error")
    return frame.payload[1:]


def read_number(frame: XmtFrame, channel: int) -> float:
    return numeric(channel_payload(frame, channel, 4))


def read_flag(frame: XmtFrame, channel: int, values: dict[int, str]) -> str:
    flag = channel_payload(frame, channel, 1)[0]
    if flag not in values:
        raise DeviceError(f"Unknown E70 flag 0x{flag:02x}", "parse_error")
    return values[flag]


def single_point(address: int, channel: int, value: float, *, angle: bool) -> bytes:
    if type(channel) is not int or channel not in (1, 2):
        raise ValidationError("Only CH1 and CH2 permit E70 setpoints")
    return build_frame(
        address, SET_ANGLE if angle else SET_VOLTAGE, payload=bytes((channel - 1,)) + encode_numeric(value)
    )


def loop_mode(address: int, channel: int, mode: str) -> bytes:
    if type(channel) is not int or channel not in (1, 2) or mode not in MODE_FLAGS.values():
        raise ValidationError("Invalid E70 loop mode or channel")
    flag = ord("C") if mode == "CLOSED" else ord("O")
    return build_frame(address, SET_MODE, payload=bytes((channel - 1, flag)))


def power_config(frame: XmtFrame) -> dict:
    p = frame.payload
    if len(p) != 55 or p[1] != 3 or p[15] != ord("R"):
        raise DeviceError("E70.D3S-L requires three SGS channels", "identity_conflict")
    return {
        "channels": 3,
        "firmware": ".".join(map(str, p[2:5])),
        "sensor": "SGS",
        "dac_bits": p[17],
        "adc_bits": p[18],
        "amplifier_bandwidth_khz": p[16],
        "raw_payload": p.hex(" "),
    }


def stage_config(frame: XmtFrame) -> dict:
    p = frame.payload
    if len(p) != 9:
        raise DeviceError("Invalid E70 paired-stage payload", "parse_error")
    prefix = p[:2].decode("ascii", errors="strict").strip()
    return {
        "family": prefix + str(p[3] * 100 + p[4]),
        "full_model": "",
        "channels": p[5],
        "motion_type": p[6],
        "constant_voltage": p[7] == 1,
        "sensor_type": p[8],
    }
