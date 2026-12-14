"""A trigger grant is separate from changing a live counter's operating mode."""

from dataclasses import replace

import pytest

from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.registry import build_scpi_adapter

from .fake import Counter
from .test_adapter import adapter, request


@pytest.fixture
def runtime(tmp_path):
    wires = []

    def make(cfg):
        wire = Counter()
        wires.append(wire)
        return build_scpi_adapter(cfg, wire)

    with ApplicationRuntime(hardware=False, root=tmp_path) as app:
        app.sessions.factory = make
        key = app.add(
            ConnectionConfig("mock://counter", "keysight.53220a", "mock", expected_serial="TEST-COUNTER")
        )
        app.connect(key, configure_acquisition=False).result(3)
        yield app, key, wires


def test_trigger_only_checks_configuration_before_any_write(runtime):
    app, key, wires = runtime
    wire = wires[0]
    req = replace(request(), allow_setup=False, prepare_session=False)
    with pytest.raises(DeviceError) as exc:
        app.sessions.submit(key, "acquire", req).result(3)
    assert exc.value.code == "acquisition_setup_required"
    assert all("?" in command for command in wire.history)
    wire.state["FORM:DATA"] = "REAL,64"
    assert app.sessions.submit(key, "acquire", req).result(3).measurements[0].values == (100e6,)
    assert [command for command in wire.history if "?" not in command] == ["INIT:IMM"]


@pytest.mark.parametrize("failure", ["ABOR", "FORM:DATA REAL,64", "INIT:IMM"])
def test_uncertain_write_halts_scheduler_without_replay(runtime, qtbot, failure):
    app, key, wires = runtime
    wire = wires[0]
    wire.failure = failure
    app.monitoring.start(key, (request(2),), interval=0.05)
    qtbot.waitUntil(lambda: failure in wire.history)
    qtbot.waitUntil(lambda: not app.monitoring.snapshots()[key]["running"])
    app.monitoring.stop(key).result(4)
    assert wire.history.count(failure) == 1 and len(wires) == 1
    state = app.sessions.snapshots(key)[0]
    assert state["connectionErrorCode"] == "recovery_initialization_failed"
    prep = state["acquisitionPreparation"]
    assert prep["uncertain"] and prep["before"] and prep["commands"][0] == "ABOR"
    assert "after" in prep
    with pytest.raises(DeviceError):
        app.sessions.reconnect(key, explicit=False)


def test_verification_failure_is_not_replayed():
    device, wire = adapter()
    query = wire.query

    def timeout(command):
        if command == "FORM:DATA?" and "FORM:DATA REAL,64" in wire.history:
            raise DeviceError("readback timeout", "timeout")
        return query(command)

    wire.query = timeout
    for _ in range(2):
        with pytest.raises(DeviceError) as error:
            device.acquire(request())
        assert error.value.code == "recovery_initialization_failed"
    assert wire.history.count("FORM:DATA REAL,64") == 1


def test_prepared_counter_rechecks_gate_before_each_trigger():
    device, wire = adapter()
    device.acquire(request())
    wire.history.clear()
    wire.state["OUTP:STAT"] = "1"
    with pytest.raises(DeviceError, match="Gate"):
        device.acquire(request())
    assert "OUTP:STAT?" in wire.history and all("?" in command for command in wire.history)
