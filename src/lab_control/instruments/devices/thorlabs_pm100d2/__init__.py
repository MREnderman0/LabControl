"""Independent PM100D2 model registration."""

from dataclasses import replace
from pathlib import Path

from lab_control.domain.processing import ProcessingProfile
from lab_control.instruments.devices.definition import DeviceDefinition, DeviceDocumentation, DeviceModel
from lab_control.transport.tlpm import enumerate_tlpmx

from .adapter import SOURCE, PowerMeterAdapter


def create_adapter(config):
    from lab_control.application.environment import find_sdk
    from lab_control.domain.instruments import Unsupported

    if config.transport != "tlpmx":
        raise Unsupported("PM100D2 requires TLPMX")
    return PowerMeterAdapter(config if config.sdk_path else replace(config, sdk_path=find_sdk("tlpmx")))


DEFINITION = DeviceDefinition(
    None,
    None,
    DeviceDocumentation(
        "Thorlabs PM100D2",
        "measurement-analyzers/thorlabs-pm100d2",
        "USB TMC；兼容的 C 系列功率探头",
        "现有 TLPMX x64；不更换驱动",
    ),
    Path(__file__).parent,
    model=DeviceModel(
        "thorlabs.pm100d2",
        ("Thorlabs",),
        ("PM100D2",),
        "optical_power_meter",
        SOURCE,
        "DOC-102793 Rev A / TLPMX 5.7",
        "scalar",
    ),
    factory=create_adapter,
    capability_schema=PowerMeterAdapter.capability_schema,
    deployment_components=("thorlabs-opm",),
    discovery_enumerator=enumerate_tlpmx,
    discovery_transports=("tlpmx",),
    discovery_connection_only_transports=("tlpmx",),
    supported_transports=("tlpmx",),
    identity_requires_adapter=True,
    offline_processing=ProcessingProfile("scalar", power_units=True),
)
