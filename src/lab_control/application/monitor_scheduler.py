"""Shared live monitoring, scheduled through the existing per-device session workers."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from lab_control.application.acquisition_pipeline import (
    FrozenDict,
    immutable_batch,
    validate_displayed_batch,
)
from lab_control.application.acquisition_recovery import RECOVERABLE_CODES
from lab_control.application.monitoring_state import MonitorFrame, MonitorTask
from lab_control.domain.instruments import (
    DeviceError,
    MeasurementBatch,
    Quality,
)
from lab_control.storage.recording import reservation_bytes

if TYPE_CHECKING:
    from lab_control.application.monitoring import MonitoringService


class MonitorScheduler:
    """Collaborator using the facade's shared lock and state; owns no device connection."""

    def __init__(self, owner: MonitoringService) -> None:
        self.owner = owner

    def finish_batch(self, device_id: str, task: MonitorTask, session_id: str = "") -> None:
        # A stop revokes future admissions, never ownership of an in-flight read.
        recorder = task.pending_recorder
        try:
            self._classify_batch(device_id, task, session_id)
        except Exception as exc:
            if recorder and (not task.recording or not task.running):
                recorder.missing_frame(getattr(exc, "code", "monitor_failed"), str(exc), terminal=True)
            raise
        finally:
            task.pending_recorder = None
            task.pending_record_session = ""

    def _classify_batch(self, device_id: str, task: MonitorTask, session_id: str) -> None:
        owner = self.owner
        future, request = task.pending, task.pending_request
        if future is None or request is None:
            return
        pending_revision = task.pending_revision
        task.pending = None
        record_session = task.pending_record_session
        recorder = task.pending_recorder
        if pending_revision != task.request_revision:
            if record_session and task.recorder:
                task.recorder.cancel_reservation()
            task.next_at = 0
            # A worker can report a transport fault as an exception or as a measurement quality.
            try:
                obsolete_batch = future.result()
            except Exception as exc:
                if not owner.recovery.begin(device_id, task, exc) and recorder:
                    recorder.missing_frame(getattr(exc, "code", "monitor_failed"), str(exc), terminal=True)
            else:
                for sample in obsolete_batch.measurements:
                    code = sample.quality.value
                    if code in RECOVERABLE_CODES:
                        error = DeviceError(sample.metadata.get("error", code), code)
                        if not owner.recovery.begin(device_id, task, error) and recorder:
                            recorder.missing_frame(code, str(error), terminal=True)
                        break
                else:
                    if record_session and task.recorder:
                        task.recorder.discard_revised_frame()
            return
        try:
            batch: MeasurementBatch = future.result()
        except DeviceError as exc:
            if record_session and task.recorder:
                task.recorder.cancel_reservation()
            if exc.code in {"monitor_wait", "monitor_no_signal"}:
                if recorder and exc.code == "monitor_no_signal":
                    recorder.missing_frame(exc.code, str(exc))
                    task.power_window.mark_gap()
                task.frames.clear()
                task.frame_history.clear()
                task.notice = str(exc)
                task.next_at = time.monotonic() + (
                    0.5 if exc.code == "monitor_wait" else max(0.5, task.interval)
                )
                return
            if exc.code == "waiting_for_trigger":
                task.empty_waveform_since = 0
                task.notice = "等待触发"
                task.next_at = time.monotonic() + max(0.05, task.interval)
                return
            if exc.code == "waveform_unavailable" and task.waiting_for_first_waveform:
                now = time.monotonic()
                if not task.empty_waveform_since:
                    task.empty_waveform_since = now
                if now - task.empty_waveform_since < 30:
                    task.notice = "等待触发 · 尚无首帧"
                    task.next_at = now + max(0.05, task.interval)
                    return
            if exc.code in {"waveform_unavailable", "acquisition_setup_blocked"}:
                # A known setup constraint or empty record is not a transport failure.
                # End this read without reconnecting or initiating the instrument.
                task.error = ""
                task.notice = "读取已暂停 · " + str(exc)
                task.interrupt(exc.code, task.notice, session_id)
                task.frames.clear()
                task.frame_history.clear()
                task.frame_interval, task.last_frame_at = None, 0
                task.configuration_wait_deadline = 0
                return
            if exc.code != "configuration_changed":
                raise
            if recorder:
                recorder.missing_frame(exc.code, str(exc))
            task.configuration_changes += 1
            task.power_window.mark_gap()
            task.frames.clear()
            task.frame_interval, task.last_frame_at = None, 0
            if task.once:
                owner._pause(device_id, "本次读取期间配置变化，未取得有效曲线。" + str(exc))
                return
            if not task.running and not task.configuration_wait_expired:
                task.notice = ""
                return
            if task.configuration_wait_expired:
                return
            now = time.monotonic()
            if not task.configuration_wait_deadline:
                task.configuration_wait_deadline = now + 30
            task.notice = "仪器正在自动调整或配置变化 · 等待稳定曲线（最多 30 秒）"
            task.next_at = min(now + max(0.05, task.interval), task.configuration_wait_deadline)
            return
        if task.waiting_for_first_waveform:
            task.waiting_for_first_waveform = False
            task.before_acquire = None
        invalid = [
            m
            for m in batch.measurements
            if m.quality not in {Quality.GOOD, Quality.SIMULATED} and not m.channel_overload
        ]
        if invalid:
            raise DeviceError(
                "; ".join(
                    f"CH {m.channel} 输入过载，请调大量程后重新采集"
                    if m.quality == Quality.OVERLOAD
                    and m.unit == "V"
                    and request.kind in {"waveform", "streaming"}
                    else m.metadata.get("error", m.quality.value)
                    for m in invalid
                ),
                invalid[0].quality.value,
            )
        if task.configuration_wait_expired:
            # Drain an already submitted read without extending the 30 s wait.
            # Its errors still propagate above; late data is not shown or saved.
            if record_session and task.recorder:
                task.recorder.cancel_reservation()
            return
        if request.kind != "status":
            validate_displayed_batch(batch)
        if record_session and task.recorder:
            owner._validate_saved_batch(batch)
        if task.recovery:
            batch = owner.sessions.recovery.complete(
                owner.sessions.sessions[device_id], task.recovery, batch, task.active_recovery_recorder
            )
            task.recovery = None
            task.recovery_recorder = None
        batch = immutable_batch(batch)
        now = time.monotonic()
        read_clock = time.perf_counter()
        received = batch.performance.get("received_at_monotonic", read_clock)
        # Worker frame stamps use perf_counter. Scheduling deadlines use monotonic,
        # which has a different origin on Windows with Python 3.12.
        completed = now - (read_clock - received)
        duration = batch.timing.get("read_duration_seconds")
        if duration is not None:
            # A worker may have waited in the device queue before starting the read.
            task.last_started_at = completed - duration
        if recorder and not record_session:
            recorder.skip_frame()
        if record_session and recorder:
            batch = recorder.resume_frame(batch)
            batch = replace(
                batch,
                configuration=FrozenDict(
                    {
                        **batch.configuration,
                        "monitor_record_session": record_session,
                        "monitor_request": request,
                        "monitor_refresh_interval": task.interval,
                        "monitor_save_interval": task.record_interval,
                        "monitor_cadence": task.cadence,
                    }
                ),
            )
            if not recorder.submit(batch):
                task.clear_recording_intent()
                task.recording_notice = recorder.pause_reason
            task.last_record_at = task.last_started_at
            task.next_record_at = (
                task.last_record_at + task.record_interval if task.record_interval is not None else 0
            )
        task.acquisition_seconds = completed - task.last_started_at
        task.frame_interval = received - task.last_frame_at if task.last_frame_at else None
        task.last_frame_at = received
        task.last_valid_at = batch.timestamp
        task.configuration_changes, task.notice = 0, ""
        task.configuration_wait_deadline = 0
        task.sequence += 1
        key = (
            request.kind,
            request.quantity + (f":{request.channels[0]}" if request.kind == "status" else ""),
        )
        task.frames[key] = MonitorFrame(
            task.sequence,
            int(batch.configuration.get("_session_configuration_version", 0)),
            request,
            batch,
            received,
            session_id,
        )
        if request.kind == "scalar":
            task.frame_history.setdefault(key, deque(maxlen=1200)).append(task.frames[key])
            task.power_window.add(task.frames[key])
            task.temperature_window.add(task.frames[key])
        task.timings.append(
            {
                "sequence": task.sequence,
                "acquisition_seconds": task.acquisition_seconds,
                "scheduler_seconds": task.scheduler_seconds,
            }
        )
        if now - task.timing_report_at >= 5:
            owner.statistics.submit(
                device_id=device_id,
                frames=list(task.timings),
                recording=task.recorder.snapshot() if task.recorder else {},
            )
            task.timings.clear()
            task.timing_report_at = now
        for listener in tuple(owner.sample_listeners):
            try:
                listener(device_id, task.frames[key])
            except Exception as exc:
                owner.audit.try_record("sample_listener_failed", device_id=device_id, error=str(exc))
        for callback in tuple(owner.frame_listeners):
            try:
                callback(device_id)
            except Exception as exc:
                owner.audit.try_record("frame_listener_failed", device_id=device_id, error=str(exc))
        due = task.last_started_at + task.interval
        task.next_at = 0 if task.cadence == "fastest" else max(now, due)
        if task.once:
            task.running = False

    def tick(self) -> None:
        owner = self.owner
        owner._finish_captures()
        snapshots = {s["stableDeviceId"]: s for s in owner.sessions.snapshots()}
        for device_id, task in tuple(owner.tasks.items()):
            try:
                if task.input_cleanup is not None:
                    if not task.input_cleanup.done():
                        continue
                    cleanup, task.input_cleanup = task.input_cleanup, None
                    try:
                        cleanup.result()
                    except Exception as exc:
                        if task.stop_future and not task.stop_future.done():
                            task.stop_future.set_exception(exc)
                        with owner.sessions.lock:
                            session = owner.sessions.sessions.get(device_id)
                            if session is not None:
                                session.state = "degraded"
                                session.last_error = str(exc)
                        owner._pause(device_id, f"释放连续采集输入失败：{exc}")
                        continue
                if (
                    task.running
                    and task.configuration_wait_deadline
                    and time.monotonic() >= task.configuration_wait_deadline
                ):
                    task.configuration_wait_expired = True
                    task.notice = "等待稳定已达 30 秒 · 已暂停读取，设置稳定后可重新开始"
                    task.interrupt("configuration_wait_expired", task.notice)
                    owner.audit.try_record("monitor_settle_expired", device_id=device_id)
                if task.write_pending and task.write_pending.done():
                    writing, task.write_pending = task.write_pending, None
                    task.last_path = str(writing.result())
                if task.pending and task.pending.done():
                    owner._finish_batch(device_id, task, snapshots.get(device_id, {}).get("sessionId", ""))
                if task.recorder:
                    info = task.recorder.snapshot()
                    task.last_path = info["last_path"] or task.last_path
                    if info["error"]:
                        if task.recorder.journal_error and task.running:
                            owner._pause(device_id, task.recorder.journal_error, "recording_failed")
                        task.clear_recording_intent()
                        task.recording_notice = info["error"]
                    if paused := info.get("pause_reason") or info.get("paused"):
                        task.clear_recording_intent()
                        task.recording_notice = paused
                    if not task.recording and not task.pending_recorder:
                        task.recorder.finish()
                if task.recovery:
                    if owner.recovery.tick(device_id, task):
                        continue
                    snapshots = {s["stableDeviceId"]: s for s in owner.sessions.snapshots()}
                state = snapshots.get(device_id)
                if (not state or state["connectionState"] in {"error", "degraded"}) and not task.pending:
                    task.error = task.error or (state or {}).get("lastError", "Device disconnected")
                    if task.running:
                        task.interrupt("disconnected", task.error or "Device disconnected")
                # A worker can mark the session degraded before its Future is
                # complete. Let finish_batch classify that read before updating
                # the monitoring flag, or set_monitoring could pause recovery.
                if state and task.running and not task.pending:
                    owner.sessions.set_monitoring(device_id, True, task.recording_locked, owner=task)
                if not task.running:
                    continue
                if (
                    not state
                    or task.recording_preparation is not None
                    or task.pending
                    or state["pending"]
                    or time.monotonic() < task.next_at
                    or device_id in owner.capture_saves
                ):
                    continue
                if not task.requests:
                    continue
                request = task.requests[task.index % len(task.requests)]
                eligible = task.recording and (task.record_kinds is None or request.kind in task.record_kinds)
                save_due = eligible and (
                    task.record_interval is None or time.monotonic() >= task.next_record_at
                )
                if save_due and task.recorder and not task.recorder.reserve(reservation_bytes(request)):
                    task.clear_recording_intent()
                    save_due = False
                    task.recording_notice = task.recorder.pause_reason
                request = replace(
                    request,
                    consistency="stream"
                    if state.get("supportsStreamAcquisition") and task.recording and not request.initiate
                    else "live"
                    if state.get("supportsLiveAcquisition") and not save_due and not task.once
                    else "full",
                    context_id=task.acquisition_context_id if task.recording else task.monitoring_context_id,
                )
                admission: dict[str, Any] = {}
                if state.get("managesMonitorInput"):
                    if task.once:
                        raise DeviceError("此输入使用连续监测", "unsupported")

                    def prepare_input(session, task=task, request=request):
                        if task.before_acquire:
                            task.before_acquire(session, request)
                        adapter = session.adapter
                        # Pair cleanup with the same handle and serialized worker as preparation.
                        task.release_input = partial(session.worker.submit, adapter.end_monitor_input)
                        adapter.prepare_monitor_input(request)

                    admission["before_io"] = prepare_input
                elif task.before_acquire is not None:
                    check = task.before_acquire
                    admission["before_io"] = lambda session, check=check, request=request: check(
                        session, request
                    )
                # The recorder may sample its own declared acquisitions and status sources.
                future = owner.sessions.try_submit_idle(
                    device_id,
                    "observe" if request.kind == "status" else "acquire",
                    request,
                    monitor_owner=task,
                    **admission,
                )
                if future is not None:
                    task.index += 1
                    task.pending_request = request
                    task.pending_revision = task.request_revision
                    task.last_started_at = time.monotonic()
                    task.scheduler_seconds = (
                        max(0, time.perf_counter() - task.last_frame_at) if task.last_frame_at else 0
                    )
                    task.pending_record_session = task.record_session if save_due else ""
                    task.pending_recorder = task.recorder if eligible and task.recording else None
                    task.pending_record_mode = task.mode
                    task.pending = future
                    future.add_done_callback(lambda _future: owner.wake.set())
                elif save_due and task.recorder:
                    task.recorder.cancel_reservation()
            except Exception as exc:
                if task.recorder:
                    task.recorder.cancel_reservation()
                if not owner.recovery.begin(device_id, task, exc):
                    owner._pause(device_id, str(exc), getattr(exc, "code", "monitor_failed"))
            finally:
                task.power_window.advance(time.perf_counter(), stopped=not task.running and not task.pending)
                task.temperature_window.advance(
                    time.perf_counter(), stopped=not task.running and not task.pending
                )
                # An error can finish the last in-flight read/write during close.
                # Release the monitoring flag in this tick, before _loop may exit.
                if (not task.running or not task.requests) and not task.pending and task.release_input:
                    release, task.release_input = task.release_input, None
                    task.input_cleanup = release()
                    task.input_cleanup.add_done_callback(lambda _future: owner.wake.set())
                owner._settle_stopped(device_id, task)
                if not task.running and task.recorder and not task.pending:
                    task.recorder.finish()
        # Monitoring gets first refusal on idle workers; settings polling never queues behind it.
        if not owner.closing:
            owner.settings_sync.tick({s["stableDeviceId"]: s for s in owner.sessions.snapshots()})

    def loop(self) -> None:
        owner = self.owner
        while True:
            owner.wake.clear()
            with owner.lock:
                owner._tick()
                if (
                    owner.closing
                    and not owner.capture_saves
                    and all(
                        not t.pending
                        and t.input_cleanup is None
                        and t.release_input is None
                        and not t.write_pending
                        and not t.recovery_pending
                        and t.recording_preparation is None
                        for t in owner.tasks.values()
                    )
                ):
                    break
                deadlines = [
                    t.next_at
                    for t in owner.tasks.values()
                    if t.running and not t.pending and t.next_at > time.monotonic()
                ]
                if owner.settings_sync.enabled and owner.settings_sync.next_dispatch_at > time.monotonic():
                    deadlines.append(owner.settings_sync.next_dispatch_at)
                # Idle worker/task completions wake us; the bounded fallback serves
                # low-priority settings synchronization, never fastest frame pacing.
                timeout = min(0.1, max(0.001, min(deadlines) - time.monotonic())) if deadlines else 0.1
            owner.wake.wait(timeout)
