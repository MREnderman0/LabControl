import ctypes as ct
import time

import pytest

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError

from ..adapter import MotionAdapter
from ..profile import path_bounds
from ..protocol import DeviceInfo, HardwareInfo
from .peer import STAGE, Peer


def make(serial="27000001"):
    peer = Peer(serial)
    adapter = MotionAdapter(
        ConnectionConfig("KINESIS::" + serial, "thorlabs.kdc101", "kinesis", timeout=0.1), peer, stage=STAGE
    )
    adapter.identify()
    adapter.refresh_capabilities()
    return adapter, peer


def test_abi_packing_and_verified_conversion():
    assert ct.sizeof(DeviceInfo) == 100
    assert ct.sizeof(HardwareInfo) == 84
    assert STAGE.encode(10) == 19196
    assert abs(STAGE.decode(STAGE.encode(10)) - 10) < 1 / STAGE.counts_per_degree
    assert path_bounds(10000, 8000, 1920) == (6080, 10000)


def test_nonblocking_move_accepted_then_fresh_arrival_and_exact_count_restore():
    adapter, peer = make()
    original = peer.position
    started = time.perf_counter()
    result = adapter.apply(DeviceCommand("move_absolute", {"value": 30}, confirmed=True))
    assert time.perf_counter() - started < 1
    assert result.acknowledged and result.readback is None and not adapter.state["arrived"]
    assert peer.position == original
    assert adapter.read_status().values["moving"]
    peer.complete()
    assert adapter.read_status().values["arrived"]
    restored = adapter.apply(
        DeviceCommand("move_absolute", {"value": STAGE.decode(original)}, confirmed=True)
    )
    assert restored.outcome == "success" and peer.target == original
    peer.complete()
    assert adapter.read_status().values["raw_position"] == original
    assert [c[0] for c in peer.writes] == ["CC_MoveToPosition", "CC_MoveToPosition"]


@pytest.mark.parametrize(
    "command",
    [
        DeviceCommand("move_absolute", {"value": -1}, confirmed=True),
        DeviceCommand("move_absolute", {"value": 361}, confirmed=True),
        DeviceCommand("move_absolute", {"value": 0}, confirmed=True),
        DeviceCommand("move_absolute", {"value": 30}),
        DeviceCommand("home"),
        DeviceCommand("stop", channel=2),
    ],
)
def test_bounds_backlash_authorization_and_channel_isolation(command):
    adapter, peer = make()
    with pytest.raises(DeviceError):
        adapter.apply(command)
    assert not peer.writes


def test_unhomed_motion_blocked_but_authorized_home_available():
    adapter, peer = make()
    peer.bits &= ~0x400
    with pytest.raises(DeviceError, match="homed"):
        adapter.apply(DeviceCommand("move_absolute", {"value": 30}, confirmed=True))
    assert not peer.writes
    assert adapter.apply(DeviceCommand("home", confirmed=True)).acknowledged


def test_stale_timeout_no_retry_but_stop_without_read_preflight():
    adapter, peer = make()
    peer.stale = True
    with pytest.raises(DeviceError, match="fresh"):
        adapter.read_status()
    before = len(peer.calls)
    assert adapter.apply(DeviceCommand("stop")).acknowledged
    assert [c[0] for c in peer.calls[before:]] == ["CC_StopImmediate"]
    peer.fail_write = True
    assert adapter.apply(DeviceCommand("stop")).outcome == "uncertain"
    assert len(peer.writes) == 2


def test_restore_failure_remains_unknown_and_other_serial_untouched():
    adapter, peer = make()
    other, untouched = make("27000002")
    adapter.apply(DeviceCommand("move_absolute", {"value": 30}, confirmed=True))
    peer.complete()
    adapter.read_status()
    peer.fail_restore = True
    assert adapter.apply(DeviceCommand("move_absolute", {"value": 20}, confirmed=True)).outcome == "uncertain"
    assert adapter.pending_motion == "unknown" and not adapter.state["fresh"]
    assert not untouched.writes
    assert other.read_status().values["raw_position"] == STAGE.encode(20)
