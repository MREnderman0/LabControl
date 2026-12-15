from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, TypeVar
from uuid import uuid4

from lab_control.application.acquisition_pipeline import validate_cadence
from lab_control.application.acquisition_recovery import (
    AcquisitionRecovery,
    Recovery,
    identify_for_connection,
)
from lab_control.application.config import ConnectionConfig
from lab_control.application.leases import ResourceLeases, connection_claims
from lab_control.application.recorded_acquisition import RecordedAcquisitionRunner
from lab_control.application.recordings import retain_recording
from lab_control.application.session_operations import SessionOperations
from lab_control.domain.connections import network_host
from lab_control.domain.instruments import (
    AcquisitionRequest,
    ApplyResult,
    CapabilitySnapshot,
    ControlUpdate,
    DeviceCommand,
    DeviceError,
    DeviceIdentity,
    InstrumentAdapter,
    MeasurementBatch,
    ParameterReading,
    ResourceCleanupError,
    jsonable,
    utc_now,
)
from lab_control.domain.recording import RecordingError
from lab_control.domain.workspace import GENERAL
from lab_control.storage.audit import AuditSink
from lab_control.storage.recording import Recording
from lab_control.storage.repository import Repository
from lab_control.transport.diagnostics import AcquisitionStatistics

if TYPE_CHECKING:
    from lab_control.application.monitoring_state import MonitorTask

_Result = TypeVar("_Result")


def _accepted_result(worker: Future[_Result]) -> Future[_Result]:
    """Keep accepted I/O and its cleanup observable even before the worker starts."""
    result: Future[_Result] = Future()
    result.set_running_or_notify_cancel()

    def completed(future: Future[_Result]) -> None:
        try:
            value = future.result()
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(value)

    worker.add_done_callback(completed)
    return result


@dataclass(frozen=True)
class SettingsFrame:
    session_id: str
    configuration_version: int
    sequence: int
    received_at: float
    reading: ParameterReading


@dataclass
class DeviceSession:
    device_id: str
    config: ConnectionConfig
    worker: ThreadPoolExecutor
    session_id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "connecting"
    identity: DeviceIdentity | None = None
    adapter: InstrumentAdapter | None = None
    cleanup_handle: Any = None
    cleanup_only: bool = False
    cleanup_claims: set[str] = field(default_factory=set)
    detached_host: str = ""
    route_mac: str = ""
    resource_state: str = "held"
    active_task: str = ""
    background_read: bool = False
    pending: int = 0
    last_status: dict[str, Any] = field(default_factory=dict)
    last_error: str = ""
    connection_error_code: str = ""
    connection_managed: bool = False
    reconnect_admission: Callable[[DeviceIdentity | None], None] | None = field(default=None, repr=False)
    stop: threading.Event = field(default_factory=threading.Event)
    stream_future: Future[Any] | None = None
    closing: bool = False
    monitoring: bool = False
    monitor_owner: MonitorTask | None = field(default=None, repr=False, compare=False)
    recording: bool = False
    configuration_version: int = 0
    control_pending: int = 0
    single_capture: Any = None
    settings: dict[tuple[int, str], ParameterReading] = field(default_factory=dict)
    frames: dict[tuple[int, str], SettingsFrame] = field(default_factory=dict)
    last_applied: dict[int, tuple[str, ApplyResult]] = field(default_factory=dict)
    read_sequence: int = 0
    control_group: bool = False
    capability_snapshot: CapabilitySnapshot | None = None
    acquisition_statistics: AcquisitionStatistics = field(default_factory=AcquisitionStatistics)
    acquisition_preparation: dict[str, Any] = field(default_factory=dict)
    acquisition_setup_enabled: bool = False
    acquisition_setup_pending: bool = False
    acquisition_setup_failure: str = ""
    pending_record_revision: int | None = None
    auto_record_error: str = ""
    direct_recording: Recording | None = None
    recovery: Recovery | None = None

    @property
    def controls_locked(self) -> bool:
        return self.recording or self.active_task == "continuous_acquisition" or self.recovery is not None


