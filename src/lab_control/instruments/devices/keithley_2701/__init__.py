"""Keithley Integra 2701 with 7708 multiplexer cards."""

from pathlib import Path

from lab_control.domain.processing import ProcessingProfile
from lab_control.instruments.devices.definition import DeviceDefinition, DeviceDocumentation

from .adapter import Keithley2701Adapter, profile


def _verify(*args, **kwargs):
    from .hardware.readonly import verify

    return verify(*args, **kwargs)


def _pt100_plan(runtime, device_id, session, caps, policy):
    from lab_control.domain.instruments import AcquisitionRequest, DeviceError

    # Dedicated Pt100 opt-in. Only the acquisition path may prepare and restore
    # routing. The adapter still refuses a busy 7708 in its normal preflight.
    channels = tuple(caps.details.get("acquisition_channels", ()))
    if (
        policy != {"plan": "pt100-routing-v1"}
        or caps.details.get("reading_quantity") != "temperature"
        or caps.details.get("reading_unit") != "°C"
        or not channels
    ):
        raise DeviceError("自动测温需要已核验的 Pt100 通道及线路准备授权", "acquisition_unavailable")
    return AcquisitionRequest(channels=channels, confirmed=True, allow_setup=True, prepare_session=True)


DEFINITION = DeviceDefinition(
    profile(),
    Keithley2701Adapter,
    DeviceDocumentation(
        "Keithley 2701",
        "measurement-analyzers/keithley-2701",
        "以太网 / VISA SOCKET 1394",
        "64 位 VISA Runtime",
    ),
    Path(__file__).parent,
    socket_port=1394,
    auto_record_plan=_pt100_plan,
    deployment_components=("rs-visa",),
    monitoring_only=True,
    # Actual inputs are discovered from the installed cards and scan list on connection.
    nameable_channels=lambda config: (),
    multi_channel_sources=("reading",),
    acquisition_requires_confirmation=True,
    acquisition_initiate_editable=False,
    offline_processing=ProcessingProfile("scalar"),
    readonly_check=_verify,
)
