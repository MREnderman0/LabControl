"""Desktop discovery by differences between provider enumerations.

VISA discovery consumes service advertisements. Enumeration has no unicast
address-range or port sweep. Only changed observations enter the probe worker.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from lab_control.discovery.addresses import can_recheck_network_conflict, conflict_hosts
from lab_control.domain.connections import canonical_resource, network_host
from lab_control.domain.instruments import DeviceError


@dataclass
class Observations:
    name: str
    items: tuple

    def enumerate(self):
        return self.items


class DiscoveryChanges:
    def __init__(self, runtime):
        self.runtime = runtime
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="device-discovery-events", daemon=True)
        self.lock = threading.Lock()
        self.generation = 0
        self.previous = {}
        self.enabled = False
        self.retry_hosts: dict[str, tuple[int, float]] = {}
        self.retry_static: dict[str, tuple[int, float]] = {}

    @staticmethod
    def snapshot(items):
        return {(c.source, canonical_resource(c.config.resource)): c for c in items}

    def note_arrivals(self, name, batch):
        for key, candidate in batch.items():
            if candidate.source == "static_addresses":
                # Different services of the same host may start independently.
                if self.previous.get(name, {}).get(key) != candidate:
                    self.retry_static[key[1]] = (0, time.monotonic() + 5)
                continue
            if (
                candidate.source in {"lan", "lease_hint", "dhcp_leases"}
                and self.previous.get(name, {}).get(key) != candidate
            ):
                host = network_host(candidate.config.resource)
                if host:
                    self.retry_hosts[host] = (0, time.monotonic() + 5)

    def resolved(self, report):
        with self.lock:
            for item in report["items"]:
                # A successful reply from a duplicate address is not a
                # successful resolution. Retain the finite arrival retries.
                if item.get("identityRecheckPending"):
                    continue
                if item.get("reason") in {"identified", "cached_active_session"} or item.get("errorCode") in {
                    "identity_conflict",
                    "model_mismatch",
                }:
                    self.retry_hosts.pop(network_host(item["resource"]), None)
                    self.retry_static.pop(canonical_resource(item["resource"]), None)

    def observed(self, provider, items):
        with self.lock:
            self.generation += 1
            batch = self.snapshot(items)
            self.note_arrivals(provider, batch)
            self.previous[provider] = batch

    def run(self):
        while not self.stop.wait(4):
            try:
                self.poll()
            except DeviceError as exc:
                if exc.code not in {
                    "scan_busy",
                    "maintenance_busy",
                    "connection_batch_busy",
                    "runtime_closing",
                }:
                    self.runtime.repository.audit("device_discovery_error", error=str(exc))

            except Exception as exc:
                self.runtime.sessions.audit.try_record("device_discovery_error", error=str(exc))

    def poll(self):
        app = self.runtime
        if (
            app.discovery.is_scanning
            or app.discovery.connection_batch_active
            or app.sessions.maintenance_active
        ):
            return
        metadata_sources = {"configured", "remembered_lan"}
        providers = [p for p in app.discovery.providers if p.name not in metadata_sources]
        batches = {}
        with self.lock:
            generation = self.generation
        for provider, result, error in app.discovery.enumeration.collect(providers, self.stop):
            if error is None:
                batches[provider.name] = self.snapshot(result)
            # An unavailable provider is not evidence of device removal.
        if self.stop.is_set():
            return
        with self.lock:
            if generation != self.generation:
                return
            removed = {
                key for name, now in batches.items() for key in self.previous.get(name, {}) if key not in now
            }
            for name, batch in batches.items():
                self.note_arrivals(name, batch)
            due = {host for host, (_, deadline) in self.retry_hosts.items() if deadline <= time.monotonic()}
            static_due = {key for key, (_, end) in self.retry_static.items() if end <= time.monotonic()}
            changed = {
                key[1]
                for name, now in batches.items()
                for key, candidate in now.items()
                if self.previous.get(name, {}).get(key) != candidate
                or network_host(candidate.config.resource) in due
                or (name == "static_addresses" and key[1] in static_due)
            }
        # If the OLD advertisement vanishes but the NEW lease stays the same,
        # there is no arrival. Re-probe only the still-leased conflict peer.
        # A removal is never sufficient to approve a new identity by itself.
        if removed and batches.get("dhcp_leases"):
            departed = {network_host(endpoint) for _, endpoint in removed} - {""}
            reconsider = {
                row["identityKey"]
                for row in app.inventory.all()
                if can_recheck_network_conflict(row) and conflict_hosts(row) & departed
            }
            changed.update(
                endpoint
                for (_, endpoint), candidate in batches["dhcp_leases"].items()
                if candidate.descriptor.get("expectedIdentityKey") in reconsider
            )
        if changed:
            # Keep other observations of the same endpoint together for admission.
            changed_hosts = {
                network_host(c.config.resource)
                for now in batches.values()
                for (_, endpoint), c in now.items()
                if endpoint in changed
            }
            peer_hosts = set()
            lease_hosts = {
                c.descriptor.get("expectedIdentityKey"): network_host(c.config.resource)
                for c in batches.get("dhcp_leases", {}).values()
            }
            for row in app.inventory.all():
                if not can_recheck_network_conflict(row):
                    continue
                hosts = conflict_hosts(row)
                hosts.add(lease_hosts.get(row["identityKey"], ""))
                hosts.discard("")
                if hosts & changed_hosts:
                    peer_hosts.update(hosts)
            selected = []
            for name, now in batches.items():
                peers = tuple(
                    c
                    for (_, endpoint), c in now.items()
                    if endpoint in changed or network_host(c.config.resource) in peer_hosts
                )
                if peers:
                    selected.append(Observations(name, peers))
            for provider in app.discovery.providers:
                if provider.name == "configured":
                    peers = tuple(
                        c for c in provider.enumerate() if canonical_resource(c.config.resource) in changed
                    )
                    if peers:
                        selected.append(Observations(provider.name, peers))
            result = app.discovery.scan(
                tuple(selected), preserve_presence=True, scope="device_changes"
            ).result()
            if result["state"] != "complete":
                return
            self.resolved(result)
        with self.lock:
            if generation != self.generation:
                return
            self.previous.update(batches)
            # An instrument can obtain its IP before its HTTP and SCPI services start.
            # Retry that same announcement briefly; a new observation can rearm it.
            announced = {
                network_host(c.config.resource)
                for batch in self.previous.values()
                for c in batch.values()
                if c.source in {"lan", "lease_hint", "dhcp_leases"}
            }
            if "static_addresses" in batches:
                saved = {key[1] for key in batches["static_addresses"]}
                for endpoint, (attempt, _) in tuple(self.retry_static.items()):
                    if endpoint not in saved or (endpoint in static_due and attempt >= 2):
                        self.retry_static.pop(endpoint)
                    elif endpoint in static_due:
                        self.retry_static[endpoint] = (attempt + 1, time.monotonic() + (15, 45)[attempt])
            for host in tuple(self.retry_hosts):
                attempts, _ = self.retry_hosts[host]
                if host not in announced or (host in due and attempts >= 2):
                    del self.retry_hosts[host]
                elif host in due and any(network_host(endpoint) == host for endpoint in changed):
                    self.retry_hosts[host] = (attempts + 1, time.monotonic() + (15, 45)[attempts])
            if removed:
                seen = {key for batch in self.previous.values() for key in batch}
                app.inventory.withdraw_observations(removed - seen, seen)

    def start(self):
        if not self.enabled:
            self.enabled = True
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join()
