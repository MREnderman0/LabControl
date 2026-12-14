"""Agent journal, monitor completion and partial results. No device I/O."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from lab_control.application.agents import frame_image
from lab_control.domain.instruments import DeviceError, jsonable, utc_now
from lab_control.domain.recording import capture_warning, recording_problem
from lab_control.storage.agent_ledger import MissingTaskError

if TYPE_CHECKING:
    from lab_control.application.agents.service import AgentService


def observe_recordings(service: AgentService, ctx):
    """A monitor can outlive any number of locally started recording batches."""
    monitor, parent = ctx["monitor"], ctx["task"]

    def enqueue(recorder):
        channels = sorted({ch for req in monitor.requests for ch in req.channels})
        service.local_recordings.put((monitor, parent, recorder, channels))
        service.wake.set()

    monitor.recording_started = enqueue


def collect_recordings(service: AgentService):
    """Journal each local writer outside the monitor lock, even between ticks."""
    while not service.local_recordings.empty():
        monitor, parent, recorder, channels = service.local_recordings.get_nowait()
        identifier = uuid4().hex
        task = {
            "id": identifier,
            "parent_task_id": parent["id"],
            "client_id": parent["client_id"],
            "grant_id": parent["grant_id"],
            "device_id": parent["device_id"],
            "monitoring_context_id": monitor.monitoring_context_id,
            "origin": "local_ui",
            "action": "record",
            "request_id": "local-" + identifier,
            "created_at": recorder.context.started_utc,
            "state": "running",
            "channels": channels,
            "result": {},
            "error": "",
            "code": "",
        }
        ctx = {
            "task": task,
            "monitor": monitor,
            "future": None,
            "tracked_recorder": recorder,
            "local_batch": True,
            "fingerprint": service.ledger.fingerprint([parent["id"], identifier]),
        }
        service.active[identifier] = ctx
        service._persist(ctx)


def tracked_recorder(ctx):
    """A GUI restart can attach another writer to the same live monitor."""
    monitor = ctx.get("monitor")
    if monitor is None:
        return ctx.get("direct_recording")
    recorder = monitor.recorder
    if ctx["task"]["action"] != "record":
        return recorder
    if recorder is not None:
        return ctx.setdefault("tracked_recorder", recorder)
    return ctx.get("tracked_recorder")


def recording_detached(ctx) -> bool:
    """The original batch is ending while a separate live monitor may continue."""
    monitor = ctx["monitor"]
    recorder = ctx.get("tracked_recorder")
    return recorder is not None and (
        monitor.recorder is not recorder
        or (recorder.binary_done and monitor.recording_preparation is not None)
        or (monitor.running and not monitor.recording)
    )


def monitor_outcome(task, monitor, result):
    """Keep file conversion, capture integrity, and the stop cause distinct."""
    code = result.get("stop_code") or (monitor.stop_code if monitor else "")
    reason = result.get("stop_reason") or (monitor.stop_reason if monitor else "")
    problem = recording_problem(result)
    if code or reason:
        result.update(stop_code=code, stop_reason=reason, complete=False)
        task.update(
            state="partial" if result.get("committed") else "failed",
            code=code or "monitor_failed",
            error=reason or problem,
        )
    elif problem:
        failed = result.get("error") or result.get("csv_error")
        task.update(
            state="partial",
            code="recording_failed" if failed else "recording_paused",
            error=problem,
        )
    elif monitor and monitor.error:
        task.update(state="failed", code="monitor_failed", error=monitor.error)
    elif result.get("complete") is False:
        empty = not result.get("committed")
        task.update(
            state="failed" if empty else "partial",
            code="empty_recording" if empty else "incomplete_recording",
            error=capture_warning(result) or "记录未完整采集",
        )


def persist(service: AgentService, ctx):
    ctx["task"]["updated_at"] = utc_now()
    history = ctx["task"].setdefault("phase_history", [])
    if not history or history[-1]["state"] != ctx["task"]["state"]:
        history.append({"state": ctx["task"]["state"], "at": ctx["task"]["updated_at"]})
    previous = ctx["task"].pop("persistence_error", None)
    try:
        try:
            service.ledger.update(ctx["task"])
        except MissingTaskError:
            service.ledger.insert(ctx["task"], ctx["fingerprint"])
        return True
    except Exception as exc:
        ctx["task"]["persistence_error"] = str(exc)
        if previous != str(exc):
            service.repository.audit_sink.try_record(
                "agent_journal_failed", task_id=ctx["task"]["id"], error=str(exc)
            )
        return False


def finish(service: AgentService, ctx, result=None, exc=None):
    if ctx.get("terminal"):
        return
    task = ctx["task"]
    if ctx.get("direct_recording") is not None and task["action"] == "record":
        task["recording"] = ctx["direct_recording"].snapshot()
    if exc is not None:
        message = (
            "单帧文件读写失败，请检查导出目录和可用空间"
            if isinstance(exc, OSError) and ctx.get("frame_export")
            else str(exc)
        )
        stopped_before_recording = (
            ctx.get("stop_requested") and getattr(exc, "code", "") == "recording_cancelled"
        )
        task.update(state="failed", error=message, code=getattr(exc, "code", "operation_failed"))
        from lab_control.storage.processing import ProcessingCancelled

        if (
            stopped_before_recording
            or isinstance(exc, ProcessingCancelled)
            or getattr(exc, "code", "") == "cancelled"
        ):
            task.update(state="cancelled", code="cancelled")
        if hasattr(exc, "outcome"):
            task.update(state="partial", result=jsonable(exc.outcome))
    else:
        outcome = getattr(result, "outcome", "success")
        state = (
            "completed"
            if outcome == "success"
            else "partial"
            if outcome in {"partial", "uncertain"}
            else "failed"
        )
        task.update(
            state=state,
            result=jsonable(result) if result is not None else {},
            error=getattr(result, "error", ""),
            code="" if state == "completed" else outcome,
        )
        if task["action"] == "process" and isinstance(result, dict) and result.get("complete") is False:
            task.update(state="partial", code="incomplete_recording")
        if ctx.get("monitor") is not None:
            monitor_outcome(task, None if recording_detached(ctx) else ctx["monitor"], task["result"])
        elif task["action"] == "record" and ctx.get("direct_recording") is not None:
            monitor_outcome(task, None, task["result"])
    if ctx.get("folder"):
        try:
            from lab_control.storage.layout import manifest
            from lab_control.storage.metric_results import digest

            metadata = manifest(Path(ctx["folder"]))
            if metadata.get("run_id") and metadata.get("device_id") == task["device_id"]:
                task["recording_id"] = digest([task["device_id"], metadata["run_id"]])[:32]
            service._register_artifacts(task, Path(ctx["folder"]))
        except Exception as artifact_error:
            task.update(state="partial", code="artifact_registration_failed", error=str(artifact_error))
    ctx["terminal"] = True
    if task["action"] == "stop":
        # A write may succeed even while the read path is unavailable.
        if len(service.recent_stops) >= 256:
            service.recent_stops.pop(next(iter(service.recent_stops)))
        service.recent_stops[task["client_id"], task["request_id"]] = task
    if service._persist(ctx):
        service.repository.audit_sink.try_record("agent_task_finished", task=task)
    else:
        # A terminal task must never be stoppable again. Retain no live handles,
        # buffers or futures while retrying a temporarily unavailable database.
        if len(service.unjournaled) >= 256:
            oldest = next(iter(service.unjournaled))
            service.unjournaled.pop(oldest)
            service.repository.audit_sink.try_record("agent_journal_overflow", task_id=oldest)
        service.unjournaled[task["id"]] = {"task": task, "fingerprint": ctx["fingerprint"]}
    service.active.pop(task["id"], None)


def retry_journal(service: AgentService):
    for task_id in list(service.unjournaled)[: None if service.closing else 8]:
        ctx = service.unjournaled.pop(task_id)
        if service._persist(ctx):
            service.repository.audit_sink.try_record("agent_task_finished", task=ctx["task"])
        else:
            service.unjournaled[task_id] = ctx


def tick(service: AgentService):
    with service.lock:
        retry_journal(service)
        collect_recordings(service)
        for ctx in list(service.active.values()):
            task = ctx["task"]
            try:
                if ctx.get("terminal"):
                    continue
                if ctx.get("frame_image") and ctx["frame_image"].expired():
                    service._finish(ctx, exc=frame_image.timeout_error())
                    continue
                # The local operator enabled this writer. Its parent monitor
                # still checks the remote grant on every read and tracking tick.
                if not ctx.get("local_batch"):
                    try:
                        service.policy.check(
                            task["client_id"], task["grant_id"], task["device_id"], task["action"]
                        )
                    except DeviceError:
                        service._stop(ctx)
                        if ctx.get("terminal"):
                            continue
                if ctx.get("target"):
                    if ctx["target"] not in service.active:
                        if ctx.get("stop") is not None:
                            if not ctx["stop"].done():
                                continue
                            ctx["stop"].result()
                        service._finish(
                            ctx, {"stopped_task": ctx["target"], "output_state": "unchanged_or_unknown"}
                        )
                    continue
                future = ctx["future"]
                monitor = ctx.get("monitor")
                if future is not None:
                    if not future.done():
                        continue
                    value = future.result()
                    ctx["future"] = None
                    if monitor is None:
                        if task["action"] == "connect":
                            value = service._connection_result(task, value)
                        service._finish(ctx, value)
                        continue
                if monitor is not None:
                    # Only a recording task owns a writer's terminal result.
                    recorder = tracked_recorder(ctx) if task["action"] == "record" else None
                    if recorder:
                        ctx["folder"] = str(recorder.folder)
                        if recorder.pause_reason and not task.get("error"):
                            task.update(
                                code="recording_failed" if recorder.error else "recording_paused",
                                error=recorder.pause_reason,
                            )
                            service._persist(ctx)
                        if recorder.binary_done and not ctx.get("binary_saved"):
                            ctx["binary_saved"] = True
                            task["state"] = "binary_saved"
                            service._persist(ctx)
                            if not service.closing:
                                continue
                    detached = recording_detached(ctx)
                    if detached or not monitor.running:
                        if recorder and not recorder.finished.done():
                            state = "converting" if recorder.binary_done else "stopping"
                            if task["state"] != state:
                                task["state"] = state
                                service._persist(ctx)
                        else:
                            if not detached:
                                stop = ctx.get("stop") or monitor.stop_future
                                if monitor.stopping or (stop is not None and not stop.done()):
                                    continue
                                if stop is not None:
                                    stop.result()
                            result = {"stopped": True}
                            if recorder:
                                recorder.finished.result()
                                result = recorder.snapshot()
                                if recording_problem(result):
                                    result.update(jsonable(recorder.outcome()))
                            service._finish(ctx, result)
            except Exception as exc:
                service._finish(ctx, exc=exc)
