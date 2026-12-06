"""Declared E70 capabilities; writable ranges come from the connected device."""

from dataclasses import replace

from lab_control.domain.instruments import Capability, CapabilitySet
from lab_control.instruments.base import CommandSpec, Profile, enum, parameter

ADAPTER_ID = "coremorrow.e70_d3s_l"
MODEL = "E70.D3S-L"
SOURCE = "https://www.coremorrow.com/TEST-RECORD/E70-PiezoControllerxin.pdf"


def capability_schema(config=None):
    ops = (
        Capability(
            "angle",
            {"value": parameter("mrad", 0, 10)},
            writable=True,
            channel_scoped=True,
            requires_confirmation=True,
        ),
        Capability(
            "voltage",
            {"value": parameter("V", 0, 120)},
            writable=True,
            channel_scoped=True,
            requires_confirmation=True,
        ),
        Capability("measured_angle", {"value": parameter("mrad", 0, 10)}, readable=True, channel_scoped=True),
        Capability("measured_voltage", {"value": parameter("V", 0, 120)}, readable=True, channel_scoped=True),
        Capability(
            "loop_mode",
            {"value": enum("OPEN", "CLOSED")},
            readable=True,
            writable=True,
            channel_scoped=True,
            requires_confirmation=True,
        ),
        Capability("input_source", readable=True, channel_scoped=True),
        Capability("device_config", readable=True),
    )
    return CapabilitySet(
        "power_supply",
        (1, 2, 3),
        tuple(
            replace(c, source=SOURCE, section="Vendor SDK 25.09.26 + firmware 3.6.46 binary replies")
            for c in ops
        ),
    )


def profile():
    return Profile(
        adapter_id=ADAPTER_ID,
        manufacturer=("CoreMorrow", "芯明天"),
        models=(MODEL,),
        category="power_supply",
        channels=(1, 2, 3),
        source=SOURCE,
        revision="E70.D3S-L / vendor SDK 25.09.26; firmware 3.6.46 wire verification",
        commands={c.name: CommandSpec(c) for c in capability_schema().operations},
        status=("device_config",),
        identity_query="XMT_E70_READ_IDENTITY",
        error_query="",
        acquisition="",
    )


def channel_capability_schema(config, channel):
    schema = capability_schema(config)
    if channel != 3:
        return schema
    return replace(
        schema,
        operations=tuple(
            replace(
                c, writable=False, available=c.name != "measured_angle", reason="恒压通道仅提供状态与电压回读"
            )
            for c in schema.operations
        ),
    )
