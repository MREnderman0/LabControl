from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Callable
from uuid import uuid4

from lab_control.application.leases import ResourceLeases
from lab_control.application.sessions import SessionManager
from lab_control.discovery.addresses import (
    can_recheck_network_conflict,
    identity_conflict_message,
    network_host,
)
from lab_control.discovery.admission import probe_claims
from lab_control.discovery.enumeration import Enumeration
from lab_control.discovery.inventory import Inventory as Inventory
from lab_control.discovery.presence import LIVE_CONNECTIONS
from lab_control.discovery.probe_lifetime import ProbeCleanupError
from lab_control.discovery.providers import ConfiguredDiscoveryProvider as ConfiguredDiscoveryProvider
from lab_control.discovery.providers import SerialDiscoveryProvider as SerialDiscoveryProvider
from lab_control.discovery.providers import VendorSdkDiscoveryProvider as VendorSdkDiscoveryProvider
from lab_control.discovery.providers import VisaDiscoveryProvider as VisaDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate as DiscoveryCandidate
from lab_control.discovery.types import DiscoveryProvider as DiscoveryProvider
from lab_control.domain.connections import ConnectionConfig, canonical_resource
from lab_control.domain.instruments import DeviceError, DeviceIdentity, utc_now
from lab_control.instruments.registry import DEVICE_DEFINITIONS


