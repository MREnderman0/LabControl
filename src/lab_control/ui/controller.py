"""Qt boundary: futures and snapshots only, never a device handle."""

from __future__ import annotations

import threading
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QWidget

from lab_control.application.catalog import instrument_categories, mode_applicable
from lab_control.application.config import config_from_record
from lab_control.application.controls import control_capabilities
from lab_control.application.monitoring_state import MonitorFrame
from lab_control.application.runtime import ApplicationRuntime
from lab_control.application.watch_measurements import RecordedWindows
from lab_control.discovery.presence import LIVE_CONNECTIONS
from lab_control.domain.instruments import DeviceCommand, DeviceError
from lab_control.domain.workspace import GENERAL, WORKSPACE_MODES
from lab_control.instruments.registry import DEVICE_DEFINITIONS, describe
from lab_control.ui.widgets.frame_destination import choose_frame_destination

Job = tuple[Future[Any], Callable[[Any], None] | None, Callable[[Exception], None] | None]


class WorkspaceController(QObject):
    refreshed = Signal()
    message = Signal(str)
    navigate = Signal(str, str, str)
    settings_changed = Signal(str)
    # A monitoring interval is a device-level workspace preference.  Pages
    # and the monitoring overview listen to this signal so changing either
    # editor updates the other one immediately.
    monitoring_interval_changed = Signal(str, float)
    frame_ready = Signal(str)
    _frame_wakeup = Signal()
    _job_wakeup = Signal()

    def __init__(self, runtime: ApplicationRuntime, parent: QObject) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.mode = GENERAL
        self.records: dict[str, dict[str, Any]] = {}
        self.states: dict[str, dict[str, Any]] = {}
        self.monitor_tasks: dict[str, dict[str, Any]] = {}
        self.group_devices: set[str] = set()
        self.sync_device = ""
        self._sync_signature: tuple[Any, ...] = ()
        self._frame_lock = threading.Lock()
        self._frame_devices: set[str] = set()
        self.recorded_frames: dict[str, dict[str, Any]] = {}
        self.recorded_windows: dict[str, RecordedWindows] = {}
        self._recording_result_cursor = 0
        self._frame_wakeup.connect(self._deliver_frames, Qt.ConnectionType.QueuedConnection)
        self._job_wakeup.connect(self._deliver_jobs, Qt.ConnectionType.QueuedConnection)
        self._unsubscribe_frames = runtime.monitoring.subscribe_frames(self._queue_frame)
        self._unsubscribe_recorded = runtime.sessions.subscribe(self._recorded_frame)
        self.runtime.monitoring.enable_settings_sync()
        self.jobs: list[Job] = []
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(100)
        self.poll()

    def _recorded_frame(self, event: dict[str, Any]) -> None:
        if event["event"] == "measurement":
            with self._frame_lock:
                device_id = event["device_id"]
                self.recorded_frames[device_id] = event
                request = event.get("request")
                if request and request.kind == "scalar":
                    session, version = event["session_id"], event["configuration_version"]
                    window = self.recorded_windows.get(device_id)
                    if window is None or (window.session, window.version) != (session, version):
                        window = self.recorded_windows[device_id] = RecordedWindows(session, version)
                    window.add(event)
            self._queue_frame(event["device_id"])

    def recorded_frame(self, device_id: str) -> dict[str, Any] | None:
        with self._frame_lock:
            return self.recorded_frames.get(device_id)

    def recorded_window(self, device_id, frame, optical):
        with self._frame_lock:
            window = self.recorded_windows.get(device_id)
            if window and (window.session, window.version) == (frame.session_id, frame.configuration_version):
                return window.snapshot(optical)
            return None

    def clear_recorded_frame(self, device_id: str) -> None:
        with self._frame_lock:
            self.recorded_frames.pop(device_id, None)
            self.recorded_windows.pop(device_id, None)

    def _queue_frame(self, device_id: str) -> None:
        with self._frame_lock:
            notify = not self._frame_devices
            self._frame_devices.add(device_id)
        if notify:
            self._frame_wakeup.emit()

    def _deliver_frames(self) -> None:
        with self._frame_lock:
            devices, self._frame_devices = self._frame_devices, set()
        if not self.runtime.closed:
            for device_id in devices:
                self.frame_ready.emit(device_id)

    def save_displayed_frame(
        self,
        parent: QWidget,
        device_id: str,
        frame: MonitorFrame,
        mode: str,
        *,
        on_saved: Callable[[Path], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        directory = choose_frame_destination(parent)
        if directory is None:
            return
        try:
            future = self.runtime.monitoring.export_displayed_frame(
                device_id, frame, mode, directory=directory
            )
        except Exception as exc:
            if on_error:
                on_error(exc)
            else:
                self.message.emit(str(exc))
            return
        self.watch(
            future,
            on_saved or (lambda path: self.message.emit(f"原始数据已保存 · 分析 CSV 已完成：{path}")),
            on_error,
        )

    def watch(
        self,
        future: Future[Any],
        callback: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self.jobs.append((future, callback, on_error))
        future.add_done_callback(self._queue_job)

    def _queue_job(self, _future) -> None:
        if not self.runtime.closed:
            self._job_wakeup.emit()

    def _take_completed_jobs(self) -> list[Job]:
        completed: list[Job] = []
        pending: list[Job] = []
        for job in self.jobs:
            (completed if job[0].done() else pending).append(job)
        self.jobs = pending
        return completed

    def _deliver_jobs(self) -> None:
        if self.runtime.closed:
            return
        completed = self._take_completed_jobs()
        if completed:
            self.refresh_snapshot()
        self._invoke_jobs(completed)

    def _invoke_jobs(self, completed: list[Job]) -> None:
        for future, callback, on_error in completed:
            try:
                value = future.result()
                if callback:
                    callback(value)
            except Exception as exc:
                if isinstance(exc, DeviceError) and exc.code == "recording_cancelled":
                    continue
                if on_error:
                    on_error(exc)
                self.message.emit(str(exc))

    def refresh_snapshot(self) -> None:
        """Read each service once; all workspace views consume this shared cache."""
        if not self.runtime.closed:
            self.records = {r["id"]: r for r in self.runtime.inventory.all()}
            self.states = {s["stableDeviceId"]: s for s in self.runtime.sessions.snapshots()}
            self.monitor_tasks = self.runtime.monitoring.snapshots()
            for key, retry in self.runtime.connections.snapshots().items():
                if (
                    retry["label"]
                    or retry["phase"] == "opening"
                    or (key in self.states and retry["lastRecovery"])
                ):
                    fallback = "connecting" if retry["phase"] == "opening" else "error"
                    self.states.setdefault(key, {"connectionState": fallback})["connectionRetry"] = retry

    def acquisition_tasks(self, *, fresh: bool = False) -> dict[str, dict[str, Any]]:
        """One task per device, including session-owned acquisitions and conversion."""
        tasks = self.runtime.monitoring.snapshots() if fresh else dict(self.monitor_tasks)
        for key, session in self.states.items():
            active = session.get("activeTask") == "continuous_acquisition"
            state = session.get("recordingState", {})
            previous = tasks.get(key, {})
            if active or (
                state
                and not previous.get("running")
                and not previous.get("stopping")
                and state.get("started_utc", "") >= previous.get("recording_state", {}).get("started_utc", "")
            ):
                tasks[key] = {
                    "direct": True,
                    "running": active,
                    "recording": active and state.get("recording_status") == "recording",
                    "stopping": bool(state and not active and not state.get("binary_done")),
                    "recording_state": state,
                    "recovering": bool(session.get("recovery")),
                }
        return tasks

    def poll(self) -> None:
        if self.runtime.closed:
            self.timer.stop()
            return
        # Freeze the completion batch before reading state. Jobs that finish while
        # the snapshot is copied keep their queued wakeup and receive a newer cache.
        completed = self._take_completed_jobs()
        self.refresh_snapshot()
        self._invoke_jobs(completed)
        results = self.runtime.monitoring.recording_results_since(self._recording_result_cursor)
        if results:
            self._recording_result_cursor = results[-1]["id"]
            failures = [
                f"记录未完整完成：{r['error']}\n目录：{r['folder']}"
                if r["error"]
                else f"采集提示：{r['warning']}\n目录：{r['folder']}"
                for r in results
                if r["error"] or r.get("warning")
            ]
            if failures:
                self.message.emit("\n".join(failures))
        self.refreshed.emit()
        state = self.states.get(self.sync_device, {})
        signature = (
            self.sync_device,
            state.get("sessionId"),
            state.get("configurationVersion"),
            state.get("readSequence"),
        )
        if signature != self._sync_signature:
            self._sync_signature = signature
            self.settings_changed.emit(self.sync_device)

    def start_monitoring(self, *args, **kwargs) -> None:
        future = self.runtime.monitoring.start(*args, **kwargs, background=True)
        if future is not None:
            self.watch(future)

    def reconnect_if_needed(self, device_id: str) -> bool:
        """Consume the monitor action for a failed session; never restart sampling."""
        self.refresh_snapshot()
        state = self.states.get(device_id, {})
        if state.get("activeTask") == "reconnect":
            return True
        task = self.runtime.monitoring.snapshots().get(device_id, {})
        if state.get("connectionState") not in {"degraded", "error"} or task.get("running"):
            return False
        try:
            self.ensure_applicable(device_id)
            self.watch(
                self.runtime.connections.request(device_id, reconnect=True),
                lambda _identity: self._reconnect_finished(),
                lambda _error: self.refreshed.emit(),
            )
        except Exception as exc:
            self.message.emit(str(exc))
        self.refresh_snapshot()
        self.refreshed.emit()
        return True

    def _reconnect_finished(self) -> None:
        self.refreshed.emit()
        self.message.emit("设备已重新连接，可开始监测")

    def set_recording(self, *args, **kwargs) -> None:
        future = self.runtime.monitoring.set_recording(*args, **kwargs, background=True)
        if future is not None:
            self.watch(future)

    def focus_settings(self, device_id: str, advanced: tuple[tuple[int, str], ...] = ()) -> None:
        self.sync_device = device_id
        self.runtime.monitoring.focus_settings(device_id, advanced)

    def begin_group(self, device_id: str) -> None:
        self.runtime.sessions.set_control_group(device_id, True)
        self.group_devices.add(device_id)

    def end_group(self, device_id: str, *, refresh=True) -> None:
        self.group_devices.discard(device_id)
        self.runtime.sessions.set_control_group(device_id, False)
        if refresh:
            self.runtime.monitoring.refresh_settings(device_id)
        self.runtime.monitoring.wake.set()

    def set_mode(self, mode: str) -> None:
        # Compatibility for callers of the old selector. UI workspaces are
        # always general; legacy labels no longer switch pages or preferences.
        if mode not in WORKSPACE_MODES:
            raise DeviceError("未知工作区标识", "invalid_parameter")

    def declared_capabilities(self, device_id: str, channel: int = 1):
        """Model capabilities before applying the current session's options and limits."""
        config = config_from_record(self.records[device_id])
        return control_capabilities(config, channel, schema=describe(config))

    def channel_names(self, device_id: str) -> dict[str, str]:
        record = self.records.get(device_id, {})
        definition = DEVICE_DEFINITIONS.get(record.get("adapterId", ""))
        if not definition or definition.nameable_channels is None:
            return {}
        return self.runtime.repository.function_slots.channel_names(
            record.get("slots", {}).get(self.mode, ""), self.mode
        )

    def capabilities(self, device_id: str, channel: int = 1):
        snapshot = self.runtime.sessions.capability_snapshot(device_id)
        if snapshot and channel in snapshot.channels:
            return snapshot.channels[channel]
        if snapshot is not None and not snapshot.channels:
            return replace(
                control_capabilities(config_from_record(self.records[device_id]), channel), channels=()
            )
        return control_capabilities(config_from_record(self.records[device_id]), channel)

    def has_connected_session(self, device_id: str) -> bool:
        return (
            device_id in self.records
            and self.states.get(device_id, {}).get("connectionState") in LIVE_CONNECTIONS
        )

    def connected_records(self, category: str = "") -> tuple[dict[str, Any], ...]:
        """Selection eligibility uses cached sessions, never discovery or a new query."""
        return tuple(
            record
            for key, record in self.records.items()
            if self.has_connected_session(key) and (not category or category in instrument_categories(record))
        )

    def ensure_applicable(self, device_id: str, *, workspace_mode: str | None = None) -> None:
        mode = self.mode if workspace_mode is None else workspace_mode
        if not mode_applicable(self.records[device_id], mode):
            raise DeviceError("设备适配器不可用或工作区标识无效", "unsupported")

    def slot_notice(self, device_id: str) -> str:
        record = self.records.get(device_id, {})
        if record.get("slots", {}).get(GENERAL):
            return ""
        return record.get("slotMigrationConflict", "")

    def apply(
        self,
        device_id: str,
        command: DeviceCommand,
        callback: Callable[[Any], None],
        on_error: Callable[[Exception], None] | None = None,
        *,
        group_member: bool = False,
        workspace_mode: str | None = None,
    ) -> None:
        self.ensure_applicable(device_id, workspace_mode=workspace_mode)
        cap = self.capabilities(device_id, command.channel).get(command.operation)
        if device_id in self.group_devices and not group_member and not cap.safe_stop:
            raise DeviceError("当前设备正在应用一组参数", "task_busy")
        cap.validate(command.parameters)
        self.watch(self.runtime.monitoring.apply(device_id, command), callback, on_error)

    def close(self) -> None:
        self.timer.stop()
        self._unsubscribe_frames()
        self._unsubscribe_recorded()
        self.runtime.monitoring.enable_settings_sync(False)


def background_read_only(state: dict[str, Any]) -> bool:
    """Presentation only: never use this to decide whether device I/O is safe."""
    return bool(
        state.get("connectionState") == "busy"
        and state.get("backgroundRead")
        and state.get("activeTask") == "read_settings"
        and state.get("pending", 0) <= 1
        and not any(state.get(key) for key in ("monitoring", "recording", "controlPending", "controlGroup"))
    )


def display_connection_state(state: dict[str, Any]) -> str:
    return "connected" if background_read_only(state) else str(state.get("connectionState", "disconnected"))


def display_task(state: dict[str, Any]) -> str:
    return "" if background_read_only(state) else str(state.get("activeTask") or "")


def state_label(state: str) -> str:
    return {
        "connected": "已连接",
        "connecting": "连接中",
        "recovering": "正在自动重连",
        "disconnected": "未连接",
        "busy": "任务运行中",
        "degraded": "需要检查",
        "error": "异常",
    }.get(state, state)
