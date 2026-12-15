from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

from lab_control.application.config import canonical_resource
from lab_control.domain.connections import ConnectionConfig, network_host
from lab_control.domain.instruments import DeviceError
from lab_control.file_lease import FileLease as FileLease


def connection_claims(config: ConnectionConfig) -> tuple[str, ...]:
    """The same endpoint/asset claims apply to sessions and discovery handles."""
    return (
        config.resource,
        *config.aliases,
        *(("USBPNP::" + config.usb_instance_id,) if config.usb_instance_id else ()),
        *((config.data_resource,) if config.data_resource else ()),
        *((f"asset:{config.adapter}:{config.expected_serial}",) if config.expected_serial else ()),
    )


class ResourceLeases:
    """Atomic ownership shared by connecting sessions and temporary probes."""

    def __init__(self, root: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._owners: dict[str, str] = {}
        self._shared_unknown_owners: set[str] = set()
        self.root = root
        self._files: dict[str, dict[str, FileLease]] = {}

    @staticmethod
    def keys(resources: tuple[str, ...]) -> set[str]:
        keys = {canonical_resource(item) for item in resources}
        for raw in resources:
            # Parse the original resource first. Canonical SOCKET keys discard
            # the scheme and splitting a VISA IPv6 literal on "::" loses its suffix.
            if endpoint := network_host(raw):
                keys.add("HOST:" + endpoint.rstrip(".").upper())
            elif match := re.fullmatch(r"SOCKET:([^:]+):\d+", canonical_resource(raw)):
                keys.add("HOST:" + match[1].rstrip("."))
        return keys

    def conflicts(self, resources: tuple[str, ...]) -> set[str]:
        with self._lock:
            return {self._owners[key] for key in self.keys(resources) if key in self._owners}

    def owns_resources(self, owner: str) -> bool:
        with self._lock:
            return owner in self._owners.values() or owner in self._files

    def holds_all(self, owner: str, resources: tuple[str, ...]) -> bool:
        with self._lock:
            keys = self.keys(resources)
            return all(self._owners.get(key) == owner for key in keys) and (
                self.root is None or keys.issubset(self._files.get(owner, {}))
            )

    def probes_active(self) -> bool:
        with self._lock:
            return bool(self._shared_unknown_owners or self.owner("discovery:unknown_alias"))

    def acquire(self, owner: str, resources: tuple[str, ...], *, identified: bool = False) -> None:
        with self._lock:
            keys = self.keys(resources)
            unknown_alias = canonical_resource("discovery:unknown_alias")
            if unknown_alias in keys:
                if identified and unknown_alias in self._owners and self._owners[unknown_alias] != owner:
                    raise DeviceError("Resource is owned by another session or probe", "resource_busy")
                if not identified and (unknown_alias in self._owners or self._shared_unknown_owners):
                    raise DeviceError("Resource is owned by another session or probe", "resource_busy")
            if any(
                key != unknown_alias and key in self._owners and self._owners[key] != owner for key in keys
            ):
                raise DeviceError("Resource is owned by another session or probe", "resource_busy")
            pending: dict[str, FileLease] = {}
            if self.root is not None:
                held = self._files.get(owner, {})
                try:
                    if not held:
                        # Unknown aliases/probes exclude every active session. Known assets
                        # share this gate, but have exclusive endpoint and serial claims.
                        pending["gate"] = FileLease(self.root / "devices" / "aliases.lock", shared=identified)
                    exclusive_keys = keys - held.keys()
                    if identified:
                        # The shared aliases gate above represents this
                        # sentinel; an additional exclusive hash lock would
                        # accidentally serialize all safe probes again.
                        exclusive_keys.discard(unknown_alias)
                    for key in sorted(exclusive_keys):
                        name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
                        pending[key] = FileLease(self.root / "devices" / name)
                except Exception:
                    for lease in reversed(tuple(pending.values())):
                        lease.close()
                    raise
                self._files.setdefault(owner, {}).update(pending)
            # Confirmed/safe probes share the unknown-alias gate. Its shared
            # OS lease still blocks an unconfirmed probe, while endpoint and
            # explicit aliases remain exclusive in this owner map.
            owned_keys = keys - ({unknown_alias} if identified else set())
            self._owners.update(dict.fromkeys(owned_keys, owner))
            if identified and unknown_alias in keys:
                self._shared_unknown_owners.add(owner)

    def owner(self, resource: str) -> str | None:
        with self._lock:
            return self._owners.get(canonical_resource(resource))

    def release_resources(self, owner: str, resources: set[str]) -> None:
        """Release only the replaced endpoint claims, retaining the session and identity gates."""
        with self._lock:
            files = self._files.get(owner, {})
            for key in resources:
                if self._owners.get(key) != owner:
                    continue
                if key in files:
                    files[key].close()
                    del files[key]
                del self._owners[key]

    def release(self, owner: str) -> None:
        with self._lock:
            # A failed OS close must not make the ownership map advertise a free resource.
            files = self._files.get(owner, {})
            errors = []
            for key, lease in reversed(tuple(files.items())):
                try:
                    lease.close()
                    del files[key]
                except Exception as exc:
                    errors.append(exc)
            if errors:
                for secondary in errors[1:]:
                    errors[0].add_note(f"Additional lease release failure: {secondary}")
                raise errors[0]
            self._files.pop(owner, None)
            self._owners = {key: value for key, value in self._owners.items() if value != owner}
            self._shared_unknown_owners.discard(owner)


class ProcessLease(FileLease):
    """Shared compatibility gate; exclusive by default for legacy/maintenance callers."""

    def __init__(self, root: Path, *, shared: bool = False, legacy_root: Path | None = None) -> None:
        self._legacy: FileLease | None = None
        super().__init__(root / "hardware.lock", shared=shared, code="process_busy")
        try:
            if legacy_root is not None and legacy_root.resolve() != root.resolve():
                legacy_path = legacy_root / "hardware.lock"
                # AppData redirection can expose one physical file through two
                # different resolved paths. Never lock that file twice ourselves.
                if not legacy_path.exists() or not os.path.samefile(self.path, legacy_path):
                    self._legacy = FileLease(legacy_path, shared=shared, code="process_busy")
        except Exception:
            super().close()
            raise
        if not shared:
            self._clear_redirected_owner_metadata()

    def close(self) -> None:
        if self._legacy is not None:
            self._legacy.close()
        super().close()

    def _clear_redirected_owner_metadata(self) -> None:
        """Remove an advisory file left in another AppData view after a clean claim.

        The byte-range lock is authoritative.  This runs only after this
        process has acquired the canonical lock, so a live legacy process
        cannot have its advisory metadata removed while it still owns it.
        """
        if self._owner_metadata is None:
            return
        logical_root = Path(
            os.environ.get("LAB_CONTROL_HOME")
            or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LabControl"
        )
        logical_lock = logical_root / "hardware.lock"
        logical_metadata = logical_lock.with_suffix(logical_lock.suffix + ".owner.json")
        if logical_metadata == self._owner_metadata or not logical_metadata.exists():
            return
        try:
            if os.path.samefile(logical_lock, self.path):
                logical_metadata.unlink(missing_ok=True)
        except OSError:
            # Advisory cleanup must never turn a successfully acquired lock
            # into a failed hardware launch.
            return
