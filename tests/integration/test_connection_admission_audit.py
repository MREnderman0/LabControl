"""Session and discovery admission with isolated stores and synthetic transports."""

import threading
from dataclasses import replace

import pytest

from lab_control.application.network_recovery import NetworkRecovery
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.discovery import dhcp, lan
from lab_control.discovery.providers import ConfiguredDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError, DeviceIdentity

CFG = ConnectionConfig("mock://endpoint", "rs.rtm3004", "mock", expected_serial="TEST-A")


@pytest.fixture
def app(tmp_path):
    with ApplicationRuntime(hardware=False, root=tmp_path) as runtime:
        runtime.sessions.factory = SimulatedInstrument
        yield runtime


def register(app, config=CFG, identity=None):
    return app.inventory.merge(
        DiscoveryCandidate(config, "configured"),
        "first",
        identity or SimulatedInstrument(config).identify(),
        config.adapter,
        reason="identified",
    )["id"]


@pytest.mark.parametrize("serial", ["", "OTHER"])
def test_missing_or_changed_serial_blocks_all_initialization(app, serial):
    key = register(app)
    calls = []

    def make(config):
        adapter = SimulatedInstrument(config)
        adapter.identity = replace(adapter.identity, serial=serial, confidence="model_only")
        adapter.prepare_acquisition = lambda: calls.append("prepare")
        return adapter

    app.sessions.factory = make
    with pytest.raises(DeviceError) as failure:
        app.connect(key).result(3)
    assert failure.value.code == "identity_conflict"
    assert not calls and not app.leases.owns_resources(key)
    assert app.inventory.by_id(key)["identity"]["serial"] == "TEST-A"


def test_opening_not_published_and_released_session_cannot_reconnect(app):
    key = register(app)
    entered, release = threading.Event(), threading.Event()

    def refresh():
        entered.set()
        assert release.wait(3)
        raise DeviceError("mismatch", "remote_interface_mismatch")

    def make(config):
        adapter = SimulatedInstrument(config)
        adapter.refresh_capabilities = refresh
        return adapter

    app.sessions.factory = make
    future = app.connect(key)
    try:
        assert entered.wait(2)
        assert app.sessions.snapshots(key)[0]["connectionState"] == "connecting"
        with pytest.raises(DeviceError):
            app.sessions.submit(key, "identify")
    finally:
        release.set()
    with pytest.raises(DeviceError, match="mismatch"):
        future.result(3)
    failed = app.sessions.sessions[key]
    assert failed.identity is None and failed.resource_state == "released"
    app.sessions.factory = SimulatedInstrument
    app.sessions.connect("peer", CFG).result(3)
    with pytest.raises(DeviceError):
        app.sessions.reconnect(key).result(3)
    assert app.leases.owner(CFG.resource) == "peer"
    assert failed.resource_state == "released" and not app.leases.owns_resources(key)


