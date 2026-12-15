"""Lease changes across initial opens, retry workers and in-session recovery. No hardware."""

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from lab_control.application.acquisition_recovery import Recovery
from lab_control.application.leases import ResourceLeases
from lab_control.application.network_recovery import NetworkRecovery
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.discovery import dhcp, lan
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig, network_host
from lab_control.domain.instruments import DeviceError, DeviceIdentity

A, B, C = "192.0.2.11", "192.0.2.12", "192.0.2.13"
MA, MB = "02:00:00:00:00:11", "02:00:00:00:00:12"


def register(app, address, mac, serial):
    config = ConnectionConfig(f"TCPIP0::{address}::inst0::INSTR", "rs.fph", expected_serial=serial)
    identity = replace(SimulatedInstrument(config).identify(), confidence="exact")
    item = app.inventory.merge(
        DiscoveryCandidate(config, "lan"), "original", identity, config.adapter, reason="identified"
    )
    key = item["id"]
    app.inventory.records[key]["dhcpBinding"] = {"identityKey": identity.key, "mac": mac}
    return key, config, identity


@pytest.fixture
def lab(tmp_path, monkeypatch):
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        key, cfg, ident = register(app, A, MA, "SERIAL-1")
        lab = SimpleNamespace(
            app=app,
            key=key,
            cfg=cfg,
            ident=ident,
            leases={A: MA},
            peers={A: MA},
            units={A: ident},
            opens=[],
            setups=[],
            starts=[],
            interfaces=[],
        )

        def new_adapter(config):
            host = network_host(config.resource)
            lab.opens.append(host)
            device = SimulatedInstrument(config)
            device.identity = lab.units[host]
            device.prepare_acquisition = lambda: lab.setups.append(host)
            return device

        def interfaces():
            lab.interfaces.append(threading.current_thread())
            return (("192.0.2.1", 24),)

        app.lan_settings = lan.LanDiscoverySettings(enabled=True, networks=("192.0.2.0/24",))
        monkeypatch.setattr(lan, "_physical_ipv4_rows", interfaces)
        monkeypatch.setattr(
            lan, "conflict_peer_macs", lambda hosts, **kw: {h: lab.peers.get(h, "") for h in hosts}
        )
        monkeypatch.setattr(
            dhcp,
            "local_dhcp_leases",
            lambda: tuple(dhcp.DhcpLease(mac, addr) for addr, mac in lab.leases.items()),
        )
        monkeypatch.setattr(dhcp, "has_lease_claim", lambda addr: addr in lab.leases)
        monkeypatch.setattr(app, "hardware", True)
        monkeypatch.setattr(app, "network_recovery", NetworkRecovery(app), raising=False)
        app.sessions.factory = new_adapter
        app.sessions.recovery.network_route = app.network_recovery.route
        app.sessions.recovery.verify_move = app.network_recovery.verify_move
        app.sessions.recovery.reassigned = app.network_recovery.reassigned
        monkeypatch.setattr(app, "probe", lambda *_: pytest.fail("stale address probed"))
        monkeypatch.setattr(
            app, "_record_after_connect", lambda key, adapter, **kw: lab.starts.append((key, kw))
        )
        yield lab


def move(lab, target=B):
    lab.leases = {A: MB, target: MA}
    lab.peers = dict(lab.leases)
    lab.units = {A: replace(lab.ident, serial="OTHER"), target: lab.ident}


def eventually(predicate):
    deadline = time.monotonic() + 4
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()


@pytest.mark.parametrize(
    "bad", ["missing", "ambiguous", "wrong_peer", "unresolved", "duplicate", "missing_binding"]
)
def test_no_guessing_before_any_io(lab, bad):
    move(lab)
    if bad == "missing":
        lab.leases.clear()
    elif bad == "ambiguous":
        lab.leases[C] = MA
    elif bad == "wrong_peer":
        lab.peers[B] = MB
    elif bad == "unresolved":
        lab.peers.clear()
    elif bad == "duplicate":
        lab.peers[A] = MA
    else:
        lab.app.inventory.records[lab.key]["dhcpBinding"]["identityKey"] = "OTHER"
    with pytest.raises(DeviceError) as err:
        lab.app.connect(lab.key).result(3)
    assert err.value.code == (
        "identity_conflict" if bad in {"duplicate", "missing_binding"} else "connection_failed"
    )
    assert not lab.opens and not lab.starts and not lab.setups
    assert threading.current_thread() not in lab.interfaces


