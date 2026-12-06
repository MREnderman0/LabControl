from dataclasses import replace

import pytest

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError
from lab_control.instruments.common.coremorrow import build_frame, parse_frame
from lab_control.instruments.devices.coremorrow_e70_d3s_l import E70Adapter
from lab_control.instruments.devices.coremorrow_e70_d3s_l.profile import profile
from lab_control.instruments.devices.coremorrow_e70_d3s_l.protocol import (
    encode_numeric,
    loop_mode,
    numeric,
    single_point,
)

from .peer import Peer


@pytest.fixture
def connected():
    peer = Peer()
    adapter = E70Adapter(peer, profile(), ConnectionConfig("mock://e70", "coremorrow.e70_d3s_l", "mock"))
    adapter.identify()
    adapter.SETTLE_TIMEOUT = 0
    return adapter, peer


def test_sdk_golden_commands_and_exact_microradian():
    assert single_point(1, 1, 0.001, angle=True).hex() == "aa010b0100000000000aab"
    assert single_point(1, 1, 4.218, angle=True).hex() == "aa010b0100000004088429"
    assert loop_mode(1, 1, "OPEN").hex() == "aa01081200004ffe"
    assert loop_mode(1, 1, "CLOSED").hex() == "aa010812000043f2"
    assert numeric(encode_numeric(0.001)) == 0.001
    for value in (0.00001, float("nan"), -1, True):
        with pytest.raises(DeviceError):
            encode_numeric(value)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda b: b[:-1],
        lambda b: b[:-1] + bytes((b[-1] ^ 1,)),
        lambda b: build_frame(2, 78, payload=b"\x1a"),
        lambda b: build_frame(1, 80, payload=b"\x1a"),
    ],
)
def test_frame_rejects_corruption_and_echo(mutation):
    with pytest.raises(DeviceError):
        parse_frame(mutation(build_frame(1, 78, payload=b"\x1a")), address=1, command_b3=78)


def test_identity_ranges_units_and_no_writes_on_connect(connected):
    a, p = connected
    assert a.identity.model == "E70.D3S-L" and a.identity.serial == ""
    assert a.settings["stage"]["family"] == "S37" and a.settings["stage"]["full_model"] == ""
    assert a.settings["service_identifier"] == "TEST-SERVICE"
    assert a.identity.firmware == "3.6.46"
    assert a.ranges[1] == dict(angle_min=0, angle_max=10, voltage_min=0, voltage_max=120)
    assert a.ranges[3]["voltage_min"] == a.ranges[3]["voltage_max"] == 120
    assert not p.writes
    assert a.read_settings(("angle",), 1)[0].value is None


def test_modes_channels_and_configured_limits(connected):
    a, p = connected
    for channel, op, value in [
        (3, "angle", 0),
        (3, "voltage", 120),
        (3, "loop_mode", "OPEN"),
        (1, "angle", 10.1),
        (1, "voltage", 1),
    ]:
        with pytest.raises(DeviceError):
            a.apply(DeviceCommand(op, {"value": value}, channel, True))
    assert not p.writes
    original_ch2 = a.read("measured_angle", 2)
    assert a.apply(DeviceCommand("angle", {"value": 4.219}, 1, True)).outcome == "success"
    assert a.read("measured_angle", 2) == original_ch2
    assert a.apply(DeviceCommand("loop_mode", {"value": "OPEN"}, 1, True)).outcome == "success"
    assert a.modes[2] == "CLOSED"
    assert a.capabilities_for_channel(1).get("voltage").writable
    assert not a.capabilities_for_channel(1).get("angle").writable
    assert (1, "angle") not in a.last_targets
    a.config = replace(a.config, limits={"voltage": 20})
    with pytest.raises(DeviceError):
        a.apply(DeviceCommand("voltage", {"value": 21}, 1, True))
    assert a.apply(DeviceCommand("voltage", {"value": 20}, 1, True)).outcome == "success"


@pytest.mark.parametrize("fault", ["fail_write", "fail_read_after_write", "ignore_write"])
def test_write_failure_never_retries_and_blocks_uncertain_followup(connected, fault):
    a, p = connected
    setattr(p, fault, True)
    result = a.apply(DeviceCommand("angle", {"value": 5}, 1, True))
    assert result.outcome in {"partial", "uncertain"}
    assert len(p.writes) == 1
    with pytest.raises(DeviceError):
        a.apply(DeviceCommand("angle", {"value": 4.2}, 1, True))
    assert len(p.writes) == 1


def test_unit_identity_and_source_changes_rejected(connected):
    a, p = connected
    p.replies[(21, 0)] = b"\0A"
    with pytest.raises(DeviceError):
        a.apply(DeviceCommand("angle", {"value": 4.219}, 1, True))
    assert not p.writes
    p.replies[(53, None)] = b"\1"
    with pytest.raises(DeviceError):
        a.refresh_capabilities()
    assert not a.capabilities_for_channel(1).get("angle").writable
    p.replies[(78, None)] = b"\x19"
    with pytest.raises(DeviceError):
        a.identify()
