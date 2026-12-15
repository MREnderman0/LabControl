"""Read local DHCP leases as address hints for already verified LAN assets."""

from __future__ import annotations

import configparser
import ipaddress
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lab_control.discovery.inventory import Inventory

from lab_control.discovery.addresses import can_recheck_network_conflict
from lab_control.discovery.lan import LanDiscoverySettings, discovery_networks
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import (
    ConnectionConfig,
    canonical_resource,
    network_host,
    replace_network_host,
)
from lab_control.domain.instruments import DeviceError, DeviceIdentity, ValidationError


@dataclass(frozen=True)
class DhcpLease:
    mac: str
    address: str


def normalize_mac(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9a-f]{12}|[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2})", value.strip(), re.I
    ):
        raise ValueError("Invalid DHCP hardware address")
    raw = bytes.fromhex(value.replace(":", "").replace("-", "").strip())
    if raw[0] & 1 or not any(raw):
        raise ValueError("DHCP hardware address must be unicast")
    return raw.hex(":").upper()


def tftpd_config_path() -> Path | None:
    """Resolve the installed service configuration without starting or changing it."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\Tftpd32_svc"
        ) as key:
            try:
                environment = winreg.QueryValueEx(key, "Environment")[0]
            except FileNotFoundError:
                environment = []
            for item in environment if isinstance(environment, list) else [environment]:
                name, separator, value = item.partition("=")
                if separator and name.upper() == "TFTP_INI":
                    path = Path(os.path.expandvars(value.strip('"')))
                    if not path.is_absolute():
                        raise DeviceError("DHCP service INI path is not absolute", "configuration_invalid")
                    return path
            command = winreg.QueryValueEx(key, "ImagePath")[0]
    except FileNotFoundError:
        return None
    match = re.match(r'^\s*"([^"]+\.exe)"|^\s*(.+?\.exe)(?:\s|$)', command, re.I)
    if not match:
        raise DeviceError("Cannot resolve the DHCP service executable", "configuration_invalid")
    executable = Path(os.path.expandvars(match[1] or match[2]))
    if not executable.is_absolute():
        raise DeviceError("DHCP service executable is not absolute", "configuration_invalid")
    return executable.with_name("tftpd32.ini")


def read_tftpd_leases(path: Path, *, now: datetime | None = None) -> tuple[DhcpLease, ...]:
    """Ignore offers, expired/ambiguous entries and invalid leases; never infer presence."""
    return _unique_leases(_active_tftpd_leases(path, now=now))


def _active_tftpd_leases(path: Path, *, now: datetime | None = None) -> tuple[DhcpLease, ...]:
    if path.stat().st_size > 1024 * 1024:
        raise DeviceError("DHCP lease file exceeds the read limit", "configuration_invalid")
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(path.read_text(encoding="utf-8-sig"))
    if not parser.has_section("DHCP"):
        return ()
    section = parser["DHCP"]
    count = section.getint("Lease_NumLeases", fallback=0)
    minutes = section.getint("Lease (minutes)", fallback=0)
    if not 0 <= count <= 4096 or not 0 < minutes <= 525600:
        raise DeviceError("Invalid DHCP lease count or lifetime", "configuration_invalid")
    current = now or datetime.now()
    if current.tzinfo is not None:
        current = current.astimezone().replace(tzinfo=None)
    leases = []
    for index in range(count):
        prefix = f"Lease_{index}_"
        try:
            address = ipaddress.IPv4Address(section[prefix + "IP"])
            started = datetime.strptime(section[prefix + "LeaseStartTime"], "%m/%d/%Y/%H:%M:%S")
        except (KeyError, ValueError):
            continue
        if timedelta(0) <= current - started < timedelta(minutes=minutes):
            # An unreadable MAC cannot own a binding, but this address may
            # still be assigned and must not receive a saved login.
            leases.append(DhcpLease(section.get(prefix + "MAC", ""), str(address)))
    return tuple(leases)


def has_lease_claim(host: str) -> bool:
    """Even ambiguous claims disqualify an address from endpoint-specific authentication."""
    path = tftpd_config_path()
    return path is not None and any(lease.address == host for lease in _active_tftpd_leases(path))


def local_dhcp_leases() -> tuple[DhcpLease, ...]:
    path = tftpd_config_path()
    return read_tftpd_leases(path) if path is not None else ()


def still_leased(mac: str, host: str) -> bool:
    """Revalidate the observation after instrument/peer I/O, outside inventory locks."""
    try:
        return DhcpLease(normalize_mac(mac), host) in _unique_leases(local_dhcp_leases())
    except (DeviceError, OSError, ValueError, configparser.Error):
        return False


def _unique_leases(leases: Iterable[DhcpLease]) -> tuple[DhcpLease, ...]:
    """Only an unambiguous, unicast MAC ↔ address pair is a candidate."""
    valid = []
    address_counts: Counter[str] = Counter()
    for lease in leases:
        try:
            address = ipaddress.IPv4Address(lease.address)
            address_counts[str(address)] += 1
            mac = normalize_mac(lease.mac)
        except (TypeError, ValueError):
            continue
        if (
            address.packed[0] == 0
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
        ):
            continue
        valid.append(DhcpLease(mac, str(address)))
    mac_counts = Counter(lease.mac for lease in valid)
    return tuple(lease for lease in valid if mac_counts[lease.mac] == address_counts[lease.address] == 1)


def _binding_mac(record: dict) -> str:
    try:
        return normalize_mac(record["dhcpBinding"]["mac"])
    except (KeyError, ValueError, TypeError):
        return ""


def stale_lease_target(config: ConnectionConfig, records: Iterable[dict]) -> bool:
    """Prevent a saved probe from bypassing a verified lease, even if that lease is unavailable.

    A saved, unverified address for another asset must remain available for first
    registration. A model-owned native protocol may have been saved in VISA syntax.
    """
    from lab_control.instruments.registry import DEVICE_DEFINITIONS

    host = network_host(config.resource)
    if not host:
        return False
    endpoint = canonical_resource(config.resource)
    for row in records:
        binding = row.get("dhcpBinding") or {}
        key = row.get("identityKey")
        if (
            not key
            or not isinstance(binding, dict)
            or binding.get("identityKey") != key
            or not _binding_mac(row)
            or row.get("primaryResourceExplicit")
            or (config.adapter and row.get("adapterId") != config.adapter)
        ):
            continue
        serial = (row.get("identity") or {}).get("serial")
        if config.expected_serial and config.expected_serial != serial:
            continue
        definition = DEVICE_DEFINITIONS.get(row.get("adapterId", ""))
        if definition and not definition.supports_network_relocation:
            continue
        if config.adapter and config.expected_serial:
            return True
        native = definition is not None and definition.discovery_lan_config is not None
        for address, entry in row.get("candidates", {}).items():
            if entry.get("verifiedIdentityKey") != key:
                continue
            if canonical_resource(address) == endpoint or (native and network_host(address) == host):
                return True
    return False


def _valid_profile(record: dict) -> ConnectionConfig | None:
    """A cached serial, model-only observation or stale binding is not a verified identity."""
    from lab_control.instruments.registry import DEVICE_DEFINITIONS

    try:
        identity = DeviceIdentity(**record["identity"])
        config = ConnectionConfig(**record["config"])
        key = identity.key
        if (
            not key
            or not identity.manufacturer.strip()
            or not identity.model.strip()
            or identity.confidence not in {"exact", "protocol", "device_reported"}
            or key != record.get("identityKey")
            or config.adapter not in DEVICE_DEFINITIONS
            or record.get("adapterId", config.adapter) != config.adapter
            or config.expected_serial not in ("", identity.serial)
            or not network_host(config.resource)
            or record.get("primaryResourceExplicit")
            or (
                (record.get("identityConflict") or record.get("discoveryState") == "conflict")
                and not can_recheck_network_conflict(record)
            )
        ):
            return None
        return config
    except (KeyError, AttributeError, TypeError, ValueError, ValidationError):
        return None


def _probe_config(config: ConnectionConfig, address: str) -> ConnectionConfig | None:
    """Reuse only the verified protocol, endpoint shape and transport framing."""
    from lab_control.instruments.registry import DEVICE_DEFINITIONS

    definition = DEVICE_DEFINITIONS[config.adapter]
    transport = config.transport
    if definition.supported_transports and transport not in definition.supported_transports:
        return None
    if not definition.supports_network_relocation:
        # Never guess a protocol or migrate authentication from an earlier endpoint.
        return None
    if definition.discovery_lan_config:
        return definition.discovery_lan_config(
            ConnectionConfig(config.resource, config.adapter, transport, timeout=config.timeout), address
        )
    resource = replace_network_host(config.resource, address)
    if transport == "moku" and config.expected_serial and definition.readonly_probe:
        if not resource.lower().startswith("moku://") or ":" in network_host(config.resource):
            return None
        return ConnectionConfig(
            resource,
            config.adapter,
            transport,
            timeout=config.timeout,
            expected_serial=config.expected_serial,
        )
    socket = re.fullmatch(r"TCPIP\d*::[^:]+::([0-9]{1,5})::SOCKET", resource, re.I)
    valid_socket = socket and 0 < int(socket[1]) <= 65535
    if transport == "visa":
        # VISA's default device is inst0 and its default resource class is INSTR.
        if not valid_socket and not re.fullmatch(
            r"TCPIP\d*::[^:]+(?:(?:::[^:\s]+)?::INSTR|::(?:inst|hislip)\d+)?", resource, re.I
        ):
            return None
    elif transport == "tcp":
        if not valid_socket and not resource.lower().startswith("tcp://"):
            return None
    elif transport == "vicp":
        if not resource.lower().startswith("vicp://"):
            return None
    else:
        return None
    return ConnectionConfig(
        resource,
        transport=transport,
        timeout=config.timeout,
        terminator=config.terminator,
        source_address=config.source_address,
    )


class DhcpLeaseDiscoveryProvider:
    """Hints are never proof of presence. The scanner must read the identity again."""

    name = "dhcp_leases"

    def __init__(self, inventory: Inventory, settings: LanDiscoverySettings, *, include_hints: bool = False):
        self.include_hints = include_hints
        self.inventory, self.settings = inventory, settings

    def bound_candidate(
        self,
        record: dict,
        *,
        check_scope: bool = True,
        physical_rows: tuple[tuple[str, int], ...] | None = None,
    ) -> DiscoveryCandidate | None:
        """Resolve the current binding only. An unchecked interface can only reserve a target.

        Re-resolve with check_scope=True in the worker before any instrument I/O.
        """
        if not record.get("identityKey") or not _binding_mac(record):
            return None
        candidates = self._enumerate(target=record, check_scope=check_scope, physical_rows=physical_rows)
        return candidates[0] if len(candidates) == 1 else None

    def enumerate(self) -> tuple[DiscoveryCandidate, ...]:
        return self._enumerate()

    def _enumerate(
        self,
        *,
        target: dict | None = None,
        check_scope: bool = True,
        physical_rows: tuple[tuple[str, int], ...] | None = None,
    ) -> tuple[DiscoveryCandidate, ...]:
        if not self.settings.enabled:
            return ()
        if check_scope:
            networks, restriction = discovery_networks(self.settings, physical_rows=physical_rows)
            if not networks:
                return ()
        else:
            networks = tuple(ipaddress.IPv4Network(n, strict=False) for n in self.settings.networks)
            restriction = ()

        def allowed(lease):
            ip = ipaddress.IPv4Address(lease.address)
            return (
                (
                    not networks
                    or any(ip in n and ip not in (n.network_address, n.broadcast_address) for n in networks)
                )
                and (not restriction or any(ip in n for n in restriction))
                and not any(local == lease.address for local, _ in physical_rows or ())
            )

        leases = tuple(lease for lease in _unique_leases(local_dhcp_leases()) if allowed(lease))
        if not leases:
            return ()
        records = self.inventory.all()
        owners = Counter(_binding_mac(r) for r in records if r.get("dhcpBinding"))
        identities = Counter(r.get("identityKey") for r in records if r.get("identityKey"))
        by_mac = {lease.mac: lease for lease in leases}
        by_ip = {lease.address: lease for lease in leases}
        reserved = set(owners)
        candidates = []
        for record in records:
            key = record.get("identityKey")
            if target is not None and (
                record.get("id") != target.get("id")
                or key != target.get("identityKey")
                or record.get("dhcpBinding") != target.get("dhcpBinding")
            ):
                continue
            config = _valid_profile(record)
            if config is None or identities[key] != 1:
                continue
            if "dhcpBinding" in record:
                mac = _binding_mac(record)
                if not mac or owners[mac] != 1 or record["dhcpBinding"].get("identityKey") != key:
                    continue
                lease = by_mac.get(mac)
            else:
                # A first association may only use this asset's previously verified primary.
                entry = record.get("candidates", {}).get(config.resource, {})
                if entry.get("verifiedIdentityKey") != key or entry.get("retired"):
                    continue
                lease = by_ip.get(network_host(config.resource))
                if lease is not None and lease.mac in owners:
                    continue
            if lease is None:
                continue
            reserved.add(lease.mac)
            try:
                probe = _probe_config(config, lease.address)
            except (ValueError, ValidationError):
                continue
            if probe is None or network_host(probe.resource) != lease.address:
                continue
            candidates.append(
                DiscoveryCandidate(
                    probe,
                    self.name,
                    {
                        "dhcpMac": lease.mac,
                        "expectedIdentityKey": key,
                        "scope": [str(net) for net in networks],
                    },
                    safe_scpi=probe.transport in {"visa", "tcp", "vicp"},
                )
            )
        # A reused historical IP may be listed under more than one asset. Do not
        # send any of their model-specific queries until ownership is resolved.
        counts = Counter(c.descriptor["dhcpMac"] for c in candidates)
        unique = [c for c in candidates if counts[c.descriptor["dhcpMac"]] == 1]
        if target is None and self.include_hints:
            for lease in leases:
                if lease.mac not in reserved:
                    unique.append(
                        DiscoveryCandidate(
                            ConnectionConfig(f"TCPIP0::{lease.address}::inst0::INSTR"),
                            "lease_hint",
                            {"dhcpMac": lease.mac},
                        )
                    )
        return tuple(unique)