@pytest.mark.parametrize("mismatch", ["model", "serial", "lease", "binding"])
def test_wrong_unit_or_race_blocks_setup_record_and_address_publication(lab, mismatch):
    move(lab)
    factory = lab.app.sessions.factory

    def raced(config):
        adapter = factory(config)
        if mismatch == "lease":
            lab.leases[B] = MB
        elif mismatch == "binding":
            lab.app.inventory.records[lab.key]["dhcpBinding"]["mac"] = MB
        else:
            adapter.identity = replace(lab.ident, **{mismatch: "OTHER"})
        return adapter

    lab.app.sessions.factory = raced
    with pytest.raises(DeviceError) as err:
        lab.app.connect(lab.key).result(3)
    assert err.value.code == ("connection_failed" if mismatch == "lease" else "identity_conflict")
    assert lab.opens == [B] and not lab.starts and not lab.setups
    assert lab.app.inventory.by_id(lab.key)["config"]["resource"] == lab.cfg.resource
    assert not lab.app.leases.owner(f"TCPIP0::{B}::inst0::INSTR")


def test_initial_retry_then_idle_automatic_and_manual_relocation(lab):
    app, key = lab.app, lab.key
    app.inventory.edit(key, display_name="Test bench", slot="A")
    app.record_on_connect[key] = lab.cfg.adapter
    lab.leases.clear()
    with pytest.raises(DeviceError) as err:
        app.connections.request(key).result(3)
    assert err.value.code == "connection_failed"
    assert app.connections.snapshots()[key]["phase"] == "retrying"
    assert not lab.opens and not lab.starts
    move(lab)
    eventually(lambda: app.connections.snapshots()[key]["phase"] == "online")
    session = app.sessions.sessions[key]
    assert network_host(session.config.resource) == B
    assert not app.leases.owner(lab.cfg.resource)
    assert lab.starts == [(key, {})]
    assert app.inventory.by_id(key)["candidates"][lab.cfg.resource]["retired"]
    move(lab, C)
    app.connections.settings_failed(key, session.session_id, DeviceError("lost", "disconnected"))
    eventually(lambda: app.connections.snapshots()[key]["phase"] == "online")
    assert network_host(session.config.resource) == C
    move(lab)
    app.connections.request(key, reconnect=True).result(3)
    assert lab.opens == [B, C, B] and lab.setups == lab.opens
    assert lab.starts == [(key, {}), (key, {"resumed": True}), (key, {"resumed": True})]
    row = app.inventory.by_id(key)
    assert row["displayName"] == "Test bench" and app.record_on_connect[key] == lab.cfg.adapter
    assert network_host(row["config"]["resource"]) == B and row["dhcpBinding"]["mac"] == MA
    assert session.identity == lab.ident


def test_acquisition_revalidates_even_when_address_has_not_changed(lab):
    app, key = lab.app, lab.key
    app.connect(key).result(3)
    lab.peers[A] = MB
    with pytest.raises(DeviceError) as err:
        app.sessions.try_recover(key, Recovery("lost", "disconnected")).result(3)
    assert err.value.code == "connection_failed"
    session = app.sessions.sessions[key]
    assert session.adapter is None and lab.opens == lab.setups == [A]
    move(lab)
    app.sessions.try_recover(key, Recovery("lost", "device_not_present")).result(3)
    assert session.recovery.ready and lab.opens == lab.setups == [A, B]
    assert lab.starts == [(key, {})]


def test_active_ip_exchange_never_releases_identity_or_uses_wrong_session(lab):
    app, key = lab.app, lab.key
    other, cfg, ident = register(app, B, MB, "SERIAL-2")
    lab.leases[B] = lab.peers[B] = MB
    lab.units[B] = ident
    app.connect(key).result(3)
    app.connect(other).result(3)
    assert len(lab.interfaces) == 1
    move(lab)
    lab.units[A] = ident
    with pytest.raises(DeviceError) as err:
        app.sessions.reconnect(key, allow_connected=True).result(3)
    assert err.value.code == "connection_failed"
    assert app.sessions.sessions[key].adapter is None and not app.leases.owner(lab.cfg.resource)
    assert app.leases.owner(f"identity:{lab.ident.key}") == key
    assert app.leases.owner(cfg.resource) == other
    assert app.sessions.reconnect(other, allow_connected=True).result(3) == ident
    assert app.sessions.reconnect(key).result(3) == lab.ident
    assert lab.opens == [A, B, A, B]
    assert app.leases.owner(lab.cfg.resource) == other and app.leases.owner(cfg.resource) == key
    assert app.inventory.by_id(other)["identityKey"] == ident.key
    assert app.inventory.by_id(key)["identityKey"] == lab.ident.key


def test_pending_review_does_not_trigger_auto_connection(lab, monkeypatch):
    app, key = lab.app, lab.key
    app.device_changes.enabled = True
    app.connections.discovery_exceptions[key] = lab.cfg.adapter
    monkeypatch.setattr(app.connections, "request", lambda *a, **kw: pytest.fail("premature connection"))
    monkeypatch.setattr(app.connections, "_wake_verified", lambda *a, **kw: pytest.fail("premature retry"))
    app.connections.discovered(
        {
            "state": "complete",
            "id": "review",
            "items": [
                {
                    "device_id": key,
                    "resource": lab.cfg.resource,
                    "reason": "identified",
                    "identityRecheckPending": "pending",
                }
            ],
        }
    )


