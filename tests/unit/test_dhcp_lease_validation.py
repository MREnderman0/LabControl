"""Synthetic DHCP evidence only. Tests must not touch NICs, instrument handles or saved assets."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from lab_control.discovery import dhcp, lan
from lab_control.discovery.dhcp import DhcpLease, DhcpLeaseDiscoveryProvider, stale_lease_target
from lab_control.discovery.lan import LanDiscoverySettings
from lab_control.discovery.lxi import EndpointIdentity, enrich_candidates
from lab_control.discovery.providers import ConfiguredDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceIdentity

MAC = "02:00:00:00:00:0A"
OLD = "192.0.2.7"
NEW = "192.0.2.9"
SETTINGS = LanDiscoverySettings(enabled=True, networks=("192.0.2.0/24",))


def asset(
    resource=f"TCPIP0::{OLD}::inst0::INSTR",
    adapter="ceyear.4959e",
    transport="visa",
    serial="TEST-1",
    mac=MAC,
):
    config = ConnectionConfig(
        resource,
        adapter,
        transport,
        timeout=6,
        expected_serial=serial,
        aliases=("old",),
        limits={"max": 10},
        options=("saved",),
        terminator="\r\n",
        source_address="192.0.2.1" if transport == "tcp" else "",
    )
    identity = DeviceIdentity("Fixture", adapter, serial)
    record = dict(
        id=serial,
        config=asdict(config),
        identityKey=identity.key,
        identity=asdict(identity),
        adapterId=adapter,
        candidates={resource: {"verifiedIdentityKey": identity.key}},
    )
    if mac:
        record["dhcpBinding"] = {"identityKey": identity.key, "mac": mac}
    return record


def provider(monkeypatch, records, *, leases=(DhcpLease(MAC, NEW),), settings=SETTINGS):
    monkeypatch.setattr(dhcp, "local_dhcp_leases", lambda: leases)
    return DhcpLeaseDiscoveryProvider(SimpleNamespace(all=lambda: records), settings, include_hints=True)


@pytest.mark.parametrize(
    "address", ["192.0.2.0", "192.0.2.255", "127.0.0.1", "198.51.100.9", "255.255.255.255", "garbled"]
)
def test_invalid_scope_never_yields_an_unrestricted_hint(monkeypatch, address):
    record = asset()
    source = provider(monkeypatch, [record], leases=(DhcpLease(MAC, address),))
    assert not source.enumerate()
    assert source.bound_candidate(record, check_scope=False) is None


@pytest.mark.parametrize(
    "peer", [DhcpLease("02:00:00:00:00:0B", NEW), DhcpLease(MAC.lower(), OLD), DhcpLease(MAC, "198.51.100.5")]
)
def test_rejects_ambiguous_sources_before_filtering_the_ethernet_subnet(monkeypatch, peer):
    record = asset()
    source = provider(monkeypatch, [record], leases=(DhcpLease(MAC, NEW), peer))
    assert source.enumerate() == ()
    assert source.bound_candidate(record) is None


def test_active_ambiguous_claim_blocks_credentials_but_is_not_a_probe_target(tmp_path, monkeypatch):
    path = tmp_path / "server.ini"
    issued = datetime.now() - timedelta(minutes=2)
    rows = [
        (MAC, NEW, issued),
        ("02:00:00:00:00:0B", NEW, issued),
        ("02:00:00:00:00:0C", OLD, issued - timedelta(hours=5)),
    ]
    content = ["[DHCP]", "Lease_NumLeases=3", "Lease (minutes)=60"]
    for i, (mac, ip, started) in enumerate(rows):
        content.extend(
            [
                f"Lease_{i}_MAC={mac}",
                f"Lease_{i}_IP={ip}",
                f"Lease_{i}_LeaseStartTime={started:%m/%d/%Y/%H:%M:%S}",
            ]
        )
    path.write_text("\n".join(content), encoding="utf-8-sig")
    monkeypatch.setattr(dhcp, "tftpd_config_path", lambda: path)
    assert not dhcp.local_dhcp_leases()
    assert dhcp.has_lease_claim(NEW)
    assert not dhcp.has_lease_claim(OLD)


@pytest.mark.parametrize(
    "condition",
    [
        "wrong_key",
        "wrong_serial",
        "wrong_adapter",
        "weak_identity",
        "missing_serial",
        "disabled",
        "pinned",
        "unknown_model",
    ],
)
def test_bound_asset_cannot_fall_through_to_unverified_first_binding_or_hint(monkeypatch, condition):
    record = asset()
    if condition == "wrong_key":
        record["dhcpBinding"]["identityKey"] = "mismatch"
    elif condition == "wrong_serial":
        record["config"]["expected_serial"] = "mismatch"
    elif condition == "wrong_adapter":
        record["adapterId"] = "rigol.dho924"
    elif condition == "weak_identity":
        record["identity"]["confidence"] = "model_only"
    elif condition == "missing_serial":
        record["identity"]["serial"] = ""
    elif condition == "pinned":
        record["primaryResourceExplicit"] = True
    elif condition == "unknown_model":
        record["adapterId"] = record["config"]["adapter"] = "offline.unavailable"
    source = provider(
        monkeypatch,
        [record],
        leases=(DhcpLease(MAC, OLD),),
        settings=LanDiscoverySettings() if condition == "disabled" else SETTINGS,
    )
    assert source.enumerate() == ()
    assert source.bound_candidate(record, check_scope=False) is None


def test_bound_owner_wins_over_unbound_previous_occupant_but_never_other_claim(monkeypatch):
    previous = asset(f"TCPIP0::{NEW}::inst0::INSTR", serial="PREVIOUS", mac=None)
    moving = asset()
    records = [previous, moving]
    source = provider(monkeypatch, records)
    (candidate,) = source.enumerate()
    assert candidate.descriptor["expectedIdentityKey"] == moving["identityKey"]
    assert source.bound_candidate(moving) == candidate
    previous["dhcpBinding"] = {"mac": MAC.lower(), "identityKey": previous["identityKey"]}
    assert source.enumerate() == ()
    assert source.bound_candidate(moving) is None
    previous.pop("dhcpBinding")
    records.append(asset(f"TCPIP0::{NEW}::5555::SOCKET", serial="ANOTHER", mac=None))
    records.remove(moving)
    assert source.enumerate() == ()


def test_checked_candidate_uses_current_interface_snapshot_without_new_windows_calls(monkeypatch):
    record = asset()
    source = provider(monkeypatch, [record], settings=LanDiscoverySettings(enabled=True, auto_ethernet=True))
    monkeypatch.setattr(lan, "_physical_ipv4_rows", lambda: pytest.fail("unexpected NIC query"))
    assert source.bound_candidate(record, check_scope=False)
    assert not source.bound_candidate(record, physical_rows=())
    assert not source.bound_candidate(record, physical_rows=(("198.51.100.1", 24),))
    assert not source.bound_candidate(record, physical_rows=((NEW, 24),))
    assert source.bound_candidate(record, physical_rows=(("192.0.2.1", 24),))
    assert not lan.conflict_peer_macs({NEW}, physical_rows=())


@pytest.mark.parametrize(
    "template,adapter,transport",
    [
        ("TCPIP2::{}::hislip1::INSTR", "ceyear.4959e", "visa"),
        ("TCPIP0::{}", "ceyear.4959e", "visa"),
        ("TCPIP::{}::inst0", "ceyear.4959e", "visa"),
        ("TCPIP0::{}::5999::SOCKET", "rigol.dho924", "visa"),
        ("TCPIP0::{}::5999::SOCKET", "rigol.dho924", "tcp"),
        ("tcp://{}:5678", "siglent.sps5000x", "tcp"),
        ("vicp://{}:1861", "lecroy.8254m", "vicp"),
        ("moku://{}", "liquid.moku_pro", "moku"),
        ("kplusk://{}:13001", "kplusk.fxe", "kplusk"),
    ],
)
def test_new_lease_changes_only_host_and_does_not_inherit_control_settings(
    monkeypatch, template, adapter, transport
):
    record = asset(template.format(OLD), adapter, transport, serial="1234")
    source = provider(monkeypatch, [record])
    (candidate,) = source.enumerate()
    config = candidate.config
    assert config.resource == template.format(NEW)
    assert config.transport == transport and config.timeout == 6
    assert not config.aliases and not config.limits and not config.options
    assert config.source_address == record["config"]["source_address"]
    assert candidate.descriptor["expectedIdentityKey"] == record["identityKey"]
    assert candidate.descriptor["dhcpMac"] == MAC
    if transport in ("moku", "kplusk"):
        assert not candidate.safe_scpi and config.adapter == adapter
        assert config.expected_serial == ("1234" if transport == "moku" else "")
    else:
        assert not config.expected_serial and not config.adapter and config.terminator == "\r\n"

    def lookup(host):
        assert host == NEW and transport in ("visa", "tcp")
        return EndpointIdentity(DeviceIdentity(**record["identity"]), adapter, 12345, "")

    (enriched,) = enrich_candidates((candidate,), lookup)
    assert enriched.config.resource == template.format(NEW)
    assert enriched.config.transport == transport
    assert enriched.config.source_address == config.source_address


@pytest.mark.parametrize(
    "resource,adapter,transport",
    [
        (f"tcp://{OLD}:10001", "ceyear.6362d", "tcp"),
        (f"tcp://{OLD}:502", "pangu.kt616r", "tcp"),
        (f"tcp://{OLD}:1980", "microchip.53100a", "tserve"),
        ("moku://[fe80::1234%4]", "liquid.moku_pro", "moku"),
        (f"TCPIP0::{OLD}::70000::SOCKET", "rigol.dho924", "visa"),
    ],
)
def test_native_auth_endpoint_no_instrument_serial_or_bad_resource_is_not_migrated(
    monkeypatch, resource, adapter, transport
):
    record = asset(resource, adapter, transport)
    source = provider(monkeypatch, [record])
    assert source.bound_candidate(record) is None and not source.enumerate()


def test_saved_startup_and_static_alias_cannot_bypass_native_lease(monkeypatch):
    record = asset(OLD, "kplusk.fxe", "kplusk")
    fixture = provider(monkeypatch, [record])
    config = ConnectionConfig(f"TCPIP0::{OLD}::10001::SOCKET", "kplusk.fxe")
    assert not stale_lease_target(config, [])
    assert stale_lease_target(config, [record])
    assert not ConfiguredDiscoveryProvider((config,), fixture.inventory).enumerate()
    alternate = ConnectionConfig(
        "USB0::fixture::INSTR", "kplusk.fxe", expected_serial=record["identity"]["serial"]
    )
    (independent,) = ConfiguredDiscoveryProvider((config, alternate), fixture.inventory).enumerate()
    assert independent.config == alternate
    assert not stale_lease_target(replace(config, adapter="ceyear.6362d"), [record])
    assert not stale_lease_target(replace(config, expected_serial="OTHER"), [record])
    record["primaryResourceExplicit"] = True
    assert not stale_lease_target(config, [record])
    assert ConfiguredDiscoveryProvider((config,), fixture.inventory).enumerate()


def test_lxi_metadata_cannot_trigger_authentication_or_rename_native_transport():
    host = ConnectionConfig(f"TCPIP0::{NEW}::inst0::INSTR")
    hint = DiscoveryCandidate(host, "lease_hint", {"dhcpMac": MAC})
    lan_item = replace(hint, source="lan", safe_scpi=True)
    answer = EndpointIdentity(DeviceIdentity("Ceyear", "6362D", "OTHER"), "ceyear.6362d", 10001, "")
    (failure,) = enrich_candidates((hint, lan_item), lambda _: answer)
    assert failure.error_code == "identity_conflict"
    explicit = DiscoveryCandidate(replace(host, adapter="ceyear.6362d"), "static_addresses")
    assert enrich_candidates((explicit,), lambda _: answer) == [explicit]
    native = EndpointIdentity(DeviceIdentity("K+K", "FXE2", "TEST"), "kplusk.fxe", 10001, "")
    assert not enrich_candidates((hint,), lambda _: native)
