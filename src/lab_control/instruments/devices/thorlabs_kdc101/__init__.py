"""Independent KDC101 + PRM1-Z8 single-axis model."""

from dataclasses import replace
from pathlib import Path

from lab_control.instruments.devices.definition import DeviceDefinition, DeviceDocumentation, DeviceModel

from .adapter import MotionAdapter
from .profile import SOURCE
from .protocol import enumerate_kinesis


def create_adapter(config):
    from lab_control.application.environment import find_sdk
    from lab_control.domain.instruments import Unsupported

    if config.transport != "kinesis":
        raise Unsupported("KDC101 requires Kinesis native USB")
    return MotionAdapter(config if config.sdk_path else replace(config, sdk_path=find_sdk("kinesis")))


DEFINITION = DeviceDefinition(
    None,
    None,
    DeviceDocumentation(
        "Thorlabs KDC101 + PRM1-Z8",
        "motion-controllers/thorlabs-kdc101",
        "Kinesis 原生 USB；每个串号独立单轴",
        "已安装 Kinesis x64 C API，不加载设备默认设置",
    ),
    Path(__file__).parent,
    model=DeviceModel(
        "thorlabs.kdc101",
        ("Thorlabs",),
        ("KDC101",),
        "motion_controller",
        SOURCE,
        "Kinesis 1.14.59 C API / PRM1-Z8",
    ),
    factory=create_adapter,
    capability_schema=MotionAdapter.capability_schema,
    deployment_components=("thorlabs-kinesis",),
    discovery_enumerator=enumerate_kinesis,
    discovery_transports=("kinesis",),
    discovery_connection_only_transports=("kinesis",),
    supported_transports=("kinesis",),
    identity_requires_adapter=True,
    management_surface=True,
    monitoring_surface=False,
    direct_click_operations=("move_absolute",),
)
