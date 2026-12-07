import math

import pytest

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand, DeviceError

from ..adapter import PowerMeterAdapter
from .peer import Peer


def make():
    peer = Peer()
    adapter = PowerMeterAdapter(
        ConnectionConfig("USB::test", "thorlabs.pm100d2", "tlpmx", expected_serial="MTEST"), peer
    )
    adapter.identify()
    adapter.refresh_capabilities()
    return adapter, peer


def test_exact_identity_and_no_reset():
    adapter, peer = make()
    peer.model = b"PM100D"
    with pytest.raises(DeviceError, match="PM100D2"):
        adapter.identify()
    peer.model, peer.serial = b"PM100D2", b"OTHER"
    with pytest.raises(DeviceError, match="serial"):
        adapter.identify()
    assert not peer.writes
    adapter.close()


@pytest.mark.parametrize("operation,initial,target", [("wavelength", 1550, 1551), ("unit", "W", "DBM")])
def test_actual_parameter_readback_and_restore(operation, initial, target):
    adapter, peer = make()
    assert adapter.read_settings((operation,))[0].value == initial
    result = adapter.apply(DeviceCommand(operation, {"value": target}))
    assert result.outcome == "success" and result.readback == target
    assert result.control_update.readings[0].source == "instrument"
    result = adapter.apply(DeviceCommand(operation, {"value": initial}))
    assert result.readback == initial and len(peer.writes) == 2


def test_mismatch_and_timeout_never_claim_restore_or_retry():
    adapter, peer = make()
    peer.ignore_write = True
    assert adapter.apply(DeviceCommand("wavelength", {"value": 1551})).outcome == "partial"
    peer.fail_write = True
    assert adapter.apply(DeviceCommand("unit", {"value": "DBM"})).outcome == "uncertain"
    assert len(peer.writes) == 2


@pytest.mark.parametrize(
    "command",
    [
        DeviceCommand("wavelength", {"value": 799}),
        DeviceCommand("wavelength", {"value": 1701}),
        DeviceCommand("unit", {"value": "MW"}),
        DeviceCommand("unit", {"value": "W"}, 2),
        DeviceCommand("zero"),
    ],
)
def test_bounds_scope_and_unsupported_operations(command):
    adapter, peer = make()
    with pytest.raises(DeviceError):
        adapter.apply(command)
    assert not peer.writes


@pytest.mark.parametrize(
    "unit,raw,watts", [(0, 0.001, 0.001), (1, 0, 0.001), (1, -30, 1e-6), (0, -1e-9, -1e-9)]
)
def test_power_canonical_watts_and_raw_metadata(unit, raw, watts):
    adapter, peer = make()
    peer.unit, peer.power = unit, raw
    batch = adapter.acquire(AcquisitionRequest())
    measurement = batch.measurements[0]
    assert measurement.unit == "W" and measurement.values[0] == pytest.approx(watts)
    assert measurement.metadata["raw_value"] == raw
    assert measurement.metadata["wavelength_nm"] == 1550
    assert measurement.metadata["raw_unit"] == ("W" if unit == 0 else "DBM")


@pytest.mark.parametrize("value", [math.nan, math.inf, 1e37])
def test_overload_nonfinite_never_recorded(value):
    adapter, peer = make()
    peer.power = value
    with pytest.raises(DeviceError):
        adapter.acquire(AcquisitionRequest())


def test_probe_hotplug_requires_reconnect():
    adapter, peer = make()
    peer.sensor = b""
    with pytest.raises(DeviceError, match="absent"):
        adapter.acquire(AcquisitionRequest())
    peer.sensor = b"S122C"
    with pytest.raises(DeviceError, match="Sensor changed"):
        adapter.apply(DeviceCommand("unit", {"value": "DBM"}))
    assert not peer.writes
