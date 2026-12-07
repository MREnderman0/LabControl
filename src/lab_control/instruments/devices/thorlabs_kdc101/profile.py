"""Read the installed, serial-specific stage pairing without loading defaults."""

import math
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from lab_control.domain.instruments import ValidationError

SOURCE = "https://github.com/Thorlabs/Motion_Control_Examples/blob/main/C%2B%2B/Kinesis/KCube/KDC101/Thorlabs.MotionControl.KCube.DCServo.h"


@dataclass(frozen=True)
class Stage:
    name: str
    counts_per_degree: float
    minimum: float
    maximum: float
    source: str = "installed_serial_profile"

    def encode(self, angle: float) -> int:
        if not math.isfinite(angle) or not self.minimum <= angle <= self.maximum:
            raise ValidationError("Angle outside verified stage travel")
        raw = round(angle * self.counts_per_degree)
        if not -(2**31) <= raw < 2**31:
            raise ValidationError("Position exceeds SDK integer range")
        return raw

    def decode(self, counts: int) -> float:
        return counts / self.counts_per_degree


def read_stage(serial: str, root: Path | None = None) -> Stage:
    root = root or Path(os.environ.get("ProgramData", "C:/ProgramData")) / "Thorlabs/MotionControl"
    devices = ET.parse(root / "ThorlabsDeviceConfiguration.xml").getroot()
    matches = [d for d in devices.iter("Device") if d.get("Name") == serial]
    if (
        len(matches) != 1
        or matches[0].findtext("SettingsName") != "PRM1-Z8"
        or matches[0].findtext("DeviceTypeID") != "27"
    ):
        raise ValidationError("Serial-specific PRM1-Z8 pairing is not verified")
    settings = ET.parse(root / "ThorlabsDefaultSettings.xml").getroot()
    profiles = [d for d in settings.iter("DeviceSettingsDefinition") if d.get("Name") == "PRM1-Z8"]
    if len(profiles) != 1:
        raise ValidationError("PRM1-Z8 conversion profile unavailable")
    physical = profiles[0].find("Physical")
    if physical is None or physical.findtext("Units") != "2":
        raise ValidationError("Expected rotational stage units")
    values = {
        k: float(physical.findtext(k, "nan"))
        for k in ("StepsPerRev", "GearboxRatio", "Pitch", "MinPos", "MaxPos")
    }
    expected = {"StepsPerRev": 512, "GearboxRatio": 67, "Pitch": 17.87, "MinPos": 0, "MaxPos": 360}
    if any(not math.isclose(values[k], v, abs_tol=1e-9) for k, v in expected.items()):
        raise ValidationError("Installed PRM1-Z8 conversion differs from verified profile")
    return Stage("PRM1-Z8", values["StepsPerRev"] * values["GearboxRatio"] / values["Pitch"], 0, 360)


def path_bounds(start: int, target: int, backlash: int) -> tuple[int, int]:
    """Positive backlash overshoots reverse moves and approaches in positive direction."""
    if backlash < 0:
        raise ValidationError("Negative backlash path has not been verified")
    return min(start, target - backlash if target < start else target), max(start, target)