class DiscoveryService:
    def __init__(
        self,
        providers: tuple[DiscoveryProvider, ...],
        sessions: SessionManager,
        leases: ResourceLeases,
        inventory: Inventory,
        probe: Callable[[DiscoveryCandidate], tuple[DeviceIdentity, str]],
        *,
        probe_workers: int = 4,
        isolate_native: bool = False,
        normalize_discovery_config: Callable[[ConnectionConfig, tuple[str, ...]], ConnectionConfig]
        | None = None,
        source_addresses: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self.providers, self.sessions, self.leases, self.inventory, self.probe = (
            providers,
            sessions,
            leases,
            inventory,
            probe,
        )
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="discovery")
        self.enumeration = Enumeration(len(providers), isolate_native=isolate_native, sessions=sessions)
        if isolate_native:
            sessions.recovery.enumeration = self.enumeration
        self.probe_workers = max(1, int(probe_workers))
        self.normalize_discovery_config = normalize_discovery_config
        self.source_addresses = source_addresses
        self.lock, self.cancelled = threading.Lock(), threading.Event()
        self.future: Future[Any] | None = None
        self.progress: dict[str, Any] = {"state": "idle"}
        # Protected by the same lock as scan admission; checked by every frontend.
        self.connection_batch_active = False
        self.closing = False
        self.unreleased_probes: dict[str, ProbeCleanupError] = {}
        self.on_complete: Callable[[dict[str, Any]], None] | None = None
        self.on_enumeration: Callable[[str, tuple[DiscoveryCandidate, ...]], None] | None = None
        self.enrich_candidates: (
            Callable[[Iterable[DiscoveryCandidate]], Iterable[DiscoveryCandidate]] | None
        ) = None

    @property
    def is_scanning(self) -> bool:
        with self.lock:
            return bool(self.future and not self.future.done())

    def enumeration_active(self) -> bool:
        return self.enumeration.busy()

    def scan(
        self,
        providers: tuple[DiscoveryProvider, ...] | None = None,
        *,
        preserve_presence: bool = False,
        scope: str = "",
    ) -> Future[dict[str, Any]]:
        with self.lock:
            if self.sessions.maintenance_active:
                raise DeviceError("安装向导运行期间暂停扫描", "maintenance_busy")
            if self.closing:
                raise DeviceError("程序正在退出", "runtime_closing")
            if self.connection_batch_active:
                raise DeviceError("正在批量连接，请等待完成或停止连接", "connection_batch_busy")
            if self.future and not self.future.done():
                raise DeviceError("A scan is already running", "scan_busy")
            self.cancelled = threading.Event()
            self.progress = {
                "id": uuid4().hex,
                "startedAt": utc_now(),
                "providers": {},
                "items": [],
                "state": "running",
            }
            if scope:
                self.progress["scope"] = scope
            selected = self.providers if providers is None else tuple(providers)
            self.future = self.worker.submit(
                self._scan, selected, preserve_presence, scope, self.progress, self.cancelled
            )
            future = self.future
        on_complete = self.on_complete
        if on_complete is not None:

            def notify(completed):
                if not completed.cancelled() and completed.exception() is None:
                    on_complete(completed.result())

            future.add_done_callback(notify)
        return future

    def cancel(self, scan_id: str = "") -> None:
        with self.lock:
            if self.future and not self.future.done() and (not scan_id or scan_id == self.progress["id"]):
                self.cancelled.set()

    def _scan(
        self,
        providers: tuple[DiscoveryProvider, ...],
        preserve_presence: bool,
        scope: str,
        report: dict[str, Any],
        cancelled: threading.Event,
    ) -> dict[str, Any]:
        started = time.monotonic()
        scan_id = report["id"]
        self.inventory.repository.audit("scan_started", scan_id=scan_id)
        successful: set[str] = set()
        observations: dict[str, list[DiscoveryCandidate]] = {}
        for provider, result, failure in self.enumeration.collect(providers, cancelled):
            if failure is None:
                if self.on_enumeration and not scope:
                    self.on_enumeration(provider.name, result)
                successful.add(provider.name)
                report["providers"][provider.name] = {"count": len(result), "state": "success"}
                for candidate in result:
                    key = canonical_resource(candidate.config.resource)
                    observations.setdefault(key, []).append(candidate)
            else:
                report["providers"][provider.name] = {
                    "state": "error",
                    "error": str(failure),
                    "errorCode": getattr(failure, "code", ""),
                }
            self.inventory.repository.audit(
                "provider_completed",
                scan_id=scan_id,
                provider=provider.name,
                result=report["providers"][provider.name],
            )

        if observations and "static_addresses" in successful:
            from lab_control.discovery.dhcp import stale_lease_target

            records = self.inventory.all()
            for endpoint, group in list(observations.items()):
                current = [
                    c
                    for c in group
                    if c.source != "static_addresses" or not stale_lease_target(c.config, records)
                ]
                if current:
                    observations[endpoint] = current
                else:
                    del observations[endpoint]
        if cancelled.is_set():
            observations.clear()
        elif self.enrich_candidates:
            enriched = self.enrich_candidates(c for group in observations.values() for c in group)
            observations = {}
            for item in enriched:
                observations.setdefault(canonical_resource(item.config.resource), []).append(item)

        available_sources: tuple[str, ...] = ()
        if (
            self.source_addresses is not None
            and self.normalize_discovery_config is not None
            and not cancelled.is_set()
            and any(c.source == "static_addresses" for group in observations.values() for c in group)
        ):
            try:
                available_sources = tuple(self.source_addresses())
            except DeviceError:
                # The model normalizer will publish a precise source-address
                # diagnostic for targeted endpoints; discovery remains usable
                # for serial, VISA and SDK candidates.
                available_sources = ()

        from lab_control.discovery.serial_routes import add_serial_routes

        if "serial" in successful:
            from lab_control.discovery.serial_routes import policy

            for key, group in tuple(observations.items()):
                if key.startswith("SERIAL:") and not any(c.source == "serial" for c in group):
                    observations[key] = [c for c in group if not policy(c.config.adapter)]
                    if not observations[key]:
                        del observations[key]
        add_serial_routes(observations, self.inventory)
        # Publish every resource before identity I/O. One slow probe cannot hide the other resources.
        candidates: list[DiscoveryCandidate] = []
        for group in observations.values():
            # Normalize saved model endpoints before the pending inventory row
            # is written.  This keeps the row's connection config identical to
            # the config that will be probed (K+K address-list entries are
            # stored as VISA Socket text but use the official-library
            # transport).  The later normalization below remains necessary
            # after source-address binding has changed a candidate.
            normalized_group = []
            for candidate in group:
                if (
                    self.normalize_discovery_config is not None
                    and self.source_addresses is not None
                    and candidate.source == "static_addresses"
                    and candidate.config.adapter
                ):
                    try:
                        candidate = replace(
                            candidate,
                            config=self.normalize_discovery_config(candidate.config, available_sources),
                        )
                    except DeviceError as exc:
                        candidate = replace(candidate, error=str(exc), error_code=exc.code)
                normalized_group.append(candidate)
            group = normalized_group
            # Explicit connection settings win, independently of provider completion order.
            chosen = max(group, key=lambda c: (bool(c.config.adapter), c.source == "configured"))
            # USB bridges without a serial number only identify a COM endpoint.  An
            # explicit instrument serial pins the intended asset for this scan; only
            # the later identity response (or its active session) confirms presence.
            serial_binding = None
            if (
                chosen.source == "configured"
                and chosen.config.transport == "serial"
                and chosen.config.adapter
                and chosen.config.expected_serial
                and not any(c.config.usb_instance_id for c in group)
            ):
                serial_binding = chosen.config
            for candidate in group:
                self.inventory.merge(
                    candidate, scan_id, reason="pending_probe", serial_binding=serial_binding
                )
            dhcp = [c for c in group if c.source == "dhcp_leases"]
            if dhcp:
                # Retain the expected identity even when a configured/remembered
                # source advertises the same resource. Probe with no old settings.
                chosen = dhcp[0]
                if (
                    len(
                        {(c.descriptor.get("expectedIdentityKey"), c.descriptor.get("dhcpMac")) for c in dhcp}
                    )
                    != 1
                ):
                    chosen = replace(
                        chosen, error="DHCP endpoint maps to multiple assets", error_code="identity_conflict"
                    )
            metadata = next((c for c in group if c.descriptor.get("lxiIdentityKey")), None)
            if metadata:
                expected = chosen.descriptor.get("expectedIdentityKey")
                if (
                    (
                        chosen.config.expected_serial
                        and chosen.config.expected_serial != metadata.config.expected_serial
                    )
                    or (chosen.config.adapter and chosen.config.adapter != metadata.config.adapter)
                    or (expected and expected != metadata.descriptor["lxiIdentityKey"])
                ):
                    chosen = replace(
                        chosen, error="保存的身份与仪器当前自报身份不匹配", error_code="identity_conflict"
                    )
                else:
                    chosen = replace(
                        chosen,
                        descriptor={**chosen.descriptor, **metadata.descriptor},
                        config=replace(
                            chosen.config,
                            adapter=metadata.config.adapter,
                            expected_serial=metadata.config.expected_serial,
                        ),
                    )
            # The saved address may pin an interface while an older startup
            # config still supplies serial/limits. Keep those identity guards,
            # but use the explicitly selected source for this exact socket.
            bound = next(
                (c for c in group if c.source == "static_addresses" and c.config.source_address), None
            )
            if bound is not None and chosen.config.transport in {"visa", "tcp"}:
                chosen = replace(
                    chosen,
                    config=replace(
                        chosen.config, transport="tcp", source_address=bound.config.source_address
                    ),
                )
            if (
                self.normalize_discovery_config is not None
                and self.source_addresses is not None
                and any(c.source == "static_addresses" for c in group)
                and chosen.config.adapter
            ):
                try:
                    chosen = replace(
                        chosen,
                        config=self.normalize_discovery_config(chosen.config, available_sources),
                    )
                except DeviceError as exc:
                    chosen = replace(chosen, error=str(exc), error_code=exc.code)
            chosen = replace(chosen, safe_scpi=any(c.safe_scpi for c in group))
            observation_error = next((c for c in group if c.error_code), None)
            if observation_error is not None and not chosen.error_code:
                chosen = replace(
                    chosen, error_code=observation_error.error_code, error=observation_error.error
                )
            serial_candidate = next((c for c in group if c.source == "serial"), None)
            if serial_candidate is not None:
                known = self.inventory.by_stable_id(serial_candidate.config.usb_instance_id)
                profile = (
                    ConnectionConfig(**known["config"])
                    if known and known.get("adapterId") and known.get("config")
                    else None
                )
                if profile is None:
                    profile = (
                        self.inventory.serial_profile(serial_candidate.descriptor)
                        if not chosen.config.adapter
                        else None
                    )
                if profile is None and not chosen.config.adapter:
                    # A USB match nominates a protocol only. The session verifies the
                    # instrument reply before exposing any controls.
                    matches = [
                        d
                        for d in DEVICE_DEFINITIONS.values()
                        if d.manual_usb_id is not None
                        and not d.manual_connection_only
                        and d.matches_manual_port(serial_candidate.descriptor)
                    ]
                    if len(matches) == 1:
                        profile = replace(serial_candidate.config, adapter=matches[0].adapter_id)
                if profile is not None and profile.adapter:
                    # Probe the currently enumerated COM resource with the
                    # confirmed model profile. The USB bridge identity, not
                    # its transient COM number, selects the profile.
                    chosen = replace(
                        serial_candidate,
                        config=replace(
                            profile,
                            resource=serial_candidate.config.resource,
                            transport="serial",
                            aliases=(),
                            usb_instance_id=serial_candidate.config.usb_instance_id,
                        ),
                        safe_scpi=any(c.safe_scpi for c in group),
                    )
            known = self.inventory.by_resource(chosen.config.resource)
            if (
                chosen.safe_scpi
                and network_host(chosen.config.resource)
                and not any(c.source == "configured" for c in group)
                and known
                and known.get("identityKey")
                and not known.get("identityConflict")
                and known["candidates"][chosen.config.resource].get("verifiedIdentityKey")
                == known["identityKey"]
            ):
                # Rediscovery must retain the verified address's connection timeout.
                # Copy no model, serial or limits: DHCP may have reassigned this address.
                chosen = replace(chosen, config=replace(chosen.config, timeout=known["config"]["timeout"]))
            candidates.append(chosen)

        # Each resource is leased atomically before opening a short-lived probe handle.
        def process(candidate: DiscoveryCandidate) -> dict[str, Any]:
            if cancelled.is_set():
                return {"resource": candidate.config.resource, "reason": "cancelled"}
            identity, adapter, error, reason = None, candidate.config.adapter, "", "metadata_only"
            error_code = ""
            admission_basis = ""
            blocking_owners: set[str] = set()
            owner = "probe:" + uuid4().hex
            leased = False
            definition = DEVICE_DEFINITIONS.get(candidate.config.adapter)
            try:
                if candidate.error_code:
                    raise DeviceError(candidate.error, candidate.error_code)
                with self.sessions.lock:
                    claims = probe_claims(candidate, self.inventory)
                    admission_basis = claims.basis
                    blockers = self.sessions.discovery_blockers() | self.unreleased_probes.keys()
                    blocking_owners = self.leases.conflicts(claims.resources)
                    active = self.leases.owner(candidate.config.resource)
                    session = self.sessions.sessions.get(active or "")
                    lxi_key = candidate.descriptor.get("lxiIdentityKey")
                    usb_serial = candidate.descriptor.get("usbInstrumentSerial")
                    sdk_serial = (
                        candidate.config.expected_serial if candidate.source.startswith("sdk:") else ""
                    )
                    if lxi_key or usb_serial or sdk_serial:
                        for peer_id, peer in self.sessions.sessions.items():
                            if peer_id not in blockers or not peer.identity:
                                continue
                            sdk_match = (
                                sdk_serial
                                and peer.identity.serial == sdk_serial
                                and peer.config.adapter == candidate.config.adapter
                            )
                            if (
                                sdk_match
                                or (lxi_key and peer.identity.key == lxi_key)
                                or (usb_serial and peer.identity.serial == usb_serial)
                            ):
                                manufacturer = candidate.descriptor.get("usbManufacturer")
                                if (
                                    lxi_key
                                    or sdk_match
                                    or (
                                        manufacturer and manufacturer in peer.identity.manufacturer.casefold()
                                    )
                                ):
                                    active, session = peer_id, peer
                                else:
                                    # A USB serial alone can collide across manufacturers.
                                    blocking_owners.add(peer_id)
                                break
                    if claims.conflict:
                        record = self.inventory.by_resource(candidate.config.resource) or {}
                        raise DeviceError(identity_conflict_message(record), "identity_conflict")
                    if session is not None and blocking_owners <= {active}:
                        adapter = session.config.adapter
                        if session.state in LIVE_CONNECTIONS and not session.closing:
                            identity, reason = session.identity, "cached_active_session"
                        else:
                            reason = "cached_session_unconfirmed"
                    elif blocking_owners:
                        reason = "deferred_possible_alias_of_active_device"
                        admission_basis = "owned_resource_or_asset"
                    elif definition is not None and definition.discovery_enumeration_only:
                        # The model requires a panel-control transition even for ID.
                        reason = "identity_requires_explicit_connection"
                    elif (
                        definition is not None
                        and definition.manual_connection_only
                        and candidate.config.transport != "mock"
                    ):
                        reason = "manual_connection_required"
                    elif (
                        definition is not None
                        and candidate.config.transport in definition.discovery_connection_only_transports
                    ):
                        reason = "sdk_identity_requires_explicit_connection"
                    elif (
                        candidate.source == "serial"
                        and not candidate.config.adapter
                        and not candidate.safe_scpi
                    ):
                        reason = "identity_needs_review"
                    elif blockers and (
                        not claims.trusted
                        or any(not self.leases.owns_resources(device_id) for device_id in blockers)
                    ):
                        blocking_owners = blockers
                        reason = "deferred_possible_alias_of_active_device"
                    elif candidate.config.adapter or candidate.safe_scpi:
                        self.leases.acquire(
                            owner,
                            (*claims.resources, "discovery:unknown_alias"),
                            identified=True,
                        )
                        leased = True
                if leased:
                    identity, adapter = self.probe(candidate)
                    reason = "identified"
                if (
                    identity is not None
                    and candidate.source == "configured"
                    and candidate.config.transport == "serial"
                    and candidate.config.expected_serial
                    and identity.serial
                    and identity.serial != candidate.config.expected_serial
                ):
                    actual = identity.serial
                    identity = None
                    raise DeviceError(
                        f"串口设备序列号 {actual} 与配置的 {candidate.config.expected_serial} 不一致",
                        "identity_conflict",
                    )
                expected = candidate.descriptor.get("expectedIdentityKey")
                if expected and identity is not None and identity.key != expected:
                    actual = identity.key or identity.raw or identity.model
                    identity, adapter = None, ""
                    raise DeviceError(
                        f"地址 {network_host(candidate.config.resource)} 回报 {actual}，与预期身份 {expected} 不一致",
                        "identity_conflict",
                    )
                if reason == "identified" and (mac := candidate.descriptor.get("dhcpMac")):
                    from lab_control.discovery.dhcp import still_leased

                    if not still_leased(mac, network_host(candidate.config.resource)):
                        identity, adapter = None, ""
                        raise DeviceError(
                            "读取身份期间 DHCP 租约已变化或暂时不可用，等待复核", "connection_failed"
                        )
            except Exception as exc:
                error, reason = str(exc), "probe_failed"
                error_code = exc.code if isinstance(exc, DeviceError) else ""
                if isinstance(exc, ProbeCleanupError):
                    with self.sessions.lock:
                        self.unreleased_probes[owner] = exc
            finally:
                if leased and owner not in self.unreleased_probes:
                    try:
                        self.leases.release(owner)
                    except Exception as exc:
                        with self.sessions.lock:
                            self.unreleased_probes[owner] = ProbeCleanupError(None, exc)
                        identity, adapter = None, ""
                        error, reason, error_code = str(exc), "probe_failed", "cleanup_failed"
            advertised = candidate.descriptor.get("originalLanResource")
            if (
                advertised
                and canonical_resource(advertised) != canonical_resource(candidate.config.resource)
                and identity
                and identity.key
                and reason in {"identified", "cached_active_session"}
            ):
                # Fold an earlier, unresolved INSTR row into its verified asset. The
                # advertisement is not evidence that this alternative protocol works.
                historical = self.inventory.by_resource(advertised)
                if (
                    historical
                    and not historical.get("identityKey")
                    and not historical.get("identityConflict")
                ):
                    alias = replace(candidate, config=replace(candidate.config, resource=advertised))
                    self.inventory.merge(alias, scan_id, identity, adapter, reason="announced_alias")
            record = self.inventory.merge(
                candidate, scan_id, identity, adapter, error, reason, error_code=error_code
            )
            item = {
                "device_id": record["id"],
                "resource": candidate.config.resource,
                "probeTimeoutSeconds": candidate.config.timeout,
                "reason": reason,
                "error": error,
                "errorCode": error_code,
                "admissionBasis": admission_basis,
                "blockingOwners": sorted(blocking_owners),
            }
            if error_code == "identity_conflict" and candidate.descriptor.get("expectedIdentityKey"):
                item["expectedIdentityKey"] = candidate.descriptor["expectedIdentityKey"]
            self.inventory.repository.audit("discovery_result", scan_id=scan_id, **item)
            return item

        # Identity probes are the expensive part of a startup scan. Bound the
        # number of concurrent probes and keep result ordering deterministic.
        # Mock candidates remain serial because their fixture adapters share a
        # process-global simulation state; real resources are endpoint-locked.
        results: dict[int, dict[str, Any]] = {}
        groups: dict[str | int, list[tuple[int, DiscoveryCandidate]]] = {}
        # A newly leased host need not have any inventory row yet. Serialize
        # all observations sharing an asset claim OR a host, including an IP
        # swap between two assets. Otherwise workers can defer a conflicting
        # probe behind their own lease and mistake one reply for uniqueness.
        parent: dict[str, str] = {}

        def root(key: str) -> str:
            while key in parent:
                key = parent[key]
            return key

        inventory_rows = self.inventory.all()
        assets_by_endpoint = {
            canonical_resource(address): row["identityKey"]
            for row in inventory_rows
            if row.get("identityKey")
            for address, entry in row["candidates"].items()
            if network_host(address) and not entry.get("retired")
        }
        for candidate in candidates:
            host = network_host(candidate.config.resource).rstrip(".")
            if host:
                for claim in (
                    candidate.descriptor.get("expectedIdentityKey"),
                    candidate.descriptor.get("lxiIdentityKey"),
                    assets_by_endpoint.get(canonical_resource(candidate.config.resource)),
                ):
                    if claim and root(host) != root("identity:" + claim):
                        parent[root(host)] = root("identity:" + claim)
        for index, candidate in enumerate(candidates):
            if candidate.config.transport == "mock":
                results[index] = process(candidate)
                continue
            # The host lease is shared by VXI-11 and HiSLIP. Schedule them in sequence
            # so this scan never defers one protocol behind its own probe of the other.
            host = network_host(candidate.config.resource).rstrip(".")
            # Candidate ports for one pinned serial share a single asset lease.
            group_key = root(host) or (
                candidate.config.adapter + ":" + candidate.config.expected_serial
                if candidate.config.transport == "serial" and candidate.config.expected_serial
                else ""
            )
            groups.setdefault(group_key or index, []).append((index, candidate))

        def process_group(group: list[tuple[int, DiscoveryCandidate]]) -> list[tuple[int, dict[str, Any]]]:
            if len(group) == 1:
                index, candidate = group[0]
                return [(index, process(candidate))]
            # Never infer equivalence from a shared IP alone. A model must opt in,
            # LXI and a previous response at this exact address must agree, and
            # one instance must identify successfully in this scan. A failed
            # preferred endpoint always falls through to the remaining aliases.
            verified = set()
            rows = []
            priority = {}
            aliases = {}
            for index, c in group:
                key = c.descriptor.get("lxiIdentityKey")
                definition = DEVICE_DEFINITIONS.get(c.config.adapter)
                if (
                    not key
                    or not definition
                    or c.error_code
                    or c.source not in {"lan", "dhcp_leases"}
                    or not getattr(definition.adapter_type, "equivalent_vxi_instances", False)
                    or c.descriptor.get("expectedIdentityKey") != key
                    or not re.fullmatch(r"TCPIP\d*::[^:]+::inst\d+::INSTR", c.config.resource, re.I)
                ):
                    continue
                row = self.inventory.by_resource(c.config.resource) or {}
                entry = row.get("candidates", {}).get(c.config.resource, {})
                if (
                    row.get("identityKey") != key
                    or row.get("identityConflict")
                    or entry.get("retired")
                    or entry.get("verifiedIdentityKey") != key
                    or can_recheck_network_conflict(row)
                ):
                    continue
                if row.get("config", {}).get("resource") == c.config.resource:
                    priority[index] = 0
                elif "::INST0::" in c.config.resource.upper():
                    priority[index] = 1
                aliases[index] = (network_host(c.config.resource), key, row["id"])
            for index, candidate in sorted(group, key=lambda item: priority.get(item[0], 2)):
                alias = aliases.get(index)
                if alias is not None and alias in verified and not cancelled.is_set():
                    item = {
                        "device_id": alias[2],
                        "resource": candidate.config.resource,
                        "reason": "known_alias_skipped",
                        "error": "",
                        "errorCode": "",
                        "admissionBasis": "verified_peer",
                        "blockingOwners": [],
                        "probeTimeoutSeconds": candidate.config.timeout,
                    }
                    self.inventory.repository.audit("discovery_result", scan_id=scan_id, **item)
                else:
                    item = process(candidate)
                    if alias and item["reason"] == "identified" and item["device_id"] == alias[2]:
                        verified.add(alias)
                rows.append((index, item))
            return rows

        if groups:
            with ThreadPoolExecutor(
                max_workers=min(self.probe_workers, len(groups)), thread_name_prefix="probe"
            ) as probe_executor:
                for completed in probe_executor.map(process_group, groups.values()):
                    results.update(completed)
        report["items"] = [results[index] for index in range(len(candidates))]
        skipped: dict[str, list[str]] = {}
        for item in report["items"]:
            if item["reason"] == "known_alias_skipped":
                skipped.setdefault(item["device_id"], []).append(item["resource"])
        if skipped:
            self.inventory.mark_skipped_aliases(scan_id, skipped)
        if not preserve_presence:
            self.inventory.stale(scan_id, successful - {"configured"}, cancelled=cancelled.is_set())
        if not cancelled.is_set() and (
            (not preserve_presence and not scope and {"lan", "dhcp_leases"} & successful)
            or (scope == "device_changes" and "dhcp_leases" in successful)
        ):
            mismatches = {
                item["expectedIdentityKey"]: item["error"]
                for item in report["items"]
                if item.get("expectedIdentityKey")
            }
            self.inventory.reconcile_network_conflicts(scan_id, cancelled.is_set, mismatches)
            pending = {
                r["id"]: identity_conflict_message(r)
                for r in self.inventory.all()
                if can_recheck_network_conflict(r)
            }
            for item in report["items"]:
                if item.get("device_id") in pending:
                    item["identityRecheckPending"] = pending[item["device_id"]]
        report.update(
            {
                "state": "cancelled" if cancelled.is_set() else "complete",
                "pendingEnumerations": self.enumeration.pending_names(),
                "finishedAt": utc_now(),
                "duration": time.monotonic() - started,
            }
        )
        self.inventory.repository.scan(report)
        self.inventory.repository.audit("scan_finished", **report)
        return report

    def close(self) -> None:
        with self.lock:
            self.closing = True
        self.cancel()
        self.worker.shutdown(wait=True)
        self.enumeration.close()
        errors = []
        for owner, failure in tuple(self.unreleased_probes.items()):
            try:
                if failure.resource is not None:
                    failure.resource.close()
                self.leases.release(owner)
                del self.unreleased_probes[owner]
            except Exception as exc:
                errors.append(exc)
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(f"Additional probe cleanup failure: {secondary}")
            raise errors[0]
