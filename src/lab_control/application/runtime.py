from __future__ import annotations

import platform
import re
import sys
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from lab_control.application.config import ConnectionConfig, canonical_resource
from lab_control.application.leases import ProcessLease, ResourceLeases
from lab_control.application.sessions import SessionManager
from lab_control.application.static_addresses import StaticAddressStore
from lab_control.discovery.probe_lifetime import probe_handle
from lab_control.discovery.service import (
    ConfiguredDiscoveryProvider,
    DiscoveryCandidate,
    DiscoveryService,
    Inventory,
    SerialDiscoveryProvider,
    VendorSdkDiscoveryProvider,
    VisaDiscoveryProvider,
)
from lab_control.domain.instruments import DeviceIdentity, ValidationError
from lab_control.domain.workspace import CATEGORY_LABELS, GENERAL, WORKSPACE_MODES
from lab_control.instruments.base import identity_from_scpi
from lab_control.instruments.registry import (
    DEVICE_DEFINITIONS,
    create_adapter,
    normalize_discovery_config,
    recognized_identity,
    requires_manual_connection,
    transport_for,
)
from lab_control.storage.repository import Repository
from lab_control.transport.visa import VisaRuntime

# If a driver cannot confirm closure, keep both handles and the global hardware
# gate alive until process exit. Garbage collection must not release that gate.
_UNRELEASED_RUNTIMES: list[Any] = []
_WAITING_FOR_INPUTS = "已连接，暂无有效输入，等待通道就绪后自动记录"


