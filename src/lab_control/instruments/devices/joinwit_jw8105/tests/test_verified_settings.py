import pytest

from lab_control.domain.instruments import DeviceCommand

from .test_protocol import DEFINITION, Jw8105Adapter, MockFrameTransport, build_frame, config


@pytest.mark.parametrize(
    "operation,value,write,read,payload,actual",
    [
        ("wavelength", 1310, 0x0147, 0x0149, (155000).to_bytes(4, "little"), 1550),
        ("sampling_rate", 1, 0x0439, 0x043D, bytes([2] * 9), 2),
        ("display_wavelengths", [1310], 0x0733, 0x0731, b"\x01" + (1550).to_bytes(2, "little"), (1550,)),
    ],
)
def test_mismatched_receipt_keeps_actual_value_and_no_replay(operation, value, write, read, payload, actual):
    wire = MockFrameTransport([build_frame(1, write), build_frame(1, read, payload)])
    adapter = Jw8105Adapter(wire, DEFINITION.profile, config())
    result = adapter.apply(DeviceCommand(operation, {"value": value}, confirmed=True))
    assert result.outcome == "partial" and "readback_mismatch" in result.error
    assert result.readback == actual == adapter.configuration[f"1.{operation}"]["value"]
    assert len(wire.history) == 2


def test_wavelength_is_compared_at_protocol_precision():
    wire = MockFrameTransport(
        [build_frame(1, 0x0147), build_frame(1, 0x0149, (131000).to_bytes(4, "little"))]
    )
    adapter = Jw8105Adapter(wire, DEFINITION.profile, config())
    result = adapter.apply(DeviceCommand("wavelength", {"value": 1310.002}, confirmed=True))
    assert result.outcome == "success" and adapter.configuration["1.wavelength"]["value"] == 1310.0
