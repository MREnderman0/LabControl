"""Fault injection at the discovery, retry and acquisition boundaries."""

import time
from dataclasses import replace

import pytest

from lab_control.application import connection_retry
from lab_control.application.network_recovery import NetworkRecovery
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.discovery.providers import SerialDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceError
from lab_control.instruments.registry import DEVICE_DEFINITIONS


@pytest.fixture
def runtime(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = SimulatedInstrument
        yield app


def wait_until(check):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and not check():
        time.sleep(0.005)
    assert check()


def asset(app, cfg):
    identity = SimulatedInstrument(cfg).identify()
    row = app.inventory.merge(DiscoveryCandidate(cfg, "configured"), "first", identity, cfg.adapter)
    return row["id"], identity


def test_replacement_bridge_cannot_take_over_same_com(runtime, monkeypatch):
    cfg = ConnectionConfig("COM20", "rs.rtm3004", "serial", usb_instance_id="original", expected_serial="SIM")
    key, _ = asset(runtime, cfg)
    opened = []

    def build(config):
        opened.append(config.resource)
        return SimulatedInstrument(config)

    runtime.sessions.factory = build
    runtime.sessions.recovery.serial_route = runtime.serial_autoconnect.recovery_route
    runtime.sessions.recovery.serial_verified = runtime.serial_autoconnect.verified_route
    runtime.sessions.connect(key, cfg, configure_acquisition=False).result(3)
    ports = [DiscoveryCandidate(replace(cfg, usb_instance_id="different"), "serial")]
    monkeypatch.setattr(SerialDiscoveryProvider, "enumerate", lambda self: tuple(ports))
    with pytest.raises(DeviceError) as missing:
        runtime.sessions.reconnect(key, allow_connected=True).result(3)
    assert missing.value.code == "disconnected"
    ports.extend(DiscoveryCandidate(replace(cfg, resource=port), "serial") for port in ("COM21", "COM22"))
    with pytest.raises(DeviceError) as conflict:
        runtime.sessions.reconnect(key).result(3)
    assert conflict.value.code == "identity_conflict" and opened == ["COM20"]
    ports.pop()
    runtime.sessions.reconnect(key).result(3)
    assert opened == ["COM20", "COM21"]
    assert runtime.leases.owner("COM21") == key and not runtime.leases.owner("COM20")
    assert runtime.inventory.all()[0]["config"]["resource"] == "COM21"


def test_idle_status_recovers_without_replaying_the_read(runtime):
    key, _ = asset(runtime, ConnectionConfig("mock://idle", "rs.rtm3004", "mock"))
    runtime.connections.request(key, configure=False).result(3)
    session = runtime.sessions.sessions[key]
    original = session.session_id
    calls = []

    def fail():
        calls.append("status")
        raise DeviceError("gone", "disconnected")

    session.adapter.read_status = fail
    with pytest.raises(DeviceError):
        runtime.sessions.submit(key, "status").result(3)
    wait_until(
        lambda: session.session_id != original and runtime.connections.snapshots()[key]["phase"] == "online"
    )
    assert calls == ["status"] and session.state == "connected" and not session.last_status


def test_idle_port_reused_by_different_usb_drops_the_stale_session(runtime, monkeypatch):
    cfg = ConnectionConfig("COM20", "rs.rtm3004", "serial", usb_instance_id="original", expected_serial="SIM")
    definition = replace(DEVICE_DEFINITIONS[cfg.adapter], serial_autoconnect="usb_bridge")
    monkeypatch.setitem(DEVICE_DEFINITIONS, cfg.adapter, definition)
    key, _ = asset(runtime, cfg)
    runtime.device_changes.enabled = True
    runtime.discovery.probe = lambda *_: pytest.fail("never probe an unrelated bridge")
    runtime.connections.request(key, configure=False).result(3)
    other = DiscoveryCandidate(replace(cfg, usb_instance_id="different"), "serial")
    runtime.serial_autoconnect.poll((other,))
    assert runtime.connections.snapshots()[key]["phase"] == "waiting"
    assert key not in runtime.sessions.sessions and not runtime.leases.owns_resources(key)


def test_mismatched_remote_interface_fails_closed(runtime):
    key, _ = asset(runtime, ConnectionConfig("mock://wrong-route", "rs.rtm3004", "mock"))

    def refresh():
        raise DeviceError("wrong interface", "remote_interface_mismatch")

    def build(config):
        adapter = SimulatedInstrument(config)
        adapter.refresh_capabilities = refresh
        return adapter

    runtime.sessions.factory = build
    with pytest.raises(DeviceError) as error:
        runtime.connections.request(key, configure=False).result(3)
    assert error.value.code == "remote_interface_mismatch"
    assert runtime.connections.snapshots()[key]["phase"] == "blocked"
    assert not runtime.leases.owns_resources(key)


def test_initialization_needs_new_authorized_acquisition_after_manual_retry(runtime):
    key, _ = asset(runtime, ConnectionConfig("mock://init", "rs.rtm3004", "mock"))
    attempts = []

    def prepare():
        attempts.append(1)
        if len(attempts) == 1:
            raise DeviceError("uncertain setup", "timeout")

    def build(config):
        adapter = SimulatedInstrument(config)
        adapter.prepare_acquisition = prepare
        return adapter

    runtime.sessions.factory = build
    runtime.connections.request(key, configure=None).result(3)
    req = AcquisitionRequest("waveform", (1,), 32, confirmed=True)
    with pytest.raises(DeviceError) as failed:
        runtime.sessions.submit(key, "acquire", req).result(3)
    assert failed.value.code == "recovery_initialization_failed"
    with pytest.raises(DeviceError):
        runtime.connections.request(key).result(3)
    runtime.connections.request(key, reconnect=True).result(3)
    assert len(attempts) == 1
    runtime.sessions.submit(key, "acquire", req).result(3)
    assert len(attempts) == 2


@pytest.mark.parametrize("error", ["resource_busy", "timeout"])
def test_reidentified_endpoint_wakes_busy_or_long_retry_once(runtime, monkeypatch, error):
    cfg = ConnectionConfig("TCPIP0::192.0.2.11::inst0::INSTR", "rs.rtm3004", "visa")
    key, _ = asset(runtime, cfg)
    monkeypatch.setattr(connection_retry, "retry_delay", lambda *args, **kwargs: 300.0)
    opened = []

    def build(config):
        opened.append(config.resource)
        if len(opened) < 3:
            raise DeviceError("unavailable", error)
        return SimulatedInstrument(config)

    runtime.sessions.factory = build
    with pytest.raises(DeviceError):
        runtime.connections.request(key, configure=False).result(3)
    item = {"device_id": key, "reason": "identified", "resource": cfg.resource}
    report = {"id": "retry-one", "state": "complete", "items": [item]}
    runtime.connections.discovered({**report, "items": [{**item, "reason": "cached_active_session"}]})
    assert len(opened) == 1
    runtime.connections.discovered(report)
    wait_until(lambda: len(opened) == 2 and not runtime.connections.snapshots()[key]["inFlight"])
    runtime.connections.discovered(report)
    intent = runtime.connections.intents[key]
    assert intent.due is None or intent.due - time.monotonic() > 290
    assert len(opened) == 2
    runtime.connections.discovered({**report, "id": "retry-two"})
    wait_until(lambda: runtime.connections.snapshots()[key]["phase"] == "online")
    runtime.connections.disconnect(key).result(3)
    runtime.connections.discovered({**report, "id": "retry-three"})
    assert len(opened) == 3 and key not in runtime.connections.snapshots()


@pytest.mark.parametrize("template", ["tcp://192.0.2.{}:5001", "TCPIP0::192.0.2.{}::5001::SOCKET"])
def test_native_tcp_recovers_verified_host_keeps_port_and_source(runtime, template, monkeypatch):
    monkeypatch.setattr("lab_control.discovery.dhcp.has_lease_claim", lambda host: False)
    cfg = ConnectionConfig(
        template.format(30), "rs.rtm3004", "tcp", source_address="192.0.2.2", expected_serial="SIM"
    )
    key, ident = asset(runtime, cfg)
    route = NetworkRecovery(runtime)
    runtime.sessions.recovery.network_route = route.route
    runtime.sessions.recovery.verify_move = route.verify_move
    runtime.sessions.connect(key, cfg, configure_acquisition=False).result(3)
    new = replace(cfg, resource="TCPIP0::192.0.2.31::5025::SOCKET")
    runtime.inventory.merge(
        DiscoveryCandidate(new, "configured"), "next", ident, cfg.adapter, reason="identified"
    )
    session = runtime.sessions.sessions[key]
    runtime.inventory.records[key]["primaryResourceExplicit"] = True
    assert route.route(session) == cfg
    runtime.inventory.records[key]["primaryResourceExplicit"] = False
    probes = []

    def offline(candidate):
        probes.append(candidate.config)
        raise DeviceError("old host offline", "timeout")

    runtime.probe = offline
    runtime.sessions.reconnect(key, allow_connected=True).result(3)
    assert probes == [cfg]
    assert session.config == replace(cfg, resource=template.format(31))
    assert not runtime.leases.owner(cfg.resource) and runtime.leases.owner(template.format(31)) == key