@pytest.mark.parametrize("explicit", [True, False])
def test_reused_login_endpoint_never_receives_credentials(lab, monkeypatch, explicit):
    app = lab.app
    config = ConnectionConfig(f"TCPIP0::{C}::10001::SOCKET", "ceyear.6362d", expected_serial="UNIT-1")
    identity = DeviceIdentity("Ceyear Technologies", "CY6362D", "UNIT-1", "2.2.1")
    app.inventory.merge(DiscoveryCandidate(config, "configured"), "saved", identity, config.adapter)
    lab.leases[C] = MB
    sent = []
    transport = SimpleNamespace(
        open=lambda: sent.append("open"), close=lambda: None, query=sent.append, write=sent.append
    )
    monkeypatch.setattr("lab_control.application.runtime.transport_for", lambda *_: transport)
    candidate = DiscoveryCandidate(
        config if explicit else ConnectionConfig(config.resource), "lan", safe_scpi=True
    )
    with pytest.raises(DeviceError) as err:
        ApplicationRuntime.probe(app, candidate)
    assert err.value.code == "identity_conflict" and not sent


@pytest.mark.parametrize("claimed", [False, True])
def test_fixed_primary_does_not_move_and_still_verifies_identity(lab, claimed):
    lab.app.inventory.records[lab.key]["primaryResourceExplicit"] = True
    move(lab)
    if not claimed:
        lab.leases.clear()
    with pytest.raises(DeviceError) as err:
        lab.app.connect(lab.key).result(3)
    assert err.value.code == "identity_conflict"
    assert lab.opens == ([] if claimed else [A])
    assert not lab.setups and not lab.starts


def test_disabled_lan_never_roams_and_checks_original_peer(lab):
    app = lab.app
    app.network_recovery.dhcp.settings = lan.LanDiscoverySettings(enabled=False)
    lab.leases.clear()
    app.connect(lab.key).result(3)
    move(lab)
    with pytest.raises(DeviceError) as err:
        app.sessions.reconnect(lab.key, allow_connected=True).result(3)
    assert err.value.code == "identity_conflict" and lab.opens == [A]


@pytest.mark.parametrize("historical", [True, False])
def test_only_reconciled_historical_conflict_can_wake_a_blocked_open(lab, historical):
    app, key = lab.app, lab.key
    record = app.inventory.records[key]
    if historical:
        record["identityConflict"] = {"reason": "same_identity_at_multiple_network_hosts", "hosts": [A, B]}
    else:
        lab.units[A] = replace(lab.ident, serial="WRONG")
    with pytest.raises(DeviceError) as err:
        app.connections.request(key).result(3)
    assert err.value.code == "identity_conflict" and app.connections.snapshots()[key]["phase"] == "blocked"
    assert not lab.starts
    move(lab)
    config = replace(lab.cfg, resource=f"TCPIP0::{B}::inst0::INSTR")
    candidate = DiscoveryCandidate(
        config, "dhcp_leases", {"expectedIdentityKey": lab.ident.key, "dhcpMac": MA}
    )
    record.pop("identityConflict", None)
    record["discoveryState"] = "identified"
    app.inventory.merge(candidate, "verified", lab.ident, config.adapter, reason="identified")
    app.connections.discovered(
        {
            "state": "complete",
            "id": "verified",
            "items": [{"device_id": key, "reason": "identified", "resource": config.resource}],
        }
    )
    if historical:
        eventually(lambda: app.connections.snapshots()[key]["phase"] == "online")
        assert lab.opens == [B] and lab.starts == [(key, {})]
    else:
        assert app.connections.snapshots()[key]["phase"] == "blocked"
        assert lab.opens == [A] and not lab.starts


def test_reassigned_old_ip_cannot_be_released_without_a_confirmed_close(lab):
    app, key = lab.app, lab.key
    app.connect(key).result(3)
    session = app.sessions.sessions[key]
    original = session.adapter.close

    def failed_close():
        raise DeviceError("busy", "disconnected")

    session.adapter.close_local = failed_close
    move(lab)
    with pytest.raises(DeviceError) as err:
        app.sessions.reconnect(key, allow_connected=True).result(3)
    assert err.value.code == "disconnected"
    assert app.leases.owner(lab.cfg.resource) == key and not session.detached_host
    assert lab.opens == [A]
    session.adapter.close_local = original
    app.sessions.reconnect(key).result(3)
    assert lab.opens == [A, B] and not app.leases.owner(lab.cfg.resource)


def test_visa_ipv6_locks_do_not_truncate_scope():
    first = "TCPIP0::[fe80::30%7]::inst0::INSTR"
    second = "TCPIP0::[fe80::31%7]::inst0::INSTR"
    locks = ResourceLeases()
    locks.acquire("first", (first,))
    assert not locks.conflicts((second,))
    assert locks.conflicts(("moku://[fe80::30%7]",)) == {"first"}
