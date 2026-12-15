"""Verified resource associations are separate from retained address history."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from lab_control.domain.connections import ConnectionConfig, canonical_resource, network_host
from lab_control.domain.instruments import DeviceError, DeviceIdentity


def conflict_hosts(record: dict[str, Any]) -> set[str]:
    """Return the endpoints involved in the collision, not the entire IP history."""
    conflict = record.get("identityConflict") or {}
    verified = [
        (network_host(address), entry.get("verifiedScanRunId"))
        for address, entry in record.get("candidates", {}).items()
        if entry.get("verifiedIdentityKey") == record.get("identityKey") and network_host(address)
    ]
    if conflict.get("reason") == "same_identity_at_multiple_network_hosts":
        saved = {host for host, _ in verified if host in (conflict.get("hosts") or ())}
        if len(saved) >= 2:
            return saved
        # Old inventories stored only the scan ID. Recover the pair before a
        # later observation of one of the endpoints overwrites its scan ID.
        run = conflict.get("scanRunId")
        simultaneous = {host for host, seen in verified if run and run == seen}
        if len(simultaneous) >= 2:
            return simultaneous
    return {host for host, _ in verified}


def identity_conflict_message(record: dict[str, Any]) -> str:
    conflict = record.get("identityConflict") or {}
    reason = conflict.get("reason")
    if reason in {"same_identity_at_multiple_network_hosts", "lease_mac_mismatch"}:
        addresses = conflict_hosts(record)
        detail = (
            "历史扫描在多个网络地址读到同一身份：" + "、".join(sorted(addresses))
            if addresses
            else "历史扫描在多个网络地址读到同一身份"
        )
        if reason == "lease_mac_mismatch":
            detail = "仪器回报的身份相同，但当前租约的网卡地址与登记不符"
        if last := conflict.get("recheckDetail"):
            detail += f"。最近复核：{last}"
        if record.get("primaryResourceExplicit"):
            detail += "；主地址由用户固定，请核对设备后手动选择"
        elif can_recheck_network_conflict(record):
            detail += "。请保持设备联网后重新扫描，软件将核对租约、网卡地址和仪器身份"
        return f"身份冲突：{detail}"
    if reason == "configured_serial_differs":
        expected = record.get("config", {}).get("expected_serial") or "未登记"
        return f"身份冲突：配置序列号 {expected} 与实机回报 {conflict.get('serial', '')} 不同"
    if conflict.get("serial"):
        detail = conflict.get("recheckDetail") or "请核对"
        return f"身份冲突：台账与设备身份记录不一致（{conflict.get('model', '')} / {conflict['serial']}），{detail}"
    return "设备身份冲突，请在设备详情核对型号、序列号和连接地址"


def can_recheck_network_conflict(record: dict[str, Any]) -> bool:
    binding = record.get("dhcpBinding", {})
    conflict = record.get("identityConflict") or {}
    # Older databases stored the other instrument's identity directly when its IP was reused.
    network_conflict = conflict.get("reason") in {
        "same_identity_at_multiple_network_hosts",
        "lease_mac_mismatch",
    } or (
        not conflict.get("reason")
        and conflict.get("confidence") == "exact"
        and all(conflict.get(field) for field in ("manufacturer", "model", "serial"))
        and any(
            conflict[field] != record.get("identity", {}).get(field)
            for field in ("manufacturer", "model", "serial")
        )
        and (
            network_host(conflict["resource"])
            if conflict.get("resource")
            else all(network_host(address) for address in record.get("candidates", {}))
        )
    )
    return bool(
        network_conflict
        and record.get("identityKey")
        and binding.get("identityKey") == record["identityKey"]
        and binding.get("mac")
        and not record.get("primaryResourceExplicit")
        and network_host(record.get("config", {}).get("resource", ""))
        and record.get("config", {}).get("expected_serial", "") in ("", record["identity"].get("serial"))
    )


def fresh_network_addresses(record: dict, scan_id: str) -> list[str]:
    return [
        address
        for address, entry in record["candidates"].items()
        if network_host(address)
        and entry.get("verifiedScanRunId") == scan_id
        and entry.get("verifiedIdentityKey") == record.get("identityKey")
        and entry.get("probeReason") == "identified"
        and not entry.get("retired")
    ]


def matches_lease_observation(entry: dict, scan_id: str, key: str, mac: str) -> bool:
    lease = entry.get("sources", {}).get("dhcp_leases", {})
    descriptor = lease.get("rawDescriptor", {})
    return (
        lease.get("scanRunId") == scan_id
        and descriptor.get("expectedIdentityKey") == key
        and descriptor.get("dhcpMac") == mac
    )


def retire_previous_hosts(record: dict, resource: str, scan_id: str) -> None:
    """Keep historical endpoints but release their ownership after a verified DHCP move."""
    host = network_host(resource)
    for address, entry in record["candidates"].items():
        peer = network_host(address)
        if peer and peer != host and entry.get("verifiedScanRunId") != scan_id:
            entry.update(retired=True, presenceState="not_seen", probeReason="address_reassigned")


def remember_identity(record: dict[str, Any], resource: str, identity: DeviceIdentity, scan_id: str) -> None:
    # These labels are reused across sessions and cannot establish simultaneity.
    session_labels = {"connected", "manual"}
    conflict = record.get("identityConflict", {})
    if (
        conflict.get("reason") == "same_identity_at_multiple_network_hosts"
        and conflict.get("scanRunId") in session_labels
    ):
        # Repair only this legacy false positive after a fresh matching identity read.
        record.pop("identityConflict")
    elif conflict.get("reason") == "same_identity_at_multiple_network_hosts" and not conflict.get("hosts"):
        saved = conflict_hosts(record)
        if len(saved) >= 2:
            conflict["hosts"] = sorted(saved)
    entry = record["candidates"][resource]
    entry.update(verifiedIdentityKey=identity.key, verifiedScanRunId=scan_id, retired=False)
    host = network_host(resource)
    # Different simultaneous LAN hosts with the same serial require inspection.
    duplicates = [
        network_host(address)
        for address, other in record["candidates"].items()
        if host
        and scan_id not in session_labels
        and network_host(address)
        and network_host(address) != host
        and other.get("verifiedIdentityKey") == identity.key
        and other.get("verifiedScanRunId") == scan_id
        and not other.get("retired")
    ]
    if duplicates:
        record["identityConflict"] = {
            "reason": "same_identity_at_multiple_network_hosts",
            "scanRunId": scan_id,
            "hosts": sorted({host, *duplicates}),
        }


def follow_verified_address(
    record: dict[str, Any], resource: str, identity: DeviceIdentity, config: ConnectionConfig
) -> None:
    original = record.get("config", {})
    if record.get("primaryResourceExplicit") and config.transport != "serial":
        return
    if not identity.key or record.get("identityConflict"):
        return
    if original.get("expected_serial") and original["expected_serial"] != identity.serial:
        record["identityConflict"] = {"reason": "configured_serial_differs", "serial": identity.serial}
        return
    if config.transport == "serial" and config.expected_serial == identity.serial and identity.serial:
        from lab_control.discovery.serial_routes import policy

        if policy(config.adapter) == "instrument_serial":
            scan = record["candidates"][resource]["verifiedScanRunId"]
            for address, entry in record["candidates"].items():
                if canonical_resource(address) == canonical_resource(resource):
                    continue
                if (
                    entry.get("verifiedIdentityKey") == identity.key
                    and entry.get("verifiedScanRunId") == scan
                ):
                    record["identityConflict"] = {
                        "reason": "same_identity_at_multiple_serial_ports",
                        "serial": identity.serial,
                    }
                    return
            for address, entry in record["candidates"].items():
                if canonical_resource(address) != canonical_resource(resource):
                    entry.update(retired=True, presenceState="not_seen")
            record["config"] = {
                **original,
                "resource": resource,
                "transport": "serial",
                "usb_instance_id": config.usb_instance_id,
                "expected_serial": identity.serial,
            }
            record["serialPortVerified"] = True
    if record.get("primaryResourceExplicit"):
        return
    if network_host(resource) and network_host(original.get("resource", "")):
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        definition = DEVICE_DEFINITIONS.get(original.get("adapter") or record.get("adapterId", ""))
        if (
            definition
            and not definition.supports_network_relocation
            and canonical_resource(resource) != canonical_resource(original["resource"])
        ):
            return
        # A different service can identify the instrument without being a
        # substitute for the configured native socket or its local interface.
        if original.get("transport") not in ("visa", config.transport):
            return
        # Retain timeout, limits, options, unit policies and other user settings.
        record["config"] = {
            **original,
            "resource": resource,
            "transport": config.transport,
            "expected_serial": identity.serial,
            "source_address": (config.source_address or original.get("source_address", ""))
            if config.transport == "tcp"
            else "",
            "aliases": (),
        }


def verified_connection(record: dict[str, Any]) -> ConnectionConfig:
    if record.get("identityConflict") or record.get("discoveryState") == "conflict":
        raise DeviceError(identity_conflict_message(record), "identity_conflict")
    config = ConnectionConfig(**record["config"])
    candidate = record["candidates"].get(config.resource, {})
    if candidate.get("retired"):
        raise DeviceError(
            "Saved address now belongs to a different device; scan/select a verified address",
            "identity_conflict",
        )
    key = record.get("identityKey")
    if (
        network_host(config.resource)
        and not key
        and (candidate.get("source") == "lan" or "lan" in candidate.get("sources", {}))
    ):
        raise DeviceError(
            "Discovered LAN device has no reliable serial; control is unavailable", "identity_required"
        )
    aliases = tuple(
        address
        for address, entry in record["candidates"].items()
        if address != config.resource
        and key
        and entry.get("verifiedIdentityKey") == key
        and entry.get("verifiedScanRunId") == record.get("scanRunId")
        and entry.get("presenceState") == "present"
        and not entry.get("retired")
    )
    serial = record.get("identity", {}).get("serial", "") if key else ""
    return replace(config, aliases=aliases, expected_serial=config.expected_serial or serial)
