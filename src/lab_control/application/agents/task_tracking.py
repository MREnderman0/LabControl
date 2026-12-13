"""Agent journal, monitor completion and partial results. No device I/O."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from lab_control.application.agents import frame_image
from lab_control.domain.instruments import DeviceError, jsonable, utc_now

if TYPE_CHECKING:
    from lab_control.application.agents.service import AgentService


def tracked_recorder(ctx):
    """A GUI restart can attach another writer to the same live monitor."""
    monitor = ctx.get("monitor")
    if monitor is None:
        return None
    recorder = monitor.recorder
    if ctx["task"]["action"] != "record":
        return recorder
    if recorder is not None:
        return ctx.setdefault("tracked_recorder", recorder)
    return ctx.get("tracked_recorder")


def recording_replaced(ctx) -> bool:
    monitor = ctx["monitor"]
    recorder = ctx.get("tracked_recorder")
    return recorder is not None and (
        monitor.recorder is not recorder
        or (recorder.binary_done and monitor.recording_preparation is not None)
    )


def persist(service: AgentService, ctx):
    ctx["task"]["updated_at"] = utc_now()
    history = ctx["task"].setdefault("phase_history", [])
    if not history or history[-1]["state"] != ctx["task"]["state"]:
        history.append({"state": ctx["task"]["state"], "at": ctx["task"]["updated_at"]})
    try:
        service.ledger.update(ctx["task"])
        return True
    except Exception as exc:
        ctx["task"]["persistence_error"] = str(exc)
        service.repository.audit_sink.try_record(
            "agent_journal_failed", task_id=ctx["task"]["id"], error=str(exc)
        )
        return False


def finish(service: AgentService, ctx, result=None, exc=None):
    task = ctx["task"]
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
    if not service._persist(ctx):
        return
    service.repository.audit_sink.try_record("agent_task_finished", task=task)
    service.active.pop(task["id"], None)


def tick(service: AgentService):
    with service.lock:
        for ctx in list(service.active.values()):
            task = ctx["task"]
            try:
                if ctx.get("terminal"):
                    if service._persist(ctx):
                        service.active.pop(task["id"], None)
                    continue
                if ctx.get("frame_image") and ctx["frame_image"].expired():
                    service._finish(ctx, exc=frame_image.timeout_error())
                    continue
                try:
                    service.policy.check(
                        task["client_id"], task["grant_id"], task["device_id"], task["action"]
                    )
                except DeviceError:
                    service._stop(ctx)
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
                        service._finish(ctx, value)
                        continue
                if monitor is not None:
                    recorder = tracked_recorder(ctx)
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
                    replaced = recording_replaced(ctx)
                    if replaced or not monitor.running:
                        if recorder and not recorder.finished.done():
                            state = "converting" if recorder.binary_done else "stopping"
                            if task["state"] != state:
                                task["state"] = state
                                service._persist(ctx)
                        else:
                            if not replaced:
                                stop = ctx.get("stop") or monitor.stop_future
                                if monitor.stopping or (stop is not None and not stop.done()):
                                    continue
                                if stop is not None:
                                    stop.result()
                            if recorder:
                                recorder.finished.result()
                                if recorder.error or recorder.csv_error or recorder.pause_reason:
                                    from lab_control.domain.recording import RecordingError

                                    code = (
                                        "recording_failed"
                                        if recorder.error or recorder.csv_error
                                        else "recording_paused"
                                    )
                                    raise RecordingError(recorder.outcome(), code)
                            if not replaced and monitor.error:
                                raise DeviceError(monitor.error, "monitor_failed")
                            service._finish(ctx, recorder.snapshot() if recorder else {"stopped": True})
            except Exception as exc:
                service._finish(ctx, exc=exc)