class SessionManager:
    def __init__(
        self,
        leases: ResourceLeases,
        repository: Repository,
        factory: Callable[[ConnectionConfig], InstrumentAdapter],
    ) -> None:
        self.leases, self.repository, self.factory = leases, repository, factory
        self.audit = getattr(repository, "audit_sink", None) or AuditSink(
            lambda event, **details: repository.audit(event, **details)
        )
        self.sessions: dict[str, DeviceSession] = {}
        self.lock = threading.RLock()
        self.listeners: list[Callable[[dict[str, Any]], None]] = []
        self.recordings: list[Recording] = []
        self.maintenance_active = False
        self._closing = False
        self._closed = False
        self._close_lock = threading.Lock()
        self.operations = SessionOperations(self)
        self.acquisition_runner = RecordedAcquisitionRunner(self)
        self.recovery = AcquisitionRecovery(self)

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self.lock:
            self.listeners.append(callback)

        def unsubscribe() -> None:
            with self.lock:
                if callback in self.listeners:
                    self.listeners.remove(callback)

        return unsubscribe

    def emit(self, event: str, device_id: str, **payload: Any) -> None:
        with self.lock:
            listeners = tuple(self.listeners)
        message = {"event": event, "device_id": device_id, "timestamp": utc_now(), **payload}
        for listener in listeners:
            try:
                listener(message)
            except Exception as exc:
                self.audit.try_record("listener_error", error=str(exc))

    def snapshots(self, device_id: str | None = None) -> tuple[dict[str, Any], ...]:
        with self.lock:
            return tuple(
                {
                    "stableDeviceId": item.device_id,
                    "sessionId": item.session_id,
                    "resource": item.config.resource,
                    "adapterId": item.config.adapter,
                    "recordingState": item.direct_recording.snapshot() if item.direct_recording else {},
                    "connectionState": item.state,
                    "resourceReleaseState": item.resource_state,
                    "activeTask": item.active_task,
                    "backgroundRead": item.background_read,
                    "pending": item.pending,
                    "lastStatus": dict(item.last_status),
                    "lastError": item.last_error,
                    "autoRecordError": item.auto_record_error,
                    "connectionErrorCode": item.connection_error_code,
                    "identity": jsonable(item.identity),
                    "monitoring": item.monitoring,
                    "recording": item.recording,
                    "recovery": item.recovery.snapshot() if item.recovery else {},
                    "controlsLocked": item.controls_locked,
                    "acquisitionPreparation": deepcopy(item.acquisition_preparation),
                    "configurationVersion": item.configuration_version,
                    "controlPending": item.control_pending,
                    "controlGroup": item.control_group,
                    "readSequence": item.read_sequence,
                    "capabilityVersion": item.capability_snapshot.version if item.capability_snapshot else 0,
                    "capabilityStale": item.capability_snapshot.stale if item.capability_snapshot else True,
                    "capabilityDetails": item.capability_snapshot.details if item.capability_snapshot else {},
                    "managesMonitorInput": callable(getattr(item.adapter, "prepare_monitor_input", None)),
                    "supportsLiveAcquisition": bool(
                        getattr(item.adapter, "supports_live_acquisition", False)
                    ),
                    "supportsStreamAcquisition": bool(
                        getattr(item.adapter, "supports_stream_acquisition", False)
                    ),
                    "acquisitionStatistics": item.acquisition_statistics.snapshot(),
                }
                for item in self.sessions.values()
                if device_id is None or item.device_id == device_id
            )

    def capability_snapshot(self, device_id: str) -> CapabilitySnapshot | None:
        with self.lock:
            session = self.sessions.get(device_id)
            return session.capability_snapshot if session else None

    def readback_frames(self, device_id: str) -> dict[tuple[int, str], SettingsFrame]:
        """Frames are immutable snapshots; callers must not mutate their reading values."""
        with self.lock:
            session = self.sessions.get(device_id)
            return dict(session.frames) if session else {}

    def last_applied(self, device_id: str, channel: int) -> ApplyResult | None:
        """Last confirmed command on a channel in this connection, never a current setpoint."""
        with self.lock:
            session = self.sessions.get(device_id)
            if session is None or session.state not in {"connected", "busy"}:
                return None
            receipt = session.last_applied.get(channel)
            if receipt is None or receipt[0] != session.session_id:
                return None
            return deepcopy(receipt[1])

    def _cache_readings(self, session: DeviceSession, readings: tuple[ParameterReading, ...]) -> None:
        with self.lock:
            for reading in readings:
                reading = replace(reading, value=deepcopy(reading.value))
                key = (reading.channel, reading.operation)
                previous = session.frames.get(key)
                received_at = (
                    previous.received_at
                    if reading.source == "control_cache"
                    and previous
                    and previous.reading.timestamp == reading.timestamp
                    else time.monotonic()
                )
                session.settings[key] = reading
                session.read_sequence += 1
                session.frames[key] = SettingsFrame(
                    session.session_id,
                    session.configuration_version,
                    session.read_sequence,
                    received_at,
                    reading,
                )

    def set_control_group(self, device_id: str, active: bool) -> None:
        with self.lock:
            session = self.sessions.get(device_id)
            if session:
                if active and (session.controls_locked or session.single_capture):
                    raise DeviceError("采集中参数已锁定，请先停止采集或记录", "task_busy")
                if active and (
                    self._closing or session.closing or session.state not in {"connected", "busy"}
                ):
                    raise DeviceError("设备连接不可用，请先重连", "disconnected")
                session.control_group = active

    def try_submit_idle(
        self,
        device_id: str,
        operation: str,
        argument: Any = None,
        *,
        quiet: bool = False,
        monitor_owner: MonitorTask | None = None,
        before_io: Callable[[DeviceSession], None] | None = None,
    ) -> Future[Any] | None:
        """Atomically reserve an idle worker; background jobs never form a queue."""
        if operation not in {"read_settings", "observe", "acquire"}:
            raise ValueError("Idle submissions must be reads")
        with self.lock:
            session = self.sessions.get(device_id)
            if (
                self._closing
                or session is None
                or session.closing
                or session.pending
                or session.control_group
                or (quiet and (session.monitoring or session.recording))
                or (monitor_owner is not None and session.monitor_owner is not monitor_owner)
                or (session.controls_locked and (operation == "read_settings" or monitor_owner is None))
                or session.state not in {"connected", "busy"}
                or (session.stream_future and not session.stream_future.done())
            ):
                return None
            reserve_control = operation == "acquire" and monitor_owner is None
            if reserve_control:
                session.control_pending += 1
            session.pending += 1
            session.background_read = quiet and operation == "read_settings"
            return _accepted_result(
                session.worker.submit(
                    self._execute,
                    session,
                    operation,
                    argument,
                    quiet=quiet,
                    control_reserved=reserve_control,
                    scheduled_observation=monitor_owner is not None,
                    submitted_at=time.perf_counter(),
                    before_io=before_io,
                )
            )

    def _refresh_capabilities(
        self, session: DeviceSession, *, query: bool = True, changed_only: bool = False
    ) -> CapabilitySnapshot:
        from lab_control.application.controls import control_capabilities

        adapter = session.adapter
        if adapter is None or session.identity is None:
            raise DeviceError("No connected adapter", "disconnected")
        previous = session.capability_snapshot
        error = ""
        failure = None
        if query:
            try:
                refresh = getattr(adapter, "refresh_capabilities", None)
                if refresh:
                    refresh()
            except Exception as exc:
                error, failure = str(exc), exc
        error = error or getattr(adapter, "capability_error", "")
        schema = adapter.capabilities()
        channel_schema = getattr(adapter, "capabilities_for_channel", None)
        snapshot = CapabilitySnapshot(
            session.identity,
            {
                channel: control_capabilities(
                    session.config, channel, channel_schema(channel) if channel_schema else schema
                )
                for channel in schema.channels
            },
            tuple(getattr(adapter, "detected_options", ()) or session.config.options),
            {
                **getattr(adapter, "capability_details", {}),
                "configured_options": list(session.config.options),
                **(
                    {"single_acquisition": callable(getattr(adapter, "single_acquisition", None))}
                    if schema.category == "oscilloscope"
                    else {}
                ),
                **(
                    {"capability_revision": adapter.capability_revision}
                    if hasattr(adapter, "capability_revision")
                    else {}
                ),
            },
            version=previous.version + 1 if previous else 1,
            stale=bool(error),
            error=error,
        )
        if (
            changed_only
            and previous
            and (snapshot.channels, snapshot.options, snapshot.details, snapshot.stale, snapshot.error)
            == (previous.channels, previous.options, previous.details, previous.stale, previous.error)
        ):
            return previous
        with self.lock:
            session.capability_snapshot = snapshot
        self.audit.try_record("capabilities_refreshed", device_id=session.device_id, snapshot=snapshot)
        if failure:
            raise failure
        return snapshot

    def connect(
        self,
        device_id: str,
        config: ConnectionConfig,
        *,
        expected_firmware: str = "",
        previous_identity: dict[str, Any] | None = None,
        auto_route: bool = False,
        configure_acquisition: bool | None = True,
        admission: Callable[[DeviceIdentity | None], None] | None = None,
        persist_identity: Callable[[ConnectionConfig, DeviceIdentity], None] | None = None,
    ) -> Future[DeviceIdentity]:
        # Reservation and worker submission are one admission transaction. Close
        # must not drain the worker in the gap before opening has been queued.
        with self.lock:
            return self._connect_locked(
                device_id,
                config,
                expected_firmware=expected_firmware,
                previous_identity=previous_identity,
                auto_route=auto_route,
                configure_acquisition=configure_acquisition,
                admission=admission,
                persist_identity=persist_identity,
            )

    def _connect_locked(
        self,
        device_id: str,
        config: ConnectionConfig,
        *,
        expected_firmware: str,
        previous_identity: dict[str, Any] | None,
        auto_route: bool,
        configure_acquisition: bool | None,
        admission: Callable[[DeviceIdentity | None], None] | None = None,
        persist_identity: Callable[[ConnectionConfig, DeviceIdentity], None] | None = None,
    ) -> Future[DeviceIdentity]:
        with self.lock:
            if self._closing:
                raise DeviceError("Session manager is closing", "runtime_closing")
            if self.maintenance_active:
                raise DeviceError("安装向导运行期间暂停连接", "maintenance_busy")
            if self.leases.probes_active():
                raise DeviceError(
                    "Identity probe is using an unconfirmed physical resource; retry after scan",
                    "resource_busy",
                )
            if device_id in self.sessions:
                raise DeviceError(
                    "Device already has a session; disconnect explicitly first", "resource_busy"
                )
            from lab_control.instruments.registry import DEVICE_DEFINITIONS

            definition = DEVICE_DEFINITIONS.get(config.adapter)
            if config.expected_serial and definition and definition.canonical_serial:
                config = replace(config, expected_serial=definition.canonical_serial(config.expected_serial))
            resources = connection_claims(config)
            # An explicit adapter/resource pair is safe to open alongside another
            # selected device even when the model protocol cannot report a serial
            # number (JW8105 is one such model).  The endpoint, aliases and any
            # configured asset serial remain exclusive below; the shared gate only
            # prevents an unconfirmed discovery probe from racing active sessions.
            known = bool(config.adapter)
            self.leases.acquire(device_id, resources, identified=known)
            session = DeviceSession(
                device_id, config, ThreadPoolExecutor(max_workers=1, thread_name_prefix="instrument")
            )
            self.sessions[device_id] = session

        def opening() -> DeviceIdentity:
            try:
                if admission:
                    admission(None)
                adapter = self.factory(config)
                session.adapter = adapter
                previous = DeviceIdentity(**previous_identity) if previous_identity else None
                identity = identify_for_connection(adapter, previous)
                # A model-only protocol may use the configured serial as an asset
                # label. It can never replace a previously verified hardware ID.
                asset_label = not identity.serial and identity.confidence in {
                    "model_only",
                    "model",
                    "manual_protocol",
                    "protocol_only",
                }
                if (
                    config.expected_serial
                    and config.expected_serial != identity.serial
                    and (not asset_label or configure_acquisition is None)
                ):
                    raise DeviceError(
                        "Configured serial differs from connected instrument", "identity_conflict"
                    )
                if previous and previous.key and identity.key != previous.key:
                    raise DeviceError("设备身份缺失或与已核验身份不一致", "identity_conflict")
                if expected_firmware and identity.firmware != expected_firmware:
                    raise DeviceError("Firmware differs from transport qualification", "qualification_stale")
                if admission:
                    admission(identity)
                if identity.key:
                    self.leases.acquire(
                        device_id, (f"identity:{identity.key}", f"asset:{config.adapter}:{identity.serial}")
                    )
                # A model may report a different active protocol on this same
                # host. Switch once, before any initialization or setting write.
                suggest = getattr(adapter, "active_connection", None)
                if (
                    auto_route
                    and identity.key
                    and previous
                    and previous.key == identity.key
                    and callable(suggest)
                ):
                    route = suggest()
                    if route is not None:
                        from lab_control.domain.connections import network_host

                        host = network_host(config.resource)
                        if (
                            not host
                            or network_host(route.resource) != host
                            or route.adapter != config.adapter
                        ):
                            raise DeviceError("协议切换目标与原设备不一致", "identity_conflict")
                        if admission:
                            admission(None)
                        self.leases.acquire(device_id, connection_claims(route))
                        self._close_adapter(session)
                        adapter = self.factory(route)
                        session.adapter = adapter
                        verified = identify_for_connection(adapter, identity)
                        if (
                            verified.key != identity.key
                            or verified.firmware_reference != identity.firmware_reference
                        ):
                            raise DeviceError("新接口的身份或固件与原设备不一致", "identity_conflict")
                        if admission:
                            admission(verified)
                        identity = verified
                        with self.lock:
                            session.config = route
                        self.audit.try_record(
                            "connection_protocol_selected", device_id=device_id, transport=route.transport
                        )
                bind_state = getattr(adapter, "bind_control_state", None)
                if callable(bind_state):
                    # Optional model-owned journal. Bind only after identity validation;
                    # the hook must not perform device I/O or replay saved commands.
                    state_key = f"device-control-state/{device_id}"
                    bind_state(
                        lambda: self.repository.load_workspace(state_key),
                        lambda value: self.repository.save_workspace(state_key, value),
                    )
                prepare = getattr(adapter, "prepare_acquisition", None)
                session.acquisition_setup_pending = configure_acquisition is None and callable(prepare)
                session.acquisition_setup_enabled = configure_acquisition is True
                if configure_acquisition and callable(prepare):
                    # Explicit connection only, after identity/ownership checks;
                    # discovery and read-only hardware preflight never run setup.
                    try:
                        prepare()
                    except Exception:
                        session.connection_error_code = "recovery_initialization_failed"
                        raise
                    finally:
                        session.acquisition_preparation = deepcopy(
                            getattr(adapter, "acquisition_preparation", {})
                        )
                        self.audit.try_record(
                            "acquisition_prepared",
                            device_id=device_id,
                            result=session.acquisition_preparation,
                        )
                with self.lock:
                    session.identity = identity
                state = "connected"
                try:
                    self._refresh_capabilities(session)
                except Exception as exc:
                    if getattr(exc, "code", "") == "remote_interface_mismatch":
                        raise
                    session.last_error = "能力读取失败：" + str(exc)
                    if getattr(exc, "code", "") in {"timeout", "disconnected"}:
                        state = "degraded"
                        session.connection_error_code = getattr(exc, "code", "device_error")
                if persist_identity:
                    persist_identity(session.config, identity)
                with self.lock:
                    session.state = state
                self.audit.try_record(
                    "connected", device_id=device_id, identity=identity, config=session.config
                )
                self.emit("connected", device_id, identity=jsonable(identity))
                return identity
            except Exception as exc:
                if definition and definition.discovery_enumeration_only and session.adapter is not None:
                    warning = "连接需切换面板控制模式，失败后仅关闭本地句柄，面板状态未确认"
                    exc.add_note(warning)
                    self.audit.try_record("control_release_failed", device_id=device_id, error=warning)
                with self.lock:
                    session.identity = session.capability_snapshot = None
                try:
                    if isinstance(exc, ResourceCleanupError):
                        # The factory could not return an adapter, but still
                        # owns a partially opened transport. Do not drop it or
                        # automatically retry a failed close here.
                        session.cleanup_handle = exc.resource
                        raise exc
                    self._close_adapter(session)
                    with self.lock:
                        self.leases.release(device_id)
                        session.resource_state = "released"
                except Exception as cleanup_error:
                    with self.lock:
                        session.resource_state = "release_unconfirmed"
                    exc.add_note(f"Adapter/resource cleanup failed: {cleanup_error}")
                    self.audit.try_record("cleanup_failed", device_id=device_id, error=str(cleanup_error))
                with self.lock:
                    session.state = "error"
                    if not session.connection_error_code:
                        session.connection_error_code = getattr(exc, "code", "device_error")
                    session.last_error = "\n".join((str(exc), *getattr(exc, "__notes__", ())))
                self.emit("error", device_id, error=session.last_error)
                raise

        return _accepted_result(session.worker.submit(opening))

    def discovery_blockers(self) -> set[str]:
        """Called under the session lock while reserving a discovery handle."""
        with self.lock:
            return {
                device_id
                for device_id, session in self.sessions.items()
                if getattr(session, "resource_state", "held") != "released"
                or session.adapter is not None
                or session.closing
                or self.leases.owns_resources(device_id)
            }

    def _close_adapter(self, session: DeviceSession, *, local_only: bool = True) -> None:
        for attribute in ("adapter", "cleanup_handle"):
            handle = getattr(session, attribute)
            if handle is None:
                continue
            try:
                close = getattr(handle, "close_local", handle.close) if local_only else handle.close
                close()
            except Exception:
                with self.lock:
                    session.resource_state = "release_unconfirmed"
                raise
            with self.lock:
                setattr(session, attribute, None)

    def submit_single(self, device_id, job, *, before_io=None):
        with self.lock:
            session = self.sessions[device_id]
            if (
                session.single_capture
                or session.control_group
                or session.control_pending
                or session.controls_locked
            ):
                raise DeviceError("已有采集、记录或参数操作正在进行", "task_busy")
            if not callable(getattr(session.adapter, "single_acquisition", None)):
                raise DeviceError("当前设备未提供 Single", "unsupported")
            session.single_capture = job
            try:
                future = self.submit(device_id, "single", job, before_io=before_io)
            except BaseException:
                session.single_capture = None
                raise

            def release(_):
                with self.lock:
                    if session.single_capture is job:
                        session.single_capture = None

            future.add_done_callback(release)
            return future

    def is_safe_stop(self, session: DeviceSession, operation: str, argument: Any) -> bool:
        """Only a declared stop on the currently owned live handle can bypass stale ranges."""
        if operation != "apply" or not isinstance(argument, DeviceCommand) or session.adapter is None:
            return False
        snapshot = session.capability_snapshot
        if snapshot is None or argument.channel not in snapshot.channels:
            return False
        try:
            cap = snapshot.channels[argument.channel].get(argument.operation)
            cap.validate(argument.parameters)
            return cap.safe_stop and self.leases.owns_resources(session.device_id)
        except DeviceError:
            return False

    def submit(
        self,
        device_id: str,
        operation: str,
        argument: Any = None,
        *,
        before_io: Callable[[DeviceSession], None] | None = None,
        _recording_export: MonitorTask | None = None,
    ) -> Future[Any]:
        with self.lock:
            if self._closing:
                raise DeviceError("Session manager is closing", "runtime_closing")
            session = self.sessions.get(device_id)
            if session is None:
                raise DeviceError("Session is disconnected", "disconnected")
            safe_stop = self.is_safe_stop(session, operation, argument)
            if session.closing or session.state not in (
                {"connected", "busy", "degraded"} if safe_stop else {"connected", "busy"}
            ):
                raise DeviceError(
                    "Session is unavailable; reconnect after resolving the error", "disconnected"
                )
            if session.stream_future and not session.stream_future.done():
                raise DeviceError("Stop acquisition before submitting another task", "task_busy")
            # Even a scalar acquisition can arm or reconfigure the instrument. Only the
            # monitor's own non-initiating, same-stream export may share a recording.
            shared_export = (
                operation == "acquire"
                and _recording_export is not None
                and _recording_export is session.monitor_owner
                and _recording_export.recording
                and session.recording
                and session.recovery is None
                and isinstance(argument, AcquisitionRequest)
                and argument.consistency == "stream"
                and argument.context_id == _recording_export.acquisition_context_id
                and not argument.initiate
                and argument.waveform_extent == "default"
                and any(
                    argument == replace(declared, consistency="stream", context_id=argument.context_id)
                    for declared in _recording_export.requests
                )
            )
            reserve_control = operation in {"apply", "single", "acquire"} and not shared_export
            if (
                not safe_stop
                and session.controls_locked
                and (reserve_control or operation in {"read_settings", "refresh_capabilities", "observe"})
            ):
                if session.recording:
                    raise DeviceError("记录期间参数已锁定，请先停止记录", "task_busy")
                raise DeviceError("采集中参数已锁定，请先停止采集或记录", "task_busy")
            if not safe_stop and session.single_capture and operation != "single" and reserve_control:
                raise DeviceError("单次采集尚未结束", "task_busy")
            if operation not in {
                "single",
                "identify",
                "status",
                "capabilities",
                "refresh_capabilities",
                "read_settings",
                "apply",
                "acquire",
                "observe",
            }:
                raise DeviceError("Unknown session operation", "invalid_parameter")
            session.pending += 1
            if reserve_control:
                session.control_pending += 1
            return _accepted_result(
                session.worker.submit(
                    self._execute,
                    session,
                    operation,
                    argument,
                    control_reserved=reserve_control,
                    submitted_at=time.perf_counter(),
                    before_io=before_io,
                )
            )

    def set_monitoring(
        self, device_id: str, enabled: bool, recording: bool = False, *, owner: MonitorTask | None = None
    ) -> None:
        with self.lock:
            session = self.sessions.get(device_id)
            if session is None:
                if not enabled:
                    return
                raise DeviceError("Session is disconnected", "disconnected")
            if session.monitor_owner is not None and owner is not session.monitor_owner:
                if not enabled:
                    return
                raise DeviceError("Another monitoring task owns this session", "task_busy")
            if enabled and (
                self._closing
                or session.closing
                or (
                    session.state not in {"connected", "busy"}
                    and not (session.state in {"recovering", "degraded"} and session.monitoring)
                )
                or (session.stream_future and not session.stream_future.done())
                or session.single_capture is not None
                or (recording and (session.control_group or session.control_pending))
            ):
                raise DeviceError("Session cannot start monitoring", "task_busy")
            session.monitoring, session.recording = enabled, recording if enabled else False
            session.monitor_owner = owner if enabled else None
            if not enabled and not session.pending and session.active_task == "monitoring":
                session.active_task = ""
            if not session.pending and session.state in {"connected", "busy"}:
                session.state = "busy" if enabled else "connected"
                session.active_task = "monitoring" if enabled else ""

    def reconnect(
        self, device_id: str, *, allow_connected: bool = False, explicit: bool = True
    ) -> Future[DeviceIdentity]:
        """Explicitly retry an idle failed session once, retaining identity and leases."""
        with self.lock:
            session = self.sessions.get(device_id)
            if self._closing or session is None or session.closing:
                raise DeviceError("设备会话已关闭，请在设备总览连接", "disconnected")
            if (
                (
                    session.state not in {"degraded", "error"}
                    and not (allow_connected and session.state == "connected")
                )
                or session.pending
                or session.monitoring
                or session.controls_locked
                or session.control_pending
                or session.control_group
                or (session.stream_future and not session.stream_future.done())
            ):
                raise DeviceError("请等待当前操作及记录收尾完成后重连", "task_busy")
            if session.identity is None:
                raise DeviceError("缺少原设备身份，请在设备总览重新连接并核验", "identity_conflict")
            self.require_session_leases(session)
            if session.acquisition_setup_failure and not explicit:
                raise DeviceError(session.acquisition_setup_failure, "recovery_initialization_failed")
            recovery = Recovery(session.last_error, "disconnected")
            session.pending += 1
            session.recovery = recovery
            session.state, session.active_task = "recovering", "reconnect"

            def retry() -> DeviceIdentity:
                try:
                    self.recovery.reconnect(session, recovery)
                    # A manual reconnect starts a new display/settings context.
                    with self.lock:
                        session.session_id = uuid4().hex
                        if session.acquisition_setup_failure:
                            # Reconnect itself is read-only after an uncertain setup.
                            # Only a newly authorized acquisition may request setup again.
                            session.acquisition_setup_failure = ""
                            session.acquisition_setup_pending = callable(
                                getattr(session.adapter, "prepare_acquisition", None)
                            )
                            session.pending_record_revision = None
                    self.audit.try_record("manual_reconnect_succeeded", device_id=device_id)
                    assert session.identity is not None
                    return session.identity
                except Exception as exc:
                    with self.lock:
                        session.state, session.last_error = "degraded", str(exc)
                        session.connection_error_code = getattr(exc, "code", "device_error")
                    self.audit.try_record("manual_reconnect_failed", device_id=device_id, error=str(exc))
                    raise
                finally:
                    with self.lock:
                        session.pending -= 1
                        session.active_task = ""
                        session.recovery = None
                    self.emit("task_finished", device_id)

            return _accepted_result(session.worker.submit(retry))

    def require_session_leases(self, session: DeviceSession) -> None:
        """Never reopen a released or partially owned session, including implicit recovery."""
        claims = connection_claims(session.config)
        if session.detached_host and session.adapter is None and session.identity and session.identity.key:
            # A verified IP exchange releases only that LAN endpoint while disconnected.
            # Every reopen must acquire the full target before constructing a new handle.
            claims = tuple(r for r in claims if network_host(r) != session.detached_host)
        if session.identity and session.identity.key:
            claims += (
                f"identity:{session.identity.key}",
                f"asset:{session.config.adapter}:{session.identity.serial}",
            )
        if (
            session.resource_state == "released"
            or self.sessions.get(session.device_id) is not session
            or not self.leases.holds_all(session.device_id, claims)
        ):
            raise DeviceError("会话资源锁不完整，请断开后重新连接", "resource_lease_lost")

    def try_recover(self, device_id: str, recovery: Recovery) -> Future[Any] | None:
        """Reserve one reconnect on the same worker; keep endpoint/identity leases."""
        with self.lock:
            session = self.sessions.get(device_id)
            if self._closing or session is None or session.closing or recovery.cancelled.is_set():
                raise DeviceError("自动重连已取消", "recovery_cancelled")
            if session.pending or session.control_pending or session.control_group:
                return None
            session.pending += 1
            session.recovery = recovery
            session.state = "recovering"

            def reconnect() -> None:
                try:
                    self.recovery.reconnect(session, recovery)
                finally:
                    with self.lock:
                        session.pending -= 1
                    self.emit("task_finished", device_id)

            return _accepted_result(session.worker.submit(reconnect))

    @staticmethod
    def _invalidate_acquisition(session: DeviceSession, reason: str) -> None:
        invalidate = getattr(session.adapter, "invalidate_acquisition_context", None)
        if callable(invalidate):
            invalidate(reason)

    def prepare_first_acquisition(self, session: DeviceSession, request: AcquisitionRequest) -> None:
        """Called on the instrument worker, after request admission and before any arm/read."""
        if session.acquisition_setup_failure:
            raise DeviceError(session.acquisition_setup_failure, "recovery_initialization_failed")
        authorized = request.allow_setup if request.prepare_session is None else request.prepare_session
        if not session.acquisition_setup_pending or not authorized:
            return
        session.acquisition_setup_pending = False
        try:
            prepare = getattr(session.adapter, "prepare_acquisition", None)
            if not callable(prepare):
                raise DeviceError("当前适配器不支持已登记的采集初始化", "unsupported")
            prepare()
            self._invalidate_acquisition(session, "first_acquisition_setup")
            self._refresh_capabilities(session)
            session.acquisition_setup_enabled = True
        except Exception as exc:
            session.acquisition_setup_failure = f"首次采集初始化未确认：{exc}"
            session.connection_error_code = "recovery_initialization_failed"
            raise DeviceError(session.acquisition_setup_failure, "recovery_initialization_failed") from exc
        finally:
            session.acquisition_preparation = deepcopy(
                getattr(session.adapter, "acquisition_preparation", {})
            )
            self.audit.try_record(
                "acquisition_prepared",
                device_id=session.device_id,
                result=session.acquisition_preparation,
                error=session.acquisition_setup_failure,
            )

    def _prepare_acquisition_state(self, session: DeviceSession) -> bool:
        """Optional model setup, serialized with controls and forbidden while recording."""
        adapter = session.adapter
        needed = getattr(adapter, "acquisition_setup_needed", None)
        prepare = getattr(adapter, "prepare_acquisition_state", None)
        if not session.acquisition_setup_enabled or not callable(needed) or not needed():
            return False
        if not callable(prepare):
            return False
        with self.lock:
            if session.controls_locked or session.closing:
                raise DeviceError("采集模式需要调整；请先停止记录并等待收尾，再开始监测", "unsupported")
            session.control_pending += 1
            session.configuration_version += 1
        try:
            # Setup can write instrument state, so persist its admission before I/O.
            # Keep this inside the cleanup boundary so audit failure releases the guard.
            self.repository.audit("acquisition_setup_started", device_id=session.device_id)
            update = prepare()
            if not isinstance(update, ControlUpdate) or not update.complete:
                raise DeviceError("采集模式调整未返回完整核验结果", "acquisition_setup_failed")
            self._cache_readings(session, update.readings)
            self._refresh_capabilities(session, query=False)
            self.audit.try_record(
                "acquisition_setup_completed",
                device_id=session.device_id,
                update=update,
                details=getattr(adapter, "capability_details", {}),
            )
            return True
        except Exception as exc:
            self._invalidate_acquisition(session, "error")
            self.audit.try_record(
                "acquisition_setup_failed",
                device_id=session.device_id,
                error=str(exc),
                details=getattr(adapter, "capability_details", {}),
            )
            raise
        finally:
            with self.lock:
                session.control_pending -= 1

    def _acquire(
        self, session: DeviceSession, request: AcquisitionRequest, submitted_at: float | None = None
    ) -> MeasurementBatch:
        return self.operations.acquire(session, request, submitted_at)

    def _execute(
        self,
        session: DeviceSession,
        operation: str,
        argument: Any,
        *,
        control_reserved: bool,
        quiet: bool = False,
        scheduled_observation: bool = False,
        submitted_at: float | None = None,
        before_io: Callable[[DeviceSession], None] | None = None,
    ) -> Any:
        check_observation = operation == "observe" and not scheduled_observation
        if before_io is not None or check_observation:
            try:
                if check_observation and session.controls_locked:
                    raise DeviceError("记录期间不能额外读取参数", "task_busy")
                if before_io is not None:
                    before_io(session)
            except Exception:
                # Admission failures are not communication failures. No device I/O
                # has occurred; leave the session usable and release this reservation.
                with self.lock:
                    session.pending -= 1
                    if control_reserved:
                        session.control_pending -= 1
                self.emit("task_rejected", session.device_id, operation=operation)
                raise
        return self.operations.execute(
            session,
            operation,
            argument,
            control_reserved=control_reserved,
            quiet=quiet,
            submitted_at=submitted_at,
        )

    def start_acquisition(
        self,
        device_id: str,
        request: AcquisitionRequest,
        *,
        interval: float = 0.5,
        count: int | None = None,
        mode: str = GENERAL,
        cadence: str | None = None,
        record_interval: float | None = None,
        csv_interval: float = 5,
        before_io: Callable[[Any], None] | None = None,
    ) -> Future[Any]:
        request.validate()
        if request.waveform_extent == "memory":
            raise DeviceError(
                "Full memory reads are not available during continuous recording", "unsupported"
            )
        validate_cadence(interval, cadence, minimum=0.01)
        if (count is not None and (type(count) is not int or count < 1)) or (
            record_interval is not None
            and (
                isinstance(record_interval, bool)
                or not isinstance(record_interval, (int, float))
                or not 0.05 <= record_interval <= 86400
            )
        ):
            raise DeviceError("Invalid stream interval/count", "invalid_parameter")
        Recording.validate_csv_interval(csv_interval)
        with self.lock:
            session = self.sessions[device_id]
            if (
                self._closing
                or session.pending
                or session.monitoring
                or session.control_group
                or session.state != "connected"
                or session.closing
            ):
                raise DeviceError("Device has an active task", "task_busy")
            context = self.repository.new_save_context(
                mode,
                "continuous",
                device_id=device_id,
                identity=session.identity,
                adapter_id=session.config.adapter,
                resource=session.config.resource,
                channels=request.channels,
            )
            run_factory = None
            if request.kind in getattr(session.adapter, "recorded_run_kinds", ()):
                if record_interval is not None or count is not None:
                    raise DeviceError(
                        "Finite instrument runs record every frame and manage their own end",
                        "invalid_parameter",
                    )
                getattr(session.adapter, "validate_recorded_run")(request)
                run_factory = getattr(session.adapter, "run_acquisition")
                session.configuration_version += 1
                self._invalidate_acquisition(session, "recorded_run")
            elif request.duration is not None or request.sample_rate is not None:
                raise DeviceError("Adapter does not support finite instrument runs", "unsupported")
            recording = self.repository.create_recording(mode, context=context, csv_interval=csv_interval)
            session.direct_recording = recording
            retain_recording(self.recordings, recording, self.lock)
            session.stop.clear()
            session.pending = 1
            session.active_task = "continuous_acquisition"
            session.state = "busy"

            session.stream_future = session.worker.submit(
                self.acquisition_runner.run,
                session,
                request,
                recording,
                interval=interval,
                count=count,
                mode=mode,
                cadence=cadence,
                record_interval=record_interval,
                run_factory=run_factory,
                before_io=before_io,
            )
            result: Future[Any] = Future()
            # Publication cancellation cannot undo already submitted instrument I/O.
            result.set_running_or_notify_cancel()

            def completed(worker: Future[Any]) -> None:
                def converted(_finished: Future[Any]) -> None:
                    try:
                        paths = worker.result()
                        if recording.error or recording.csv_error:
                            raise RecordingError(recording.outcome())
                        result.set_result(paths)
                    except RecordingError as exc:
                        # The binary worker can fail before CSV finishes. Publish
                        # the final evidence, preserving the failure classification.
                        failure = RecordingError(recording.outcome(), exc.code)
                        for note in getattr(exc, "__notes__", ()):
                            failure.add_note(note)
                        result.set_exception(failure)
                    except Exception as exc:
                        result.set_exception(exc)

                recording.finished.add_done_callback(converted)

            session.stream_future.add_done_callback(completed)
            return result

    def stop_acquisition(self, device_id: str) -> None:
        with self.lock:
            self.sessions[device_id].stop.set()

    def disconnect(self, device_id: str, *, drain_reads: bool = False, cleanup_only: bool = False) -> None:
        with self.lock:
            session = self.sessions[device_id]
            cleanup_only = cleanup_only or session.cleanup_only
            background_only = drain_reads and session.pending == 1 and session.background_read
            if (
                session.closing
                or session.control_pending
                or session.control_group
                or (session.pending and not background_only)
                or session.monitoring
                or session.state == "connecting"
            ):
                raise DeviceError("Stop and await active tasks before disconnecting", "task_busy")
            # Reserve teardown atomically: no poll may race the idle check and queue after LOCAL.
            session.closing = True

        def teardown() -> None:
            adapter = session.adapter
            if adapter is None:
                self._close_adapter(session)
                return
            failure = None
            try:
                release = getattr(adapter, "release_control", None)
                if not cleanup_only and release and session.identity is not None:
                    if session.state in {"error", "degraded"}:
                        raise DeviceError("返回本地控制未确认：通信异常，未发送释放命令", "disconnected")
                    try:
                        release()
                    except Exception as exc:
                        raise DeviceError(f"返回本地控制未确认：{exc}", "disconnected") from exc
                    self.audit.try_record(
                        "control_released",
                        device_id=device_id,
                        note="Release command sent; physical panel state is not independently verified",
                    )
            except Exception as exc:
                self.audit.try_record("control_release_failed", device_id=device_id, error=str(exc))
                failure = exc
            finally:
                try:
                    self._close_adapter(session, local_only=cleanup_only)
                except Exception as exc:
                    if failure is None:
                        failure = exc
                    else:
                        failure.add_note(f"Adapter close failed: {exc}")
            if failure is not None:
                raise failure

        errors = []
        try:
            session.worker.submit(teardown).result()
        except Exception as exc:
            errors.append(exc)
        if session.adapter is None and session.cleanup_handle is None:
            try:
                with self.lock:
                    self.leases.release(device_id)
                    session.resource_state = "released"
            except Exception as exc:
                errors.append(exc)
        if session.resource_state != "released":
            with self.lock:
                session.resource_state = "release_unconfirmed"
                session.state, session.closing = "error", False
                session.connection_error_code = "cleanup_failed"
                session.last_error = "\n".join(
                    text for exc in errors for text in (str(exc), *getattr(exc, "__notes__", ()))
                )
            self.audit.try_record("cleanup_failed", device_id=device_id, error=session.last_error)
            self.emit("error", device_id, error=session.last_error)
            for secondary in errors[1:]:
                errors[0].add_note(f"Additional disconnect failure: {secondary}")
            raise errors[0]
        try:
            session.worker.shutdown(wait=True)
        except Exception as exc:
            errors.append(exc)
        with self.lock:
            del self.sessions[device_id]
        self.audit.try_record(
            "disconnected", device_id=device_id, note="Physical output state is unchanged/unknown"
        )
        self.emit("disconnected", device_id, cleanupOnly=cleanup_only)
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(f"Additional disconnect failure: {secondary}")
            raise errors[0]

    def close(self) -> None:
        with self._close_lock:
            self._close_once()

    def _close_once(self) -> None:
        if self._closed:
            return
        with self.lock:
            self._closing = True
            for session in self.sessions.values():
                if session.single_capture is not None:
                    session.single_capture.cancel.set()
        errors = []
        for session in tuple(self.sessions.values()):
            session.stop.set()
        for device_id, session in tuple(self.sessions.items()):
            try:
                session.worker.submit(lambda: None).result()
            except Exception as exc:
                errors.append(exc)
            try:
                if session.direct_recording:
                    session.direct_recording.finish().result()
            except Exception as exc:
                errors.append(exc)
            try:
                self.disconnect(device_id, drain_reads=True)
            except Exception as exc:
                errors.append(exc)
                # Keep uncertain handles and claims, but do not leave an idle
                # worker running after the runtime has closed admission.
                session.worker.shutdown(wait=True)
        for recording in tuple(self.recordings):
            try:
                recording.finish().result()
            except Exception as exc:
                errors.append(exc)
        self._closed = True
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(f"Additional cleanup failure: {secondary}")
            raise errors[0]
