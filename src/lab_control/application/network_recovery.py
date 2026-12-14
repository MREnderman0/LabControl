"""Use verified discovery results and bound DHCP leases to recover a LAN session."""

from dataclasses import dataclass, replace
from urllib.parse import urlparse
from uuid import uuid4

from lab_control.discovery.addresses import verified_connection
from lab_control.discovery.dhcp import DhcpLeaseDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig, network_host
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.registry import DEVICE_DEFINITIONS


@dataclass
class RecoveryAddresses:
    candidates: tuple
    name = "recovery_addresses"

    def enumerate(self):
        return self.candidates


class NetworkRecovery:
    def __init__(self, runtime):
        self.runtime = runtime
        self.dhcp = DhcpLeaseDiscoveryProvider(runtime.inventory, runtime.lan_settings)

    @staticmethod
    def _native_lease(record, current):
        definition = DEVICE_DEFINITIONS.get(current.adapter)
        return bool(record.get("dhcpBinding") and definition and definition.discovery_lan_config)

    def initial_config(self, record, current):
        """Resolve a bound native protocol without opening or probing a historical IP."""
        if not self._native_lease(record, current):
            return current
        binding = record["dhcpBinding"]
        key = record.get("identityKey")
        if (
            not key
            or binding.get("identityKey") != key
            or not binding.get("mac")
            or record.get("identityConflict")
            or record.get("discoveryState") == "conflict"
        ):
            raise DeviceError("设备身份与 DHCP 绑定不一致，请重新核验", "identity_conflict")
        matches = [
            candidate.config
            for candidate in self.dhcp.enumerate()
            if candidate.descriptor.get("expectedIdentityKey") == key
            and candidate.descriptor.get("dhcpMac", binding["mac"]) == binding["mac"]
            and candidate.config.adapter == current.adapter
            and candidate.config.transport == current.transport
            and network_host(candidate.config.resource)
        ]
        if len(matches) != 1:
            raise DeviceError("尚未取得唯一有效的 DHCP 租约，等待重新连接", "connection_failed")
        return replace(current, resource=matches[0].resource, aliases=(), source_address="")

    def target(self, record, current):
        if (
            not record.get("identityKey")
            or not record.get("identity", {}).get("serial")
            or record.get("primaryResourceExplicit")
            or current.transport not in {"visa", "tcp"}
            or not network_host(current.resource)
        ):
            return None
        config = verified_connection(record)
        entry = record["candidates"].get(config.resource, {})
        verified = (
            network_host(config.resource) != network_host(current.resource)
            and entry.get("presenceState") == "present"
            and entry.get("verifiedIdentityKey") == record["identityKey"]
            and entry.get("verifiedScanRunId")
            and entry.get("verifiedScanRunId") == entry.get("evidenceScanRunId")
        )
        targets = {config.resource} if verified else set()
        if record.get("dhcpBinding", {}).get("identityKey") == record["identityKey"]:
            targets.update(
                c.config.resource
                for c in self.dhcp.enumerate()
                if c.descriptor.get("expectedIdentityKey") == record["identityKey"]
            )
        if len({network_host(address) for address in targets}) > 1:
            raise DeviceError("发现结果与当前租约的地址不一致，请重新扫描核对", "identity_conflict")
        target = next((r for r in targets if network_host(r) != network_host(current.resource)), None)
        if not target or current.transport != "tcp":
            return target
        # Keep the native socket protocol, port and local interface even if
        # discovery verified the new host through a different service.
        host = network_host(target)
        if not host:
            return None
        if current.resource.upper().startswith("TCPIP"):
            parts = current.resource.split("::")
            parts[1] = host
            return "::".join(parts)
        parsed = urlparse(current.resource)
        if parsed.scheme != "tcp":
            return None
        authority = f"[{host}]" if ":" in host else host
        if parsed.port:
            authority += f":{parsed.port}"
        return parsed._replace(netloc=authority).geturl()

    def route(self, session):
        record = self.runtime.inventory.by_resource(session.config.resource)
        if not record or record["id"] != session.device_id:
            record = next((r for r in self.runtime.inventory.all() if r["id"] == session.device_id), None)
        if record and self._native_lease(record, session.config):
            if not session.identity or record.get("identityKey") != session.identity.key:
                raise DeviceError("会话身份与 DHCP 绑定不一致", "identity_conflict")
            return self.initial_config(record, session.config)
        if not record or not session.identity or record.get("identityKey") != session.identity.key:
            return session.config
        target = self.target(record, session.config)
        return replace(session.config, resource=target, aliases=()) if target else session.config

    @staticmethod
    def candidate(resource, config):
        probe = (
            replace(config, resource=resource, aliases=())
            if config.transport == "tcp"
            else ConnectionConfig(resource, timeout=config.timeout)
        )
        return DiscoveryCandidate(probe, "lan", safe_scpi=True)

    def verify_move(self, session, config, identity):
        record = self.runtime.inventory.by_id(session.device_id)
        if record and self._native_lease(record, config):
            # The old lease can already belong to a different instrument.
            # Only the new native handle may be used for identity verification.
            if self.initial_config(record, config).resource != config.resource:
                raise DeviceError("核验期间 DHCP 租约已变化", "connection_failed")
            self.runtime.inventory.merge(
                DiscoveryCandidate(
                    config,
                    "dhcp_leases",
                    {
                        "expectedIdentityKey": identity.key,
                        "dhcpMac": record["dhcpBinding"]["mac"],
                    },
                ),
                uuid4().hex,
                identity,
                config.adapter,
                reason="identified",
                session_device_id=session.device_id,
            )
            return
        # The worker still holds the old and new endpoint leases. The new
        # instrument has answered correctly; rule out a second live copy.
        old = self.candidate(session.config.resource, session.config)
        try:
            previous, _ = self.runtime.probe(old)
        except DeviceError as exc:
            if exc.code not in {"connection_failed", "timeout", "device_not_present", "disconnected"}:
                raise
            return
        if previous and previous.key == identity.key:
            scan = uuid4().hex
            for resource in (old.config.resource, config.resource):
                self.runtime.inventory.merge(
                    self.candidate(resource, config),
                    scan,
                    identity,
                    config.adapter,
                    reason="identified",
                    session_device_id=session.device_id,
                )
            raise DeviceError("新旧地址同时回报相同设备身份，请核对后重连", "identity_conflict")

    def refresh_unconnected(self, record):
        config = ConnectionConfig(**record["config"])
        if self._native_lease(record, config):
            # The normal open resolves and verifies this lease under its own admission.
            return
        target = self.target(record, config)
        if target is None:
            return
        # No active session here. Both identity probes use the ordinary
        # discovery admission, resource locks and simultaneous-host checks.
        key = record["identityKey"]
        old = self.candidate(config.resource, config)
        new = replace(
            self.candidate(target, config),
            source="dhcp_leases",
            descriptor={"expectedIdentityKey": key, "dhcpMac": record["dhcpBinding"]["mac"]},
        )
        report = self.runtime.discovery.scan(
            (RecoveryAddresses((old, new)),), preserve_presence=True, scope="network_recovery"
        ).result()
        if report["state"] != "complete":
            raise DeviceError("设备地址核验未完成", "connection_failed")
        for item in report["items"]:
            if item.get("errorCode") == "identity_conflict":
                raise DeviceError(item["error"], "identity_conflict")
