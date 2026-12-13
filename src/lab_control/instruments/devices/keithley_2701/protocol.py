"""Channel lists and channel-tagged ASCII readings from the 2701."""

import math
import re

from lab_control.domain.instruments import DeviceError, Measurement, Quality, utc_now

# Unit tags are part of the reading itself (2701 User's Manual, Fig. 14-1).
UNITS = {
    "VDC": ("voltage", "V", "VOLT:DC"),
    "VAC": ("voltage", "V", "VOLT:AC"),
    "OHM": ("resistance", "ohm", "RES"),
    "OHM4W": ("resistance", "ohm", "FRES"),
    "C": ("temperature", "°C", "TEMP"),
    "F": ("temperature", "°F", "TEMP"),
    "K": ("temperature", "K", "TEMP"),
    "HZ": ("frequency", "Hz", "FREQ"),
    "SECS": ("period", "s", "PER"),
}


def channel_list(text: str) -> tuple[int, ...]:
    match = re.fullmatch(r"\(@([0-9:, ]*)\)", text.strip())
    if not match:
        raise DeviceError(f"Invalid 2701 channel list: {text!r}", "parse_error")
    channels: list[int] = []
    if not match[1].strip():
        return ()
    for item in match[1].strip().split(","):
        limits = item.strip().split(":")
        if len(limits) > 2 or not all(value.isdecimal() for value in limits):
            raise DeviceError(f"Invalid channel range: {item!r}", "parse_error")
        first, last = int(limits[0]), int(limits[-1])
        if not 100 <= first <= last < 300 or first // 100 != last // 100:
            raise DeviceError(f"Invalid slot or channel range: {item!r}", "parse_error")
        channels.extend(range(first, last + 1))
    if len(set(channels)) != len(channels):
        raise DeviceError("Duplicate channels in 2701 scan list", "parse_error")
    return tuple(channels)


def tagged_reading(
    raw: str, channel: int, function: str, *, temperature_unit: str | None = None
) -> Measurement:
    match = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:E[+-]?\d+)?)[ \t]*([A-Z][A-Z0-9]*)?,\s*\+?(\d{3})(?:INTCHAN|CHAN)?",
        raw.strip().upper(),
    )
    if not match or int(match[3]) != channel:
        raise DeviceError(f"Invalid or misrouted reading for {channel}: {raw!r}", "readback_mismatch")
    value = float(match[1])
    if not math.isfinite(value):
        raise DeviceError(f"Invalid numeric reading for {channel}: {raw!r}", "parse_error")
    overload = abs(value) >= 9e36
    tag = match[2]
    if overload and tag is None:
        # The overflow sentinel can omit UNIT. Use the configured function and temperature unit.
        tag = (
            temperature_unit
            if function == "TEMP"
            else next((name for name, spec in UNITS.items() if spec[2] == function), None)
        )
    spec = UNITS.get(tag)
    if not spec or function != spec[2]:
        raise DeviceError(f"Channel {channel}: {match[2]} does not match {function}", "readback_mismatch")
    return Measurement(
        spec[0],
        spec[1],
        () if overload else (value,),
        channel,
        quality=Quality.OVERLOAD if overload else Quality.GOOD,
        metadata={
            "function": function,
            "instrument_unit": tag,
            "received_at": utc_now(),
            **({"display_value": ""} if overload else {}),
        },
    )
