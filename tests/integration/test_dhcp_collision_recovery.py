"""Replays of address overlap, retirement and recovery. No instrument or network access."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from lab_control.application.leases import ResourceLeases
from lab_control.application.sessions import SessionManager
from lab_control.discovery.addresses import conflict_hosts, identity_conflict_message, verified_connection
from lab_control.discovery.changes import DiscoveryChanges, Observations
from lab_control.discovery.dhcp import DhcpLease, DhcpLeaseDiscoveryProvider
from lab_control.discovery.inventory import Inventory
from lab_control.discovery.lan import LanDiscoverySettings
from lab_control.discovery.service import DiscoveryService
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig, network_host
from lab_control.domain.instruments import DeviceError, DeviceIdentity
from lab_control.storage.repository import Repository

MAC = "02:00:00:00:01:02"
OTHER = "02:00:00:00:02:03"
ADAPTER = "ceyear.4959e"
ID = DeviceIdentity("Ceyear Technologies", "4959E", "FIXTURE-01", "2")
OLD, NEW = "192.0.2.57", "192.0.2.58"


def entry(host, *, lease=False, mac=MAC, serial=ID.serial):
    cfg = ConnectionConfig(
        f"TCPIP0::{host}::inst0::INSTR", ADAPTER, expected_serial=serial, timeout=7, limits={"test": 1.0}
    )
    return DiscoveryCandidate(
        cfg,
        "dhcp_leases" if lease else "lan",
        {"expectedIdentityKey": ID.key, "dhcpMac": mac} if lease else {},
        safe_scpi=True,
    )


@pytest.fixture
def rig(tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    inventory = Inventory(repo)
    leases = ResourceLeases()
    sessions = SessionManager(leases, repo, lambda _: pytest.fail("no instrument setup"))
    for i, host in enumerate(("198.51.100.1", "192.0.2.24", OLD)):
        device = inventory.merge(entry(host), str(i), ID, ADAPTER, reason="identified")
    device["dhcpBinding"] = {"mac": MAC, "identityKey": ID.key}
    device["slots"] = {"general": "spectrum_analyzer:1"}
    repo.save(device)
    observed = {OLD: "", NEW: MAC}
    dhcp_leases = [DhcpLease(MAC, NEW)]
    monkeypatch.setattr("lab_control.discovery.dhcp.local_dhcp_leases", lambda: tuple(dhcp_leases))
    monkeypatch.setattr(
        "lab_control.discovery.lan.conflict_peer_macs", lambda hosts: {h: observed[h] for h in hosts}
    )
    provider = DhcpLeaseDiscoveryProvider(
        inventory, LanDiscoverySettings(enabled=True, networks=("192.0.2.0/24",))
    )
    lan = Observations("lan", (entry(OLD),))
    calls = []

    def probe(candidate):
        calls.append(network_host(candidate.config.resource))
        return ID, ADAPTER

    discovery = DiscoveryService((provider, lan), sessions, leases, inventory, probe)
    app = SimpleNamespace(discovery=discovery, inventory=inventory, sessions=sessions, repository=repo)
    watch = DiscoveryChanges(app)
    discovery.on_enumeration = watch.observed
    yield SimpleNamespace(
        **vars(app), calls=calls, lan=lan, device=device, watch=watch, peers=observed, dhcp_leases=dhcp_leases
    )
    discovery.close()
    sessions.close()
    repo.close()


def collision(rig):
    report = rig.discovery.scan().result(5)
    rig.watch.resolved(report)
    assert sorted(rig.calls) == [OLD, NEW]
    assert all(i.get("identityRecheckPending") for i in report["items"])
    assert conflict_hosts(rig.device) == {OLD, NEW}
    assert "198.51.100" not in identity_conflict_message(rig.device)
    with pytest.raises(DeviceError, match="身份冲突"):
        verified_connection(rig.device)
    rig.calls.clear()


def test_removal_alone_rechecks_stable_lease_and_preserves_asset(rig):
    collision(rig)
    # Exhausted retry timers must not prevent a fresh check on departure.
    rig.watch.retry_hosts.clear()
    rig.lan.items = ()
    rig.watch.poll()
    assert rig.calls == [NEW]
    assert not rig.device.get("identityConflict")
    cfg = verified_connection(rig.device)
    assert network_host(cfg.resource) == NEW and cfg.expected_serial == ID.serial
    assert cfg.timeout == 7 and cfg.limits == {"test": 1.0}
    assert rig.inventory.by_resource(entry(OLD).config.resource) is None
    assert len(rig.inventory.all()) == 1
    assert Inventory(rig.repository).by_id(rig.device["id"])["slots"] == rig.device["slots"]
    rig.watch.poll()
    assert rig.calls == [NEW]


@pytest.mark.parametrize(
    "condition", ["no_lease", "same_mac", "unknown_mac", "wrong_mac", "no_reply", "fixed"]
)
def test_no_unsafe_reconciliation_after_overlap(rig, condition):
    collision(rig)
    rig.lan.items = (entry(NEW),)
    if condition == "no_lease":
        rig.dhcp_leases.clear()
    if condition == "same_mac":
        rig.peers[OLD] = MAC
    if condition == "unknown_mac":
        rig.peers[OLD] = None
    if condition == "wrong_mac":
        rig.peers[NEW] = OTHER
    if condition == "no_reply":

        def fail(_):
            raise DeviceError("offline", "connection_failed")

        rig.discovery.probe = fail
    if condition == "fixed":
        rig.device["primaryResourceExplicit"] = True
    rig.discovery.scan().result(5)
    assert rig.device["identityConflict"]
    with pytest.raises(DeviceError):
        verified_connection(rig.device)


def test_pending_recheck_is_bounded_and_legacy_conflict_uses_original_scan_only(rig):
    collision(rig)
    del rig.device["identityConflict"]["hosts"]
    assert conflict_hosts(rig.device) == {OLD, NEW}
    for i in range(3):
        assert NEW in rig.watch.retry_hosts
        rig.watch.retry_hosts = {h: (i, 0) for h in rig.watch.retry_hosts}
        rig.watch.poll()
    assert not rig.watch.retry_hosts and rig.device.get("identityConflict")
    n = len(rig.calls)
    rig.watch.poll()
    assert len(rig.calls) == n


def test_bound_device_cannot_follow_unrelated_mac_or_lan_hint(rig):
    rig.inventory.merge(entry(NEW), "unbound", ID, ADAPTER, reason="identified")
    assert network_host(rig.device["config"]["resource"]) == OLD
    rig.inventory.merge(entry(NEW, lease=True, mac=OTHER), "bad", ID, ADAPTER, reason="identified")
    assert rig.device["dhcpBinding"]["mac"] == MAC
    assert rig.device["identityConflict"]["reason"] == "lease_mac_mismatch"
    with pytest.raises(DeviceError):
        verified_connection(rig.device)


@pytest.mark.parametrize("session", [True, False])
def test_reused_endpoint_updates_both_owners_in_one_transaction(rig, monkeypatch, session):
    other = DeviceIdentity(ID.manufacturer, ID.model, "OTHER", "2")
    peer = rig.inventory.merge(entry(NEW, serial=other.serial), "other", other, ADAPTER, reason="identified")
    original = deepcopy(rig.inventory.records)

    def change():
        return rig.inventory.merge(
            entry(NEW, lease=True),
            "move",
            ID,
            ADAPTER,
            reason="identified",
            session_device_id=rig.device["id"] if session else "",
        )

    def failed(*args, **kwargs):
        raise OSError("simulated disk full")

    with monkeypatch.context() as m:
        m.setattr(rig.repository, "save_many", failed)
        with pytest.raises(OSError):
            change()
    assert rig.inventory.records == original
    assert rig.inventory.by_resource(entry(NEW).config.resource)["id"] == peer["id"]
    moved = change()
    assert moved["id"] == rig.device["id"] and moved["identityKey"] == ID.key
    assert peer["identityKey"] == other.key
    assert peer["candidates"][entry(NEW).config.resource]["retired"]
    assert Inventory(rig.repository).by_resource(entry(NEW).config.resource)["id"] == moved["id"]


def test_failed_merge_does_not_delete_pending_candidate(rig, monkeypatch):
    rig.inventory.merge(entry(NEW, lease=True), "move", reason="pending_probe")
    before = deepcopy(rig.inventory.records)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(rig.repository, "save_many", fail)
    with pytest.raises(OSError):
        rig.inventory.merge(entry(NEW, lease=True), "move", ID, ADAPTER, reason="identified")
    assert before == rig.inventory.records
    assert len(rig.repository.records()) == 2


def test_verified_move_preserves_customized_placeholder_without_inheriting_it(rig):
    pending = rig.inventory.merge(entry(NEW, serial="OLD"), "pending", reason="pending_probe")
    rig.inventory.edit(pending["id"], display_name="Other asset", slot="power_meter:1")
    before = deepcopy(rig.device)
    moved = rig.inventory.merge(entry(NEW, lease=True), "move", ID, ADAPTER, reason="identified")
    assert moved["id"] == before["id"]
    assert moved["displayName"] == before["displayName"] and moved["slots"] == before["slots"]
    inventory = Inventory(rig.repository)
    prior = inventory.by_id(pending["id"])
    assert prior["displayName"] == "Other asset" and prior["slots"] == {"general": "power_meter:1"}
    assert prior["candidates"][entry(NEW).config.resource]["retired"]
    assert inventory.by_resource(entry(NEW).config.resource)["id"] == before["id"]


def test_second_protocol_on_one_ip_does_not_hide_original_collision(rig):
    collision(rig)
    del rig.device["identityConflict"]["hosts"]
    rig.device["candidates"][f"tcp://{OLD}:5025"] = {
        "verifiedScanRunId": "later",
        "verifiedIdentityKey": ID.key,
    }
    assert conflict_hosts(rig.device) == {OLD, NEW}


def test_lease_changes_while_reading_identity_cannot_publish_new_address(rig):
    rig.lan.items = ()

    def stale_reply(_):
        rig.dhcp_leases[:] = [DhcpLease(OTHER, NEW)]
        return ID, ADAPTER

    rig.discovery.probe = stale_reply
    report = rig.discovery.scan().result(5)
    assert report["items"][0]["errorCode"] == "connection_failed"
    assert network_host(rig.device["config"]["resource"]) == OLD
    assert rig.device["dhcpBinding"]["mac"] == MAC


def test_lease_withdrawal_during_peer_check_cannot_clear_conflict(rig, monkeypatch):
    collision(rig)
    rig.lan.items = ()

    def stale_peers(hosts):
        rig.dhcp_leases.clear()
        return {host: rig.peers[host] for host in hosts}

    monkeypatch.setattr("lab_control.discovery.lan.conflict_peer_macs", stale_peers)
    rig.discovery.scan().result(5)
    assert "DHCP" in rig.device["identityConflict"]["recheckDetail"]
    with pytest.raises(DeviceError):
        verified_connection(rig.device)
