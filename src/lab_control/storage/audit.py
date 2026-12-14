"""Failure-isolated diagnostics; required pre-I/O audit writes remain explicit."""

from collections import OrderedDict, deque
from threading import Condition, Lock, Thread
from typing import Any, Callable

from lab_control.domain.instruments import utc_now


class AuditSink:
    """Keep bounded evidence if diagnostics cannot be persisted, without recursion."""

    def __init__(self, write: Callable[..., None]) -> None:
        self._write = write
        self._lock = Lock()
        self._failures: deque[dict[str, str]] = deque(maxlen=32)

    def try_record(self, event: str, **details: Any) -> bool:
        try:
            self._write(event, **details)
            return True
        except Exception as exc:
            with self._lock:
                self._failures.append({"timestamp": utc_now(), "event": event, "error": str(exc)})
            return False

    def failures(self) -> tuple[dict[str, str], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._failures)


def compact_statistics(details):
    """Keep per-period tail latency without serializing the running recorder history."""
    frames = details.pop("frames", ())
    recording = details.pop("recording", {}) or {}
    details["frame_count"] = len(frames)
    for key in ("acquisition_seconds", "scheduler_seconds"):
        times = sorted(float(row[key]) for row in frames if isinstance(row.get(key), (int, float)))
        if times:
            details[key] = {
                "p50": times[(len(times) - 1) // 2],
                "p95": times[(len(times) - 1) * 95 // 100],
                "max": times[-1],
            }
    if recording:
        details["recording"] = {
            k: recording[k]
            for k in (
                "received",
                "committed",
                "converted",
                "gap_count",
                "discarded_frames",
                "error",
                "csv_error",
            )
            if k in recording
        }
    return details


class PipelineStatistics:
    """Best-effort telemetry only. Keep mandatory pre-I/O audit synchronous."""

    def __init__(self, sink: AuditSink) -> None:
        self._sink = sink
        self._pending: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._ready = Condition()
        self._closing = False
        self._worker = Thread(target=self._run, name="pipeline-statistics", daemon=True)
        self._worker.start()

    def submit(self, device_id: str, **details: Any) -> None:
        with self._ready:
            if self._closing:
                return
            previous = self._pending.get(device_id)
            if previous is None and len(self._pending) >= 64:
                _, previous = self._pending.popitem(last=False)
            if previous:
                details["superseded_reports"] = previous.get("superseded_reports", 0) + 1
            self._pending[device_id] = details
            self._ready.notify()

    def _run(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._closing or self._pending)
                if not self._pending:
                    return
                device_id, details = self._pending.popitem(last=False)
            self._sink.try_record("pipeline_statistics", device_id=device_id, **details)

    def close(self) -> None:
        with self._ready:
            self._closing = True
            self._ready.notify()
        self._worker.join()
