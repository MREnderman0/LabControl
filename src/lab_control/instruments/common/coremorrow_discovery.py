"""Read-only family routing via registered model-owned configuration matchers."""

from dataclasses import replace

from .coremorrow import build_read, parse_frame


def specific_definition(payload):
    from lab_control.instruments.registry import DEVICE_DEFINITIONS

    matches = [
        d
        for d in DEVICE_DEFINITIONS.values()
        if d.discovery_config_match and d.discovery_config_match(payload)
    ]
    return matches[0] if len(matches) == 1 else None


def identify_serial_family(transport, config):
    from lab_control.instruments.registry import build_scpi_adapter

    frame = parse_frame(transport.query_frame(build_read(1, 80)), address=1, command_b3=80, command_b4=0)
    definition = specific_definition(frame.payload)
    selected = replace(config, adapter=definition.adapter_id) if definition else config
    return build_scpi_adapter(selected, transport).identify()