class ApplicationRuntime:
    def __init__(
        self,
        configurations: tuple[ConnectionConfig, ...] = (),
        *,
        root: Path | None = None,
        hardware: bool = True,
        visa: VisaRuntime | None = None,
    ) -> None:
        from lab_control.storage.repository import application_home

        if not hardware and any(config.transport != "mock" for config in configurations):
            raise ValidationError("Simulation runtime accepts mock transports only")
        if hardware and any(config.transport == "mock" for config in configurations):
            raise ValidationError(
                "Use --mock for simulated configurations; real inventory cannot contain simulation"
            )
        self.hardware = hardware
        self.startup_config_path: Path | None = None
        # Pages share a per-device cache, populated lazily from persistent
        # workspace preferences by the common timing controls.
        self.monitoring_preferences: dict[str, dict[str, Any]] = {}
        from lab_control.storage.runtime import hardware_lock_home

        fixed_runtime_home = hardware_lock_home() if hardware else None
        self.repository = Repository(
            root if hardware else (root or application_home()) / "simulation", simulation=not hardware
        )
        self.process_lease: ProcessLease | None = None
        self.closed = False
        self._close_lock = threading.Lock()
        self._agent_lock = threading.Lock()
        self._agent: Any = None
        self._processing: Any = None
        lock_root = None
        try:
            if hardware:
                # Fixed per-user lock even when LAB_CONTROL_HOME/config changes.
                lock_root = fixed_runtime_home
                # A real runtime is a single process per user.  Opening this
                # compatibility gate shared allowed a GUI and an external
                # PowerShell/CLI launch to enter discovery at the same time;
                # they then collided later on aliases.lock with a misleading
                # identity-probe error.  Keep the process gate exclusive so
                # the second launch fails at the boundary with the holder
                # details, before either process touches an instrument.
                assert lock_root is not None
                self.process_lease = ProcessLease(lock_root, shared=False, legacy_root=application_home())
            self.visa = visa or VisaRuntime()
            self.leases = ResourceLeases(lock_root)
            from lab_control.application.catalog import instrument_category
            from lab_control.storage.workspace_migration import migrate_general_workspace

            self.workspace_migration = migrate_general_workspace(self.repository, instrument_category)
            self.inventory = Inventory(self.repository)
            self.sessions = SessionManager(
                self.leases, self.repository, lambda config: create_adapter(config, self.visa)
            )
            self.configurations = configurations
            from lab_control.discovery.lan import (
                LanDiscoveryProvider,
                LanDiscoverySettings,
                RememberedLanDiscoveryProvider,
                StaticAddressDiscoveryProvider,
                load_lan_settings,
                physical_ipv4_addresses,
            )

            self.lan_settings = (
                load_lan_settings(self.repository.root) if hardware else LanDiscoverySettings()
            )
            self.static_addresses = StaticAddressStore(self.repository)
            self.static_address_provider = StaticAddressDiscoveryProvider(self.static_addresses)
            providers: tuple[Any, ...] = (ConfiguredDiscoveryProvider(configurations, self.inventory),)
            if hardware:
                providers += (
                    VisaDiscoveryProvider(self.visa),
                    SerialDiscoveryProvider(),
                )
                from lab_control.instruments.registry import DEVICE_DEFINITIONS

                providers += tuple(
                    definition.discovery_factory()
                    for definition in DEVICE_DEFINITIONS.values()
                    if definition.discovery_factory is not None
                )
                if self.lan_settings.enabled:
                    from lab_control.discovery.dhcp import DhcpLeaseDiscoveryProvider

                    providers += (
                        LanDiscoveryProvider(self.visa, self.lan_settings),
                        RememberedLanDiscoveryProvider(self.inventory, self.lan_settings),
                        DhcpLeaseDiscoveryProvider(self.inventory, self.lan_settings, include_hints=True),
                    )
                # Explicitly saved endpoints are safe to query even when
                # service advertisement discovery is disabled. The provider
                # only returns exact operator-entered address/port pairs.
                providers += (self.static_address_provider,)
                sdk_groups: dict[tuple[str, str], list[ConnectionConfig]] = {}
                for config in configurations:
                    definition = DEVICE_DEFINITIONS.get(config.adapter)
                    if definition and config.transport in definition.discovery_transports:
                        sdk_groups.setdefault((config.transport, config.sdk_path), []).append(config)
                for definition in DEVICE_DEFINITIONS.values():
                    for transport in definition.discovery_transports:
                        if definition.discovery_enumerator and not any(
                            group[0] == transport for group in sdk_groups
                        ):
                            sdk_groups[(transport, "")] = [
                                ConnectionConfig("ENUMERATION", definition.adapter_id, transport)
                            ]
                providers += tuple(VendorSdkDiscoveryProvider(tuple(group)) for group in sdk_groups.values())
            self.discovery = DiscoveryService(
                providers,
                self.sessions,
                self.leases,
                self.inventory,
                self.probe,
                isolate_native=hardware and visa is None,
                normalize_discovery_config=normalize_discovery_config,
                source_addresses=physical_ipv4_addresses if hardware else None,
            )
            from lab_control.application.monitoring import MonitoringService

            self.monitoring = MonitoringService(self.sessions, self.repository)
            from lab_control.application.record_on_connect import load_devices

            self.record_on_connect = load_devices(self.repository)
            from lab_control.application.bulk_connection import BulkConnectionService

            self.bulk_connection = BulkConnectionService(self)
            from lab_control.application.serial_autoconnect import SerialAutoConnect

            self.serial_autoconnect = SerialAutoConnect(self)
            from lab_control.application.connection_retry import ConnectionRetry

            self.connections = ConnectionRetry(self)
            self.monitoring.settings_sync.on_disconnect = self.connections.settings_failed
            self.monitoring.settings_sync.on_inputs_ready = lambda key, adapter: self._record_after_connect(
                key, adapter, resumed=True
            )
            from lab_control.discovery.changes import DiscoveryChanges

            self.device_changes = DiscoveryChanges(self)
            if hardware:
                from lab_control.discovery.lxi import enrich_candidates

                self.discovery.on_enumeration = self.device_changes.observed
                self.discovery.enrich_candidates = enrich_candidates
                from lab_control.application.network_recovery import NetworkRecovery

                self.network_recovery = NetworkRecovery(self)
                self.sessions.recovery.network_route = self.network_recovery.route
                self.sessions.recovery.verify_move = self.network_recovery.verify_move
                self.sessions.recovery.reassigned = self.network_recovery.reassigned
                self.discovery.on_complete = self.connections.discovered
                self.sessions.recovery.serial_route = self.serial_autoconnect.recovery_route
                self.sessions.recovery.serial_verified = self.serial_autoconnect.verified_route
            from lab_control.application.recording_policy import install_policies

            install_policies(self)
        except Exception as failure:
            # Construction can fail after the scheduler or discovery worker starts.
            # Unwind every resource actually acquired, preserving the original error.
            for name in (
                "connections",
                "bulk_connection",
                "monitoring",
                "discovery",
                "sessions",
                "visa",
                "repository",
                "process_lease",
            ):
                resource = getattr(self, name, None)
                if resource is not None:
                    try:
                        resource.close()
                    except Exception as exc:
                        failure.add_note(f"{name} cleanup failed: {exc}")
            self.closed = True
            raise

    def probe(self, candidate: DiscoveryCandidate) -> tuple[DeviceIdentity, str]:
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        config = candidate.config
        if self.hardware and requires_manual_connection(config.adapter):
            raise ValidationError("该设备需要手动选择串口，扫描只枚举资源")
        definition = DEVICE_DEFINITIONS.get(config.adapter)
        if definition and definition.discovery_enumeration_only:
            raise ValidationError("该型号识别需要切换面板模式，扫描仅枚举资源")
        if definition and definition.readonly_probe:
            return definition.readonly_probe(config), config.adapter
        if definition and definition.discovery_identity:
            if self.hardware:
                from lab_control.application.network_recovery import guard_handshake

                guard_handshake(config, self.inventory.by_resource(config.resource), definition)
            transport = transport_for(config, self.visa)
            with probe_handle(transport):
                transport.open()
                identity = definition.discovery_identity(transport, config)
                recognized, adapter_id = recognized_identity(identity)
                return recognized, adapter_id or config.adapter
        if config.adapter and (
            not candidate.safe_scpi or (definition is not None and definition.identity_requires_adapter)
        ):
            adapter = create_adapter(config, self.visa)
            with probe_handle(adapter):
                return adapter.identify(), config.adapter
        identity_probe = None
        if not config.adapter and candidate.safe_scpi and config.resource.upper().startswith("TCPIP"):
            known = self.inventory.by_resource(config.resource)
            if (
                known
                and known.get("identityKey")
                and not known.get("identityConflict")
                and known.get("discoveryState") != "conflict"
                and canonical_resource(known["config"]["resource"]) == canonical_resource(config.resource)
            ):
                entry = known["candidates"].get(known["config"]["resource"], {})
                if not entry.get("retired") and entry.get("verifiedIdentityKey") == known["identityKey"]:
                    definition = DEVICE_DEFINITIONS.get(known["config"].get("adapter", ""))
                    if self.hardware:
                        from lab_control.application.network_recovery import guard_handshake

                        guard_handshake(config, known, definition)
                    identity_probe = definition.discovery_identity if definition else None
        transport = transport_for(config, self.visa)
        with probe_handle(transport):
            transport.open()
            # A verified address supplies only its identity handshake. The hook
            # receives this fresh config, without past serial, options or limits.
            identity = (
                identity_probe(transport, config)
                if identity_probe
                else identity_from_scpi(transport.query("*IDN?"))
            )
            return recognized_identity(identity)

    def add(self, config: ConnectionConfig) -> str:
        if not self.hardware and config.transport != "mock":
            raise ValidationError("Simulation runtime accepts mock transports only")
        if self.hardware and config.transport == "mock":
            raise ValidationError("Mock resources cannot be added to real inventory")
        return self.inventory.merge(
            DiscoveryCandidate(config, "configured"), "manual", adapter=config.adapter
        )["id"]

    def configure_device(
        self, device_id: str, config: ConnectionConfig, *, expected_record: dict | None = None
    ) -> None:
        """Apply an explicitly selected adapter to an existing inventory row."""
        from lab_control.domain.instruments import DeviceError

        if not self.hardware and config.transport != "mock":
            raise ValidationError("Simulation runtime accepts mock transports only")
        if self.hardware and config.transport == "mock":
            raise ValidationError("Mock resources cannot be added to real inventory")
        with self.discovery.lock, self.connections.condition, self.sessions.lock:
            self._check_connection_admission()
            if self.discovery.future and not self.discovery.future.done():
                raise DeviceError("正在扫描并核验设备，请等待扫描完成后配置适配器", "scan_busy")
            session = self.sessions.sessions.get(device_id)
            if session or self.connections.pending_intent(device_id):
                raise DeviceError("设备正在执行任务，请先停止并断开连接", "task_busy")
            self.inventory.configure(device_id, config, expected_record=expected_record)
            self.repository.audit(
                "device_adapter_configured",
                device_id=device_id,
                resource=config.resource,
                adapter=config.adapter,
                transport=config.transport,
            )

    def connect(
        self,
        device_id: str,
        *,
        configure_acquisition: bool | None = True,
        allow_auto_record: bool = True,
        admission: Callable[[DeviceIdentity | None], None] | None = None,
    ):
        from lab_control.domain.instruments import DeviceError

        # Reserve the session under the scan lock, including enumeration and probe gaps.
        with self.discovery.lock:
            self._check_connection_admission()
            if self.discovery.future and not self.discovery.future.done():
                raise DeviceError("正在扫描并核验设备，请等待扫描完成后连接", "scan_busy")
            return self._connect(
                device_id,
                configure_acquisition=configure_acquisition,
                admission=admission,
                allow_auto_record=allow_auto_record,
            )

    def _check_connection_admission(self) -> None:
        from lab_control.domain.instruments import DeviceError

        if self.sessions.maintenance_active:
            raise DeviceError("安装向导运行期间暂停设备连接，请完成安装并重新检查", "maintenance_busy")
        if self.discovery.closing or self.closed:
            raise DeviceError("程序正在退出", "runtime_closing")
        if self.discovery.connection_batch_active:
            raise DeviceError("正在批量连接，请等待完成或停止连接", "connection_batch_busy")

    def connect_manual_serial(self, adapter: str, port: str) -> tuple[str, Future[DeviceIdentity]]:
        """Open one operator-selected COM port through the normal locked session."""
        from lab_control.domain.instruments import DeviceError

        selected_port = re.fullmatch(r"COM([1-9][0-9]*)", port.strip(), re.I)
        definition = DEVICE_DEFINITIONS.get(adapter)
        if (
            not self.hardware
            or not definition
            or not definition.manual_connection_label
            or selected_port is None
        ):
            raise ValidationError("请选择受支持的手动串口设备和 Windows COM 口")
        config = ConnectionConfig(f"ASRL{selected_port[1]}::INSTR", adapter, "visa")
        with self.discovery.lock:
            self._check_connection_admission()
            if self.discovery.future and not self.discovery.future.done():
                raise DeviceError("正在扫描，请等待扫描完成后连接", "scan_busy")
            if definition.manual_usb_id is not None:
                from dataclasses import replace

                selected = next(
                    (
                        p
                        for p in SerialDiscoveryProvider().enumerate()
                        if p.config.resource.upper() == selected_port[0].upper()
                        and definition.matches_manual_port(p.descriptor)
                    ),
                    None,
                )
                if selected is None:
                    raise DeviceError("当前串口未枚举为所选设备要求的 USB 转接器", "driver_missing")
                config = replace(config, usb_instance_id=selected.config.usb_instance_id)
            if self.leases.owner(config.resource):
                raise DeviceError("该串口已有会话，请先断开", "resource_busy")
            record = self.inventory.by_resource(config.resource)
            if record and (
                record.get("identityKey")
                or record.get("identityConflict")
                or record.get("adapterId", "") not in {"", adapter}
            ):
                raise DeviceError("该串口已登记为其他设备，请核对实际接线", "identity_conflict")
            device_id = self.add(config)
            return device_id, self._connect(device_id, configure_acquisition=False, manual=True)

    def begin_maintenance(self) -> None:
        """Reserve idle hardware admission before an explicitly opened installer."""
        from lab_control.domain.instruments import DeviceError

        monitoring_busy = any(
            s.get("running") or s.get("pending") or s.get("recording")
            for s in self.monitoring.snapshots().values()
        )
        with self.discovery.lock, self.sessions.lock:
            self._check_connection_admission()
            # Discovery.lock is not reentrant; is_scanning acquires it again.
            if (
                (self.discovery.future and not self.discovery.future.done())
                or getattr(self.discovery, "enumeration_active", lambda: False)()
                or self.sessions.sessions
            ):
                raise DeviceError(
                    "请等待扫描完成，停止采集并断开所有设备后再打开安装向导", "maintenance_busy"
                )
            if monitoring_busy:
                raise DeviceError("采集或记录尚未结束", "maintenance_busy")
            self.sessions.maintenance_active = True

    def end_maintenance(self) -> None:
        with self.discovery.lock, self.sessions.lock:
            self.sessions.maintenance_active = False

    def connect_all_discovered(self) -> Future[dict[str, Any]]:
        return self.bulk_connection.start()

    def scan_static_addresses(
        self, ids: tuple[str, ...] | list[str] | set[str], *, retry: bool = False
    ) -> Future[dict[str, Any]]:
        """Run one scan for selected saved addresses without changing other presence state."""
        from lab_control.domain.instruments import DeviceError

        if not self.hardware:
            raise DeviceError("模拟模式不执行真实地址扫描", "unsupported")
        selected = tuple(str(value) for value in ids)
        if not selected:
            raise ValidationError("至少选择一个静态地址")
        provider = self.static_address_provider.for_ids(selected)
        return self.discovery.scan(
            (provider,), preserve_presence=True, scope="address_retry" if retry else "address_list"
        )

    def cancel_connect_all(self) -> None:
        self.bulk_connection.cancel()

    def connection_progress(self) -> dict[str, Any]:
        return self.bulk_connection.snapshot()

    def _connect(
        self,
        device_id: str,
        *,
        configure_acquisition: bool | None = True,
        allow_auto_record: bool = True,
        admission: Callable[[DeviceIdentity | None], None] | None = None,
        manual: bool = False,
    ) -> Future[DeviceIdentity]:
        record = next(item for item in self.inventory.all() if item["id"] == device_id)
        if self.hardware and requires_manual_connection(record["adapterId"]) and not manual:
            raise ValidationError("请从设备总览手动选择此设备的串口")
        from lab_control.discovery.addresses import verified_connection

        if self.hardware:
            config = self.network_recovery.initial_config(record, ConnectionConfig(**record["config"]))
        else:
            config = verified_connection(record)
        if self.hardware and config.transport == "serial" and config.usb_instance_id:
            from lab_control.discovery.serial_routes import policy

            if policy(config.adapter) != "instrument_serial":
                config = self.serial_autoconnect.bridge_route(config)
        from lab_control.application.connection_preferences import qualified_connection

        config, firmware = qualified_connection(record, config, self.repository, self.visa)

        bound = self.hardware and self.network_recovery.follows(record, config)

        def admit(identity: DeviceIdentity | None) -> None:
            if admission:
                admission(identity)
            if bound:
                # The reservation only used the fast lease hint. Validate the physical
                # interface on this device's worker and re-read the lease before setup.
                self.network_recovery.admit(record, config, identity)
            elif self.hardware and identity is None:
                self.network_recovery.check_saved_endpoint(record, config)

        def persist_identity(actual: ConnectionConfig, identity: DeviceIdentity) -> None:
            if bound and record["config"]["resource"] != config.resource:
                self.network_recovery.publish(record, actual, identity)
                return
            moved_bridge = (
                actual.transport == "serial"
                and actual.usb_instance_id
                and actual.resource != record["config"]["resource"]
            )
            self.inventory.merge(
                DiscoveryCandidate(actual, "serial" if moved_bridge else "configured"),
                "connected",
                identity,
                config.adapter,
                session_device_id=device_id,
            )

        future = self.sessions.connect(
            device_id,
            config,
            persist_identity=persist_identity,
            expected_firmware=firmware,
            previous_identity=record.get("identity"),
            auto_route=self.hardware and not record.get("primaryResourceExplicit") and not firmware,
            configure_acquisition=configure_acquisition,
            admission=admit,
        )

        saved: Future[DeviceIdentity] = Future()
        # Opening is already submitted; cancelling this publication cannot cancel I/O.
        saved.set_running_or_notify_cancel()

        def save_identity(completed):
            try:
                identity = completed.result()
                if allow_auto_record:
                    self._record_after_connect(device_id, config.adapter)
                saved.set_result(identity)
            except Exception as exc:
                try:
                    self.repository.audit("connection_failed", device_id=device_id, error=str(exc))
                finally:
                    saved.set_exception(exc)

        future.add_done_callback(save_identity)
        return saved

    def _record_after_connect(self, device_id: str, adapter: str, *, resumed: bool = False) -> None:
        """Defer a first start awaiting verified inputs. Never replay a failed recording."""
        from lab_control.application.record_on_connect import start_recording

        if self.record_on_connect.get(device_id) != adapter:
            return
        with self.monitoring.lock:
            revision = self.monitoring.stop_revision(device_id)
            with self.sessions.lock:
                session = self.sessions.sessions.get(device_id)
                if not session or session.closing or session.config.adapter != adapter:
                    return
                if resumed:
                    pending, session.pending_record_revision = session.pending_record_revision, None
                    if session.last_error == _WAITING_FOR_INPUTS:
                        session.last_error = ""
                    if pending != revision or session.monitoring or session.recording:
                        return
                caps = session.capability_snapshot
                waiting = bool(caps and caps.details.get("acquisition_waiting"))
                if waiting or (
                    session.state == "degraded"
                    and session.connection_error_code in {"timeout", "disconnected"}
                ):
                    if waiting and session.state == "connected":
                        session.last_error = _WAITING_FOR_INPUTS
                    session.pending_record_revision = revision
                    self.sessions.audit.try_record(
                        "record_on_connect_deferred", device_id=device_id, error=session.last_error
                    )
                    return
            start_recording(self, device_id, adapter)

    @staticmethod
    def _slot_name(name: str) -> str:
        name = name.strip()
        if not name or len(name) > 64 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValidationError("槽位名称须为 1～64 个字符，不能包含换行或控制字符")
        return name

    def create_slot(self, category: str, name: str, mode: str = GENERAL) -> str:
        """Create a named slot, or select the existing slot with the same name."""
        if category not in CATEGORY_LABELS or mode not in WORKSPACE_MODES:
            raise ValidationError("Unknown slot category or workspace mode")
        name = self._slot_name(name)
        with self.inventory.lock:
            definitions = self.repository.function_slots.definitions(category, mode)
            for slot, label in definitions.items():
                if label.casefold() == name.casefold():
                    return slot
            slot = f"{category}:custom-{uuid4().hex}"
            definitions[slot] = name
            self.repository.function_slots.save(category, mode, definitions)
            self.repository.audit("slot_created", slot=slot, label=name, mode=mode)
            return slot

    def rename_slot(self, slot: str, name: str, mode: str = GENERAL) -> None:
        category = slot.partition(":")[0]
        if category not in CATEGORY_LABELS or mode not in WORKSPACE_MODES:
            raise ValidationError("Unknown slot category or workspace mode")
        name = self._slot_name(name)
        with self.inventory.lock:
            definitions = self.repository.function_slots.definitions(category, mode)
            if slot not in definitions:
                raise ValidationError("槽位已删除，请重新选择")
            old = definitions[slot]
            if old == name:
                return
            if any(key != slot and label.casefold() == name.casefold() for key, label in definitions.items()):
                raise ValidationError("同类设备已有此槽位名称，请换一个名称")
            definitions[slot] = name
            self.repository.function_slots.save(category, mode, definitions)
            self.repository.audit("slot_renamed", slot=slot, previous_label=old, label=name, mode=mode)

    def delete_slot(self, slot: str, mode: str = GENERAL) -> None:
        from lab_control.domain.instruments import DeviceError

        category = slot.partition(":")[0]
        if category not in CATEGORY_LABELS or mode not in WORKSPACE_MODES:
            raise ValidationError("Unknown slot category or workspace mode")
        # Binding and deletion share this lock, including their persistent writes.
        with self.inventory.lock:
            definitions = self.repository.function_slots.definitions(category, mode)
            if slot not in definitions:
                raise DeviceError("槽位已删除，请重新选择", "slot_changed")
            if any(record.get("slots", {}).get(mode) == slot for record in self.inventory.all()):
                raise DeviceError("该槽位已有设备绑定，请先解除绑定再删除", "slot_conflict")
            label = definitions.pop(slot)
            self.repository.function_slots.delete(category, mode, slot, definitions)
            self.repository.audit("slot_deleted", slot=slot, label=label, mode=mode)

    def bind_slot(
        self, device_id: str, slot: str, mode: str, *, replace_device_id: str | None = None
    ) -> None:
        from lab_control.application.catalog import instrument_category, mode_applicable
        from lab_control.domain.instruments import DeviceError

        with self.sessions.lock, self.inventory.lock:
            for key in (device_id, replace_device_id):
                if key is None:
                    continue
                session = self.sessions.sessions.get(key)
                if session and (
                    session.pending
                    or session.state in {"busy", "connecting"}
                    or session.monitoring
                    or session.controls_locked
                    or session.control_pending
                    or session.control_group
                    or session.closing
                ):
                    raise DeviceError("设备正在执行任务，请停止并等待完成后修改槽位", "task_busy")
            record = next(item for item in self.inventory.all() if item["id"] == device_id)
            if mode not in WORKSPACE_MODES:
                raise ValidationError("Unknown workspace mode")
            if slot and (record.get("identityConflict") or record["discoveryState"] == "conflict"):
                raise DeviceError("设备身份冲突，请先核对", "identity_conflict")
            category = instrument_category(record)
            if slot and (
                not mode_applicable(record, mode)
                or slot not in self.repository.function_slots.definitions(category, mode)
            ):
                raise ValidationError("Slot category or mode is incompatible with this instrument")
            self.inventory.bind_slot(device_id, slot, mode, replace_device_id=replace_device_id)
            self.repository.audit(
                "slot_changed",
                device_id=device_id,
                slot=slot,
                mode=mode,
                replaced_device_id=replace_device_id,
            )

    def select_resource(self, device_id: str, resource: str, *, follow_address: bool = False) -> None:
        from lab_control.domain.instruments import DeviceError

        with self.discovery.lock, self.sessions.lock:
            self._check_connection_admission()
            if self.discovery.future and not self.discovery.future.done():
                raise DeviceError("正在扫描并核验设备，请等待扫描完成后选择连接", "scan_busy")
            if device_id in self.sessions.sessions:
                raise DeviceError("Disconnect before changing the primary resource", "resource_busy")
            self.inventory.select_resource(device_id, resource, follow_address=follow_address)

    def diagnostics(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "python": sys.version,
            "platform": platform.platform(),
            "root": str(self.repository.root),
            "profiles": len(self.configurations),
            "audit_errors": self.repository.audit_sink.failures(),
        }
        try:
            result["visa"] = str(self.visa.manager.visalib)
            library_path = str(self.visa.manager.visalib.library_path)
            result["visa_checks"] = {"path": library_path, "hardware_accepted": False}
            if sys.platform == "win32" and Path(library_path).is_file():
                from lab_control.application.environment import pe_bits

                result["visa_checks"]["bits"] = pe_bits(Path(library_path))
            result["visa_checks"]["functions"] = {
                name: hasattr(self.visa.manager.visalib, name)
                for name in ("viOpenDefaultRM", "viOpen", "viRead", "viWrite", "viClose")
            }
        except Exception as exc:
            result["visa"] = {"error": str(exc), "action": "Install a matching 64-bit VISA runtime"}
        import serial

        result["serial"] = serial.VERSION
        from lab_control.application.environment import dependency_diagnostics

        result["dependencies"] = dependency_diagnostics(self.configurations)
        return result

    def close(self) -> None:
        # GUI shutdown and owner cleanup can overlap while slow reads drain.
        # The second caller must await the same cleanup, not close workers twice.
        with self._close_lock:
            self._close_once()

    @property
    def processing(self):
        with self._agent_lock:
            if self.closed:
                raise RuntimeError("Runtime is closed")
            if self._processing is None:
                from lab_control.application.processing import ProcessingService

                self._processing = ProcessingService(self.repository, self._recording_path_active)
            return self._processing

    def _recording_path_active(self, folder: Path) -> bool:
        with self.sessions.lock:
            recordings = list(self.sessions.recordings)
        with self.monitoring.lock:
            recordings.extend(self.monitoring.recordings)
        return any(
            not recording.finished.done()
            and (recording.folder == folder or folder in recording.folder.parents)
            for recording in recordings
        )

    @property
    def agent(self):
        with self._agent_lock:
            if self.closed:
                raise RuntimeError("Runtime is closed")
            if self._agent is None:
                from lab_control.application.agents.service import AgentService

                self._agent = AgentService(self)
            return self._agent

    def _close_once(self) -> None:
        if self.closed:
            return
        with self.discovery.lock:
            self.discovery.closing = True
        errors = []
        agent = getattr(self, "_agent", None)
        if agent is not None:
            try:
                agent.close()
            except Exception as exc:
                errors.append(exc)
        for resource in (
            getattr(self, "_processing", None),
            getattr(self, "device_changes", None),
            getattr(self, "serial_autoconnect", None),
            self.bulk_connection,
            self.connections,
            self.monitoring,
            self.discovery,
            self.sessions,
            self.visa,
            self.repository,
            self.process_lease,
        ):
            if resource is not None:
                uncertain = bool(
                    getattr(self.sessions, "sessions", {})
                    or getattr(self.discovery, "unreleased_probes", {})
                    or getattr(self.discovery, "enumeration_active", lambda: False)()
                )
                if (
                    uncertain
                    and getattr(self, "hardware", False)
                    and (resource is self.visa or resource is self.process_lease)
                ):
                    if not any(runtime is self for runtime in _UNRELEASED_RUNTIMES):
                        _UNRELEASED_RUNTIMES.append(self)
                    continue
                if resource is self.repository and agent is not None:
                    try:
                        agent.finalize_close()
                    except Exception as exc:
                        errors.append(exc)
                try:
                    if resource is self.process_lease and getattr(self, "hardware", False):
                        from lab_control.application.recording_policy import release_policies

                        release_policies(self)
                    resource.close()
                except Exception as exc:
                    errors.append(exc)
        self.closed = True
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(f"Additional cleanup failure: {secondary}")
            raise errors[0]

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, exc_value, _traceback):
        try:
            self.close()
        except Exception as cleanup_error:
            if exc_value is None:
                raise
            exc_value.add_note(f"Runtime cleanup failed: {cleanup_error}")
            for note in getattr(cleanup_error, "__notes__", ()):
                exc_value.add_note(note)