def test_lost_identity_lock_blocks_reopening_even_with_endpoint_held(app):
    key = register(app)
    identity = app.connect(key).result(3)
    app.leases.release_resources(key, app.leases.keys((f"identity:{identity.key}",)))
    with pytest.raises(DeviceError) as failure:
        app.sessions.reconnect(key, allow_connected=True)
    assert failure.value.code == "resource_lease_lost"


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_publication_retains_no_usable_identity(app, monkeypatch, cleanup_fails):
    key = app.add(CFG)
    original = app.inventory.by_id(key)
    adapter = SimulatedInstrument(CFG)
    app.sessions.factory = lambda _: adapter

    def disk_full(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(app.repository, "save", disk_full)
        if cleanup_fails:
            patch.setattr(adapter, "close", disk_full)
        with pytest.raises(OSError, match="disk full"):
            app.connect(key).result(3)
        session = app.sessions.sessions[key]
        assert session.identity is None and session.state == "error"
        assert session.resource_state == ("release_unconfirmed" if cleanup_fails else "released")
        assert app.leases.owns_resources(key) == cleanup_fails
        assert app.inventory.by_id(key) == original
        with pytest.raises(DeviceError):
            app.sessions.submit(key, "identify")


def test_native_network_moves_require_live_unique_lease(app, monkeypatch):
    config = ConnectionConfig("192.0.2.10", "kplusk.fxe", "kplusk", expected_serial="TEST-517")
    identity = DeviceIdentity("K+K", "FXE2", "TEST-517", "E20-TEST", confidence="protocol")
    key = register(app, config, identity)
    mac = "02:00:00:00:00:17"
    app.inventory.records[key]["dhcpBinding"] = {"identityKey": identity.key, "mac": mac}
    leases = []
    calls = []
    app.lan_settings = lan.LanDiscoverySettings(enabled=True, networks=("192.0.2.0/24",))
    network = NetworkRecovery(app)
    monkeypatch.setattr(app, "network_recovery", network, raising=False)
    monkeypatch.setattr(app.sessions.recovery, "network_route", network.route)
    monkeypatch.setattr(app.sessions.recovery, "verify_move", network.verify_move)
    monkeypatch.setattr(app, "probe", lambda *_: pytest.fail("obsolete host probed"))
    monkeypatch.setattr(app, "hardware", True)

    monkeypatch.setattr(dhcp, "local_dhcp_leases", lambda: tuple(dhcp.DhcpLease(mac, h) for h in leases))
    monkeypatch.setattr(lan, "_physical_ipv4_rows", lambda: (("192.0.2.1", 24),))
    monkeypatch.setattr(
        lan, "conflict_peer_macs", lambda hosts, **kw: {h: mac if h in leases else "" for h in hosts}
    )

    def factory(current):
        calls.append(current.resource)
        assert current.transport == "kplusk"
        adapter = SimulatedInstrument(CFG)
        adapter.identity = identity
        return adapter

    app.sessions.factory = factory
    with pytest.raises(DeviceError) as error:
        app.connect(key)
    assert error.value.code == "connection_failed" and not calls
    leases.append("192.0.2.42")
    app.connect(key).result(3)
    leases.append("192.0.2.43")
    with pytest.raises(DeviceError):
        app.sessions.reconnect(key, allow_connected=True).result(3)
    assert calls == ["192.0.2.42"]
    leases.pop(0)
    app.sessions.reconnect(key).result(3)
    assert calls == ["192.0.2.42", "192.0.2.43"]
    assert app.leases.owner("192.0.2.42") is None
    assert app.leases.owner("192.0.2.43") == key
    assert app.inventory.by_id(key)["config"]["resource"] == "192.0.2.43"


def test_connected_and_stale_configuration_edits_are_rejected(app):
    key = register(app)
    original = app.inventory.by_id(key)
    app.connect(key).result(3)
    new = replace(CFG, resource="mock://new")
    with pytest.raises(DeviceError) as error:
        app.configure_device(key, new)
    assert error.value.code == "task_busy"
    assert app.inventory.by_id(key)["config"]["resource"] == CFG.resource
    app.sessions.disconnect(key)
    with pytest.raises(DeviceError) as error:
        app.configure_device(key, new, expected_record=original)
    assert error.value.code == "configuration_changed"
    app.configure_device(key, new, expected_record=app.inventory.by_id(key))


def test_panel_mode_handshake_is_never_used_for_discovery(app):
    config = ConnectionConfig("ASRL144::INSTR", "gwinstek.gpd4303s", "visa", expected_serial="TEST")
    app.discovery.probe = lambda *_: pytest.fail("REMOTE would change panel mode")
    report = app.discovery.scan((ConfiguredDiscoveryProvider((config,)),)).result(4)
    assert report["items"][0]["reason"] == "identity_requires_explicit_connection"
    assert not app.inventory.all()[0]["identity"]
