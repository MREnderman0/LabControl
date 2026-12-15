"""Lease and identity gates shared by initial opens and live LAN recovery."""

from __future__ import annotations

import configparser
import ipaddress
import subprocess
import threading
import time
from dataclasses import replace
from uuid import uuid4

from lab_control.discovery import dhcp, lan
from lab_control.discovery.addresses import identity_conflict_message, verified_connection
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import network_host, replace_network_host
from lab_control.domain.instruments import DeviceError, DeviceIdentity
from lab_control.instruments.registry import DEVICE_DEFINITIONS

_LEASE_ERRORS = (OSError, ValueError, configparser.Error, subprocess.SubprocessError)


def _mac(record):
    binding = record.get("dhcpBinding")
    try:
        if not isinstance(binding, dict) or binding.get("identityKey") != record.get("identityKey"):
            raise ValueError
        return dhcp.normalize_mac(binding["mac"])
    except (KeyError, TypeError, ValueError) as exc:
        raise DeviceError("设备身份与 DHCP 绑定不一致，请重新核验", "identity_conflict") from exc


def guard_handshake(config, record, definition):
    """Do not send an endpoint-specific login to an address now owned by a DHCP client."""
    host = network_host(config.resource)
    if not (host and definition and definition.discovery_identity and definition.fixed_endpoint):
        return
    try:
        leased = dhcp.has_lease_claim(host)
        if not leased and not (record and record.get("dhcpBinding")):
            return
        if record and record.get("dhcpBinding"):
            mac = _mac(record)
            entry = record.get("candidates", {}).get(record["config"]["resource"], {})
            if (
                not entry.get("retired")
                and entry.get("verifiedIdentityKey") == record.get("identityKey")
                and not record.get("identityConflict")
                and record.get("discoveryState") != "conflict"
                and record.get("identityKey")
                and record.get("adapterId") == definition.adapter_id
                and network_host(record["config"]["resource"]) == host
                and (not leased or dhcp.DhcpLease(mac, host) in dhcp.local_dhcp_leases())
                and lan.conflict_peer_macs({host}).get(host) == mac
            ):
                return
    except _LEASE_ERRORS as exc:
        raise DeviceError("无法核实地址归属，已跳过专用握手", "connection_failed") from exc
    raise DeviceError("当前 DHCP 地址未核实归属，已阻止使用原地址的专用握手", "identity_conflict")


