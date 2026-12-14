"""Independent Joinwit JW8105 protocol package."""

from pathlib import Path

from lab_control.domain.optical_power_metrics import (
    OPTICAL_POWER_FLUCTUATION_PROFILE,
    OPTICAL_POWER_REFERENCE_DEVIATION_PROFILE,
)
from lab_control.domain.processing import ProcessingProfile
from lab_control.instruments.devices.definition import DeviceDefinition, DeviceDocumentation

from .adapter import Jw8105Adapter
from .profile import capability_schema, configured_channels, profile
from .transport import create_transport


def _power_plan(runtime, device_id, session, caps, policy):
    from lab_control.domain.instruments import AcquisitionRequest, DeviceError

    if (
        policy.get("plan") != "bound-power-v1"
        or caps.identity.model.upper() != "JW8105"
        or not policy.get("usb_instance_id")
        or session.config.usb_instance_id.upper() != policy["usb_instance_id"].upper()
    ):
        raise DeviceError("请核对功率计型号和已绑定的 USB 串口", "identity_conflict")
    with runtime.inventory.lock:
        slot = runtime.inventory.records[device_id].get("slots", {}).get("general")
    key = f"slot:general:{slot}" if slot else f"device:{device_id}"
    prefs = runtime.repository.load_workspace("monitoring_channels/optical_power_meter", {})
    selected = prefs.get(key, caps.channels)
    channels = tuple(ch for ch in caps.channels if ch in selected)
    if not channels:
        raise DeviceError("没有选中的光功率通道", "acquisition_unavailable")
    return AcquisitionRequest(
        "scalar", channels=channels, points=1, quantity="power", confirmed=True, allow_setup=False
    )


DEFINITION = DeviceDefinition(
    profile(),
    Jw8105Adapter,
    DeviceDocumentation(
        "Joinwit JW8105",
        "measurement-analyzers/joinwit-jw8105",
        "RS232；RJ45 选件待核对",
        "V23.02.02 二进制协议",
    ),
    Path(__file__).parent,
    deployment_components=("serial-interface",),
    transport_factory=create_transport,
    auto_record_plan=_power_plan,
    capability_schema=capability_schema,
    identity_requires_adapter=True,
    nameable_channels=configured_channels,
    offline_processing=ProcessingProfile("scalar", power_units=True),
    multi_channel_sources=("reading",),
    metric_profiles=(OPTICAL_POWER_FLUCTUATION_PROFILE, OPTICAL_POWER_REFERENCE_DEVIATION_PROFILE),
)

__all__ = ["DEFINITION", "Jw8105Adapter"]
