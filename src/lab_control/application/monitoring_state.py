"""Shared live monitoring, scheduled through the existing per-device session workers."""

from __future__ import annotations

import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable
from uuid import uuid4

from lab_control.application.acquisition_recovery import Recovery
from lab_control.application.power_window import PowerWindow
from lab_control.application.temperature_window import TemperatureWindow
from lab_control.domain.instruments import (
    AcquisitionRequest,
    MeasurementBatch,
)
from lab_control.domain.workspace import GENERAL
from lab_control.storage.paths import SaveContext
from lab_control.storage.recording import Recording


@dataclass(frozen=True)
class MonitorFrame:
    sequence: int
    configuration_version: int
    request: AcquisitionRequest
    batch: MeasurementBatch
    received_at: float = field(default_factory=time.perf_counter)
    session_id: str = ""


@dataclass
class CaptureSave:
    read: Future[Any]
    result: Future[Any]
    mode: str
    write: Future[Any] | None = None
    display_request: AcquisitionRequest | None = None
    session_id: str = ""
    save_context: SaveContext | None = None


@dataclass
class MonitorTask:
    requests: tuple[AcquisitionRequest, ...]
    mode: str
    interval: float
    record_interval: float | None = None
    running: bool = True
    recording: bool = False
    recording_preparation: Future[Any] | None = None
    recording_cancelled: bool = False
    pending: Future[Any] | None = None
    pending_request: AcquisitionRequest | None = None
    request_revision: int = 0
    pending_revision: int = 0
    write_pending: Future[Any] | None = None
    next_at: float = 0
    index: int = 0
    sequence: int = 0
    frames: dict[tuple[str, str], MonitorFrame] = field(default_factory=dict)
    # Bounded replay window for scalar workspaces. The latest-frame map above
    # remains the fast path; this lets hidden pages catch up without affecting
    # acquisition or recording.
    frame_history: dict[tuple[str, str], deque[MonitorFrame]] = field(default_factory=dict)
    power_window: PowerWindow = field(default_factory=PowerWindow)
    temperature_window: TemperatureWindow = field(default_factory=TemperatureWindow)
    error: str = ""
    stop_code: str = ""
    stop_reason: str = ""
    stopped_session_id: str = ""
    last_path: str = ""
    stop_future: Future[Any] | None = None
    occupancy_released: bool = False
    record_session: str = ""
    acquisition_context_id: str = ""
    monitoring_context_id: str = field(default_factory=lambda: uuid4().hex)
    auto_record_id: str = ""
    once: bool = False
    pending_record_session: str = ""
    pending_recorder: Recording | None = None
    pending_record_mode: str = GENERAL
    last_started_at: float = 0
    started_at: float = field(default_factory=time.monotonic)
    recording_started_at: float = 0.0
    last_record_at: float = 0
    next_record_at: float = 0
    last_frame_at: float = 0
    last_valid_at: str = ""
    frame_interval: float | None = None
    acquisition_seconds: float | None = None
    configuration_changes: int = 0
    configuration_wait_deadline: float = 0
    configuration_wait_expired: bool = False
    waiting_for_first_waveform: bool = False
    empty_waveform_since: float = 0
    notice: str = ""
    cadence: str = "interval"
    csv_interval: float = 5
    recorder: Recording | None = None
    # Called under the monitor lock. Consumers only enqueue the new writer.
    recording_started: Callable[[Recording], None] | None = None
    recording_notice: str = ""
    display_seconds: float | None = None
    scheduler_seconds: float = 0
    timings: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=120))
    timing_report_at: float = 0
    before_acquire: Callable[[Any, AcquisitionRequest], None] | None = None
    release_input: Callable[[], Future[Any]] | None = None
    input_cleanup: Future[Any] | None = None
    recovery: Recovery | None = None
    recovery_recorder: Recording | None = None
    recovery_pending: Future[Any] | None = None

    record_kinds: set[str] | None = None
    # Roles attached to the current binary writer, retained through finalization.
    recorder_kinds: set[str] = field(default_factory=set)
    watch_owned: bool = False
    watch_session: str = ""

    def interrupt(self, code: str, reason: str, session_id: str = "") -> None:
        self.running = False
        if not self.stop_code:
            self.stop_code, self.stop_reason, self.stopped_session_id = code, reason, session_id
        recorder = self.pending_recorder or (self.recorder if self.recording else None)
        if recorder:
            recorder.mark_interrupted(self.stop_code, self.stop_reason)

    @property
    def active_recovery_recorder(self) -> Recording | None:
        if self.recording and self.recorder is self.recovery_recorder:
            return self.recorder
        return None

    def clear_recording_intent(self) -> None:
        self.recording = False
        self.recording_started_at = 0.0
        if self.record_kinds is not None:
            self.record_kinds.clear()

    @property
    def recording_locked(self) -> bool:
        """Hold admission through binary draining, independently of the CSV worker."""
        return bool(
            self.recording
            or self.recording_preparation
            or self.pending_record_session
            or self.write_pending
            or (self.recorder and not self.recorder.binary_done)
        )

    @property
    def stopping(self) -> bool:
        """A stopped task still owns I/O or binary data; CSV alone does not block restart."""
        return not self.running and bool(
            self.release_input is not None
            or self.input_cleanup is not None
            or self.pending is not None
            or self.write_pending is not None
            or self.recording_preparation is not None
            or self.recovery is not None
            or self.recovery_pending is not None
            or (self.recorder is not None and not self.recorder.binary_done)
        )