class NetworkRecovery:
    def __init__(self, runtime):
        self.runtime = runtime
        self.dhcp = dhcp.DhcpLeaseDiscoveryProvider(runtime.inventory, runtime.lan_settings)
        self._interfaces_lock = threading.Lock()
        self._interfaces: tuple[tuple[str, int], ...] = ()
        self._valid_until = 0.0

    def _physical_rows(self):
        # Concurrent device workers can share one NIC enumeration. Never cache
        # a lease, an ARP reply or an instrument identity between attempts.
        with self._interfaces_lock:
            if time.monotonic() >= self._valid_until:
                self._interfaces = lan._physical_ipv4_rows()
                self._valid_until = time.monotonic() + 1
            return self._interfaces

    def follows(self, record, config):
        definition = DEVICE_DEFINITIONS.get(config.adapter)
        host = network_host(config.resource)
        return bool(
            self.dhcp.settings.enabled
            and host
            and ":" not in host
            and "dhcpBinding" in record
            and not record.get("primaryResourceExplicit")
            and definition
            and definition.supports_network_relocation
        )

    def check_saved_endpoint(self, record, config):
        """A pinned endpoint may be re-opened, never moved to a new DHCP lease."""
        definition = DEVICE_DEFINITIONS.get(config.adapter)
        guard_handshake(config, record, definition)
        host = network_host(config.resource)
        if (
            not host
            or ":" in host
            or not record.get("dhcpBinding")
            or not definition
            or not definition.supports_network_relocation
        ):
            return
        self._check(record, config)
        mac = _mac(record)
        try:
            claimed = dhcp.has_lease_claim(host)
            if claimed and dhcp.DhcpLease(mac, host) not in dhcp.local_dhcp_leases():
                raise DeviceError("固定地址已分配给其他网卡，请重新核验", "identity_conflict")
            if not claimed and record.get("primaryResourceExplicit"):
                return  # A user-selected static endpoint still requires an identity read.
            observed = lan.conflict_peer_macs({host}, physical_rows=self._physical_rows()).get(host)
            if observed != mac:
                raise DeviceError("原地址的网卡归属尚未核实，等待重新连接", "connection_failed")
        except _LEASE_ERRORS as exc:
            raise DeviceError("无法核实原地址的归属，等待重新连接", "connection_failed") from exc

    @staticmethod
    def _check(record, config, identity=None):
        if record.get("identityConflict") or record.get("discoveryState") == "conflict":
            raise DeviceError(identity_conflict_message(record), "identity_conflict")
        key = record.get("identityKey")
        if (
            not key
            or record.get("adapterId") != config.adapter
            or (identity is not None and identity.key != key)
            or DeviceIdentity(**record["identity"]).key != key
            or config.expected_serial not in ("", record["identity"]["serial"])
        ):
            raise DeviceError("会话与已登记的型号或序列号不符，请重新核验", "identity_conflict")

    def _lease(self, record, config, *, check_scope):
        self._check(record, config)
        mac = _mac(record)
        key = record["identityKey"]
        try:
            rows = self._physical_rows() if check_scope else None
            candidate = self.dhcp.bound_candidate(record, check_scope=check_scope, physical_rows=rows)
            if candidate is None:
                raise DeviceError("尚未取得唯一有效的 DHCP 租约，等待重新连接", "connection_failed")
            host = network_host(candidate.config.resource)
            if (
                not host
                or candidate.source != "dhcp_leases"
                or candidate.descriptor.get("expectedIdentityKey") != key
                or candidate.descriptor.get("dhcpMac") != mac
                or candidate.config.adapter not in ("", config.adapter)
            ):
                raise DeviceError("当前租约与已绑定设备不符，请重新扫描", "identity_conflict")
            if rows is not None:
                peers = {host}
                old = network_host(record["config"]["resource"])
                if (
                    old != host
                    and old.replace(".", "").isdigit()
                    and any(
                        ipaddress.ip_address(old) in ipaddress.ip_network(f"{address}/{prefix}", strict=False)
                        and ipaddress.ip_address(host)
                        in ipaddress.ip_network(f"{address}/{prefix}", strict=False)
                        for address, prefix in rows
                    )
                ):
                    peers.add(old)
                macs = lan.conflict_peer_macs(peers, physical_rows=rows)
                if old in peers and old != host and macs.get(old) == mac:
                    raise DeviceError("新旧地址同时响应同一网卡，请扫描核对后重连", "identity_conflict")
                if macs.get(host) != mac:
                    raise DeviceError("当前地址的网卡与 DHCP 绑定未核实，等待重新连接", "connection_failed")
                updated = self.dhcp.bound_candidate(record, check_scope=False)
                if not updated or network_host(updated.config.resource) != host:
                    raise DeviceError("核验期间 DHCP 租约已变化，等待重新连接", "connection_failed")
            return host
        except _LEASE_ERRORS as exc:
            raise DeviceError("暂时无法核实 DHCP 租约，等待重新连接", "connection_failed") from exc
        except DeviceError as exc:
            if exc.code in {"network_unavailable", "configuration_invalid"}:
                raise DeviceError(str(exc), "connection_failed") from exc
            raise

    def initial_config(self, record, current):
        """Only reserve the candidate here. The worker checks NIC and peer before opening."""
        if not self.follows(record, current):
            return verified_connection(record)
        host = self._lease(record, current, check_scope=False)
        return self._at_host(current, host, serial=record["identity"]["serial"])

    @staticmethod
    def _at_host(current, host, *, serial=""):
        changed = network_host(current.resource) != host
        return replace(
            current,
            resource=replace_network_host(current.resource, host) if changed else current.resource,
            aliases=tuple(a for a in current.aliases if not network_host(a) or network_host(a) == host),
            expected_serial=current.expected_serial or serial,
        )

    def admit(self, record, config, identity):
        current = self.runtime.inventory.by_id(record["id"])
        if (
            not current
            or current.get("dhcpBinding") != record.get("dhcpBinding")
            or not self.follows(current, config)
        ):
            raise DeviceError("设备绑定在连接期间发生变化，请重新核验", "identity_conflict")
        self._check(current, config, identity)
        if self._lease(current, config, check_scope=identity is None) != network_host(config.resource):
            raise DeviceError("核验期间 DHCP 租约已变化，等待重新连接", "connection_failed")

    def route(self, session):
        config, identity = session.config, session.identity
        record = self.runtime.inventory.by_id(session.device_id)
        if not record or not identity:
            raise DeviceError("找不到原设备身份，已停止重连", "identity_conflict")
        if record.get("identityConflict") or record.get("discoveryState") == "conflict":
            raise DeviceError(identity_conflict_message(record), "identity_conflict")
        definition = DEVICE_DEFINITIONS.get(config.adapter)
        if not self.follows(record, config):
            self.check_saved_endpoint(record, config)
        session.route_mac = ""
        if getattr(session, "detached_host", "") and not self.follows(record, config):
            raise DeviceError("已释放的旧地址不能重新使用，请重新核验", "identity_conflict")
        if not identity.key:
            if record.get("identityKey") or config.resource != record["config"]["resource"]:
                raise DeviceError("缺少原设备序列号，无法核验换址", "identity_conflict")
            return config
        self._check(record, config, identity)
        if self.follows(record, config):
            session.route_mac = _mac(record)
            return self._at_host(config, self._lease(record, config, check_scope=True))
        if (
            record.get("primaryResourceExplicit")
            or ("dhcpBinding" in record and not self.dhcp.settings.enabled)
            or not definition
            or not definition.supports_network_relocation
        ):
            return config
        saved = verified_connection(record)
        entry = record["candidates"].get(saved.resource, {})
        host = network_host(saved.resource)
        if (
            host
            and host != network_host(config.resource)
            and entry.get("presenceState") == "present"
            and entry.get("verifiedIdentityKey") == identity.key
            and entry.get("verifiedScanRunId")
            and entry.get("verifiedScanRunId") == entry.get("evidenceScanRunId")
        ):
            return self._at_host(config, host)
        return config

    def reassigned(self, session, config):
        """Only release a contended old IP after both new owners are proven by lease and ARP."""
        old = network_host(session.config.resource)
        new = network_host(config.resource)
        if not old or not new or old == new or not session.route_mac:
            return False
        try:
            record = self.runtime.inventory.by_id(session.device_id)
            if not record or not self.follows(record, config) or _mac(record) != session.route_mac:
                return False
            peers = lan.conflict_peer_macs({old, new}, physical_rows=self._physical_rows())
            other = peers.get(old)
            return bool(
                other
                and other != session.route_mac
                and peers.get(new) == session.route_mac
                and dhcp.DhcpLease(other, old) in dhcp.local_dhcp_leases()
                and self._lease(record, config, check_scope=False) == new
            )
        except (*_LEASE_ERRORS, DeviceError):
            return False

    def publish(self, record, config, identity):
        """Commit a live result only to its original asset, never to the prior owner of this IP."""
        self._check(record, config, identity)
        candidate = DiscoveryCandidate(config, "configured")
        if self.follows(record, config):
            candidate = DiscoveryCandidate(
                config, "dhcp_leases", {"expectedIdentityKey": identity.key, "dhcpMac": _mac(record)}
            )
        actual = self.runtime.inventory.merge(
            candidate,
            uuid4().hex,
            identity,
            config.adapter,
            reason="identified",
            session_device_id=record["id"],
        )
        self._check(actual, config, identity)

    def verify_move(self, session, config, identity):
        record = self.runtime.inventory.by_id(session.device_id)
        if not record:
            raise DeviceError("设备记录已变化，已停止重连", "identity_conflict")
        moved = config.resource != session.config.resource
        follows = self.follows(record, config)
        if getattr(session, "route_mac", "") != (_mac(record) if follows else ""):
            raise DeviceError("设备绑定在重连期间发生变化，请重新核验", "identity_conflict")
        if follows:
            self.admit(record, config, identity)
        elif identity.key:
            self._check(record, config, identity)
        if not moved:
            return
        if not follows and self.route(session) != config:
            raise DeviceError("核验期间设备地址已变化，等待重新连接", "connection_failed")
        if not follows and not DEVICE_DEFINITIONS[config.adapter].discovery_lan_config:
            self._check_previous(session, record, config, identity)
        self.publish(record, config, identity)

    def _check_previous(self, session, record, config, identity):
        """Only recheck a verified SCPI endpoint still owned by this serial and not leased."""
        resource = session.config.resource
        owner = self.runtime.inventory.by_resource(resource)
        entry = record.get("candidates", {}).get(resource, {})
        if (
            not owner
            or owner["id"] != record["id"]
            or entry.get("retired")
            or entry.get("verifiedIdentityKey") != identity.key
            or session.config.transport not in {"visa", "tcp", "vicp"}
        ):
            return
        try:
            if dhcp.has_lease_claim(network_host(resource)):
                return
        except _LEASE_ERRORS as exc:
            raise DeviceError("旧地址归属暂时无法核实，等待重新连接", "connection_failed") from exc
        old = DiscoveryCandidate(session.config, "lan", safe_scpi=True)
        try:
            previous, _ = self.runtime.probe(old)
        except DeviceError as exc:
            if exc.code not in {"connection_failed", "timeout", "device_not_present", "disconnected"}:
                raise
            return
        if previous and previous.key == identity.key:
            scan = uuid4().hex
            for target in (session.config, config):
                self.runtime.inventory.merge(
                    DiscoveryCandidate(target, "lan", safe_scpi=True),
                    scan,
                    identity,
                    config.adapter,
                    reason="identified",
                    session_device_id=session.device_id,
                )
            raise DeviceError("新旧地址同时回报相同设备身份，请核对后重连", "identity_conflict")
