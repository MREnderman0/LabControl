"""Independent Microchip 53100A module; import is hardware-free."""

from pathlib import Path

from lab_control.domain.phase_noise_metrics import PHASE_NOISE_AT_OFFSET_PROFILE
from lab_control.domain.processing import ProcessingProfile
from lab_control.instruments.devices.definition import (
    DeviceDefinition,
    DeviceDocumentation,
    TimedPhaseDefaults,
)

from .adapter import Microchip53100AAdapter, create
from .discovery import PENDING_DISPLAY_NAME, UsbDiscoveryProvider
from .profile import (
    PHASE_NOISE_DURATION,
    PHASE_NOISE_POINTS,
    PHASE_NOISE_SAMPLE_RATE,
    capability_schema,
    profile,
)


def resolve_server(explicit: str) -> Path:
    from .server import find_server

    return find_server(explicit)


DEFINITION = DeviceDefinition(
    profile(),
    Microchip53100AAdapter,
    DeviceDocumentation(
        "Microchip 53100A",
        "measurement-analyzers/phase-noise-53100a",
        "USB：TimeLab 驱动与项目托管 TSERVE64；也支持已有外部 TSERVE",
        "TimeLab 1.780A x64 / 53100A USB 驱动；不使用 VISA/SCPI",
    ),
    Path(__file__).parent,
    offline_processing=ProcessingProfile("frames"),
    deployment_components=("tserve",),
    component_required=lambda config, key: (
        key != "tserve" or bool(config.usb_instance_id) or not config.identity_confirmed
    ),
    component_executable=resolve_server,
    factory=create,
    fixed_endpoint=True,  # The TSERVE host and any data endpoint are selected independently.
    capability_schema=capability_schema,
    discovery_factory=UsbDiscoveryProvider,
    discovery_connection_only_transports=("tserve",),
    acquisition_initiate_editable=False,
    management_surface=True,
    monitoring_surface=False,
    timed_phase=TimedPhaseDefaults(PHASE_NOISE_POINTS, PHASE_NOISE_SAMPLE_RATE, PHASE_NOISE_DURATION),
    pending_display_name=PENDING_DISPLAY_NAME,
    metric_profiles=(PHASE_NOISE_AT_OFFSET_PROFILE,),
)
