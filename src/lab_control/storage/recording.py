"""Bounded asynchronous recording with durable binary frames and resumable CSV.

SQLite is owned by the binary writer. CSV runs in a separate interpreter and reads
only committed rows. No instrument handles or waveform arguments cross processes.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess as subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import ExitStack, closing
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Iterator
from uuid import uuid4

import numpy as np

from lab_control.domain.frames import FrozenDict, batch_bytes, validate_recorded_batch
from lab_control.domain.instruments import (
    AcquisitionRequest,
    MeasurementBatch,
    ValidationError,
    is_channel_overload,
    jsonable,
    utc_now,
)
from lab_control.domain.recording import (
    CaptureIntegrity,
    RecordingError,
    RecordingOutcome,
    capture_warning,
    recording_problem,
)
from lab_control.domain.workspace import WORKSPACE_MODES
from lab_control.storage.frame_timing import TIMING_COLUMNS, timing_columns
from lab_control.storage.layout import manifest, raw_folder
from lab_control.storage.paths import SaveContext
from lab_control.storage.raw_validation import payload_digest, validate_sample

_CSV_SLOTS = threading.BoundedSemaphore(2)
DEFAULT_BUFFER_BYTES = 128 * 1024 * 1024


def reservation_bytes(request: AcquisitionRequest) -> int:
    # A real-valued array plus its physical axis. Complex traces carry two components.
    points = 1 if request.kind in {"scalar", "status"} else request.points
    width = 24 if request.quantity in {"iq", "complex", "selected_trace"} else 16
    return max(65536, points * len(request.channels) * width + 4096)


def check_frame_capacity(request: AcquisitionRequest) -> None:
    size = reservation_bytes(request)
    if size > DEFAULT_BUFFER_BYTES:
        raise ValidationError(
            f"单帧估计需要 {size:,} 字节，超过保存容量 {DEFAULT_BUFFER_BYTES:,} 字节"
            f"（{len(request.channels)} 通道 × {request.points:,} 点），请减少通道或点数"
        )


@dataclass(frozen=True)
class JournalEntry:
    event: str
    details: dict[str, Any]


def _json(value: Any) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _atomic_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        output.write(_json(value))
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


class SegmentWriter:
    def __init__(self, folder: Path, *, seconds: float = 60, size: int = 64 * 1024 * 1024) -> None:
        self.folder, self.seconds, self.size = folder, seconds, size
        self.connection: sqlite3.Connection | None = None
        self.paths: list[str] = []
        self.opened = 0.0
        self.bytes = 0

    def _open(self) -> sqlite3.Connection:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"segment-{len(self.paths) + 1:05d}.sqlite3"
        # CSV discovery must never see an empty SQLite file during rotation.
        with NamedTemporaryFile(dir=self.folder, prefix=".creating-", delete=False) as temporary:
            staging = Path(temporary.name)
        try:
            with closing(sqlite3.connect(staging)) as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    PRAGMA synchronous=FULL;
                    PRAGMA user_version=2;
                    CREATE TABLE configs (id TEXT PRIMARY KEY, document TEXT NOT NULL);
                    CREATE TABLE frames (seq INTEGER PRIMARY KEY, config_id TEXT NOT NULL,
                        document TEXT NOT NULL, sha256 BLOB NOT NULL);
                    CREATE TABLE samples (seq INTEGER, idx INTEGER, document TEXT NOT NULL,
                        data BLOB NOT NULL, axis BLOB, sha256 BLOB NOT NULL, PRIMARY KEY(seq, idx));
                """)
            # Fail on collision, preserving any existing raw recording.
            if os.name == "nt":
                staging.rename(path)
            else:
                os.link(staging, path)
        finally:
            staging.unlink(missing_ok=True)
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA synchronous=FULL")
        self.paths.append(str(path))
        self.connection, self.opened, self.bytes = connection, time.monotonic(), 0
        return connection

    def append(self, sequence: int, batch: MeasurementBatch) -> str:
        if self.connection and (time.monotonic() - self.opened >= self.seconds or self.bytes >= self.size):
            self.close()
        connection = self.connection or self._open()
        config = _json(
            {"configuration": batch.configuration, "settings_timestamps": batch.settings_timestamps}
        )
        config_id = hashlib.sha256(config.encode("utf-8")).hexdigest()
        metadata = {
            f.name: getattr(batch, f.name)
            for f in fields(batch)
            if f.name not in {"configuration", "settings_timestamps", "measurements"}
        }
        metadata["measurement_count"] = len(batch.measurements)
        with connection:
            connection.execute("INSERT OR IGNORE INTO configs VALUES (?, ?)", (config_id, config))
            document = _json(metadata)
            digest = payload_digest(str(sequence), config_id, document)
            connection.execute(
                "INSERT INTO frames VALUES (?, ?, ?, ?)", (sequence, config_id, document, digest)
            )
            for index, sample in enumerate(batch.measurements):
                data = np.asarray(sample.values)
                axis = None if sample.axis is None else np.asarray(sample.axis)
                if data.dtype.hasobject or (axis is not None and axis.dtype.hasobject):
                    raise ValidationError("Object arrays cannot be recorded")
                if axis is not None and axis.shape != data.shape:
                    raise ValidationError("Axis/data length mismatch")
                descriptor = {
                    f.name: getattr(sample, f.name)
                    for f in fields(sample)
                    if f.name not in {"values", "axis"}
                }
                descriptor.update(
                    dtype=data.dtype.str,
                    shape=data.shape,
                    axis_dtype=None if axis is None else axis.dtype.str,
                    axis_shape=None if axis is None else axis.shape,
                )
                description = _json(descriptor)
                values = data.tobytes()
                horizontal = None if axis is None else axis.tobytes()
                sample_hash = payload_digest(digest, str(index), description, values, horizontal)
                connection.execute(
                    "INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?)",
                    (sequence, index, description, values, horizontal, sample_hash),
                )
        self.bytes += batch_bytes(batch)
        return self.paths[-1]

    def close(self) -> None:
        if self.connection:
            self.connection.close()
            self.connection = None


def read_frames(path: Path, after: int = 0, *, immutable: bool = False) -> Iterator[dict[str, Any]]:
    """Read legacy frames or verify version-two metadata, samples and axes."""
    # Closed segments have checkpointed their WAL. Immutable reads avoid SQLite
    # creating new -wal/-shm files in historical (possibly read-only) folders.
    # An active writer retains these sidecars and requires normal WAL visibility.
    closed = immutable or not any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm"))
    connection = sqlite3.connect(path.as_uri() + "?mode=ro" + ("&immutable=1" if closed else ""), uri=True)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (1, 2):
            raise ValidationError("Unsupported recording version")
        checksum = "sha256" if version == 2 else "NULL"
        verified_configs: set[str] = set()
        for sequence, config_id, document, config, digest in connection.execute(
            f"SELECT seq, config_id, frames.document, configs.document, {checksum} FROM frames "
            "JOIN configs ON configs.id=config_id WHERE seq>? ORDER BY seq",
            (after,),
        ):
            if config_id not in verified_configs:
                if hashlib.sha256(config.encode("utf-8")).hexdigest() != config_id:
                    raise ValueError(f"{path.name} 第 {sequence} 帧的配置校验值不匹配")
                verified_configs.add(config_id)
            if version == 2 and payload_digest(str(sequence), config_id, document) != digest:
                raise ValueError(f"{path.name} 第 {sequence} 帧的设备身份或帧元数据校验失败")
            frame = json.loads(document) | json.loads(config)
            frame.update(sequence=sequence, config_id=config_id, measurements=[])
            expected = frame.pop("measurement_count", None)
            for index, descriptor, data, axis, sample_hash in connection.execute(
                f"SELECT idx, document, data, axis, {checksum} FROM samples WHERE seq=? ORDER BY idx",
                (sequence,),
            ):
                if index != len(frame["measurements"]):
                    raise ValueError(f"记录第 {sequence} 帧的测量项编号不连续")
                location = f"{path.name} 第 {sequence} 帧第 {index + 1} 个测量项"
                try:
                    sample = json.loads(descriptor)
                    location += f" CH{sample.get('channel', 1)}"
                    axis_dtype, axis_shape = sample.pop("axis_dtype"), sample.pop("axis_shape")
                    if (axis is None) != (axis_dtype is None) or (axis is None) != (axis_shape is None):
                        raise ValueError("横轴描述和载荷不一致")
                    sample["values"] = _decode_array(data, sample.pop("dtype"), sample.pop("shape"))
                    sample["axis"] = None if axis is None else _decode_array(axis, axis_dtype, axis_shape)
                except (AttributeError, KeyError, ValueError, TypeError, OverflowError) as exc:
                    raise ValueError(f"{location} 数据描述无效：{exc}") from exc
                validate_sample(sample, location)
                if version == 2 and payload_digest(digest, str(index), descriptor, data, axis) != sample_hash:
                    raise ValueError(f"{location} 原始测量载荷校验失败")
                frame["measurements"].append(sample)
            if expected is not None and len(frame["measurements"]) != expected:
                raise ValueError(f"记录第 {sequence} 帧的测量项数与写入时不符")
            if not frame["measurements"]:
                raise ValueError(f"{path.name} 第 {sequence} 帧缺少测量项")
            yield frame
    finally:
        connection.close()


def _decode_array(data: bytes, dtype: str, shape: list[int]) -> np.ndarray:
    if not isinstance(dtype, str) or np.dtype(dtype).kind not in "fiuc":
        raise ValueError("数据类型无效")
    if not isinstance(shape, list) or any(type(n) is not int or n < 0 for n in shape):
        raise ValueError("数组形状无效")
    return np.frombuffer(data, dtype=dtype).reshape(shape)


def convert_csv(folder: Path) -> dict[str, Any]:
    """Checkpoint only after a complete frame is durable; truncate any uncommitted tail."""
    if manifest(folder).get("layout_version", 1) == 2:
        from lab_control.storage.analysis import convert_analysis

        return convert_analysis(folder)
    started = time.perf_counter()
    converted = 0
    maximum_lag = 0.0
    for path in sorted(folder.glob("segment-*.sqlite3")):
        checkpoint = path.with_suffix(".csv.checkpoint.json")
        state = (
            json.loads(checkpoint.read_text(encoding="utf-8"))
            if checkpoint.exists()
            else {"sequence": 0, "offset": 0, "frames": 0, "csv_format_version": 2}
        )
        # Existing checkpoints describe legacy headers. Never append a different
        # column layout to a previously committed CSV.
        csv_version = state.get("csv_format_version", 1)
        if csv_version not in (1, 2):
            raise ValidationError("Unsupported CSV format version")
        output_path = path.with_suffix(".csv")
        with output_path.open("a+b") as output:
            if output.seek(0, 2) < state["offset"]:
                raise OSError("CSV is shorter than its committed checkpoint")
            output.truncate(state["offset"])
            for frame in read_frames(path, state["sequence"]):
                text = io.StringIO(newline="")
                writer = csv.writer(text)
                if not state["offset"]:
                    writer.writerow(
                        [
                            "sequence",
                            "config_id",
                            "timestamp",
                            "channel",
                            "quantity",
                            "unit",
                            "quality",
                            "axis",
                            "axis_unit",
                            "real",
                            "imaginary",
                            *(TIMING_COLUMNS if csv_version == 2 else ()),
                        ]
                    )
                for sample in frame["measurements"]:
                    values = sample["values"].reshape(-1)
                    axis = sample["axis"]
                    axis = np.arange(values.size) if axis is None else axis.reshape(-1)
                    sample_timing = (
                        timing_columns(
                            frame.get("timing", {}),
                            sample.get("metadata", {}),
                            frame.get("time_basis", ""),
                        )
                        if csv_version == 2
                        else ()
                    )
                    points = zip(axis, values, strict=True)
                    missing = is_channel_overload(
                        sample["quality"], values, sample["axis"], sample.get("metadata", {})
                    )
                    for x, value in [(None, None)] if missing else points:
                        writer.writerow(
                            [
                                frame["sequence"],
                                frame["config_id"],
                                frame["timestamp"],
                                sample["channel"],
                                sample["quantity"],
                                sample["unit"],
                                sample["quality"],
                                x,
                                sample["axis_unit"],
                                np.real(value) if value is not None else None,
                                np.imag(value) if value is not None else None,
                                *sample_timing,
                            ]
                        )
                output.write(text.getvalue().encode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
                state = {
                    "sequence": frame["sequence"],
                    "offset": output.tell(),
                    "frames": state["frames"] + 1,
                    "csv_format_version": csv_version,
                }
                _atomic_json(checkpoint, state)
                try:
                    stamp = datetime.fromisoformat(frame["timestamp"])
                    maximum_lag = max(maximum_lag, (datetime.now(timezone.utc) - stamp).total_seconds())
                except (ValueError, TypeError):
                    pass
            converted += state["frames"]
    return {
        "converted": converted,
        "seconds": time.perf_counter() - started,
        "csv_lag_seconds": maximum_lag,
        "error": "",
    }


class Recording:
    """One bounded recording, with a single reservation for its next in-flight read."""

    def __init__(
        self,
        root: Path,
        mode: str,
        *,
        csv_interval: float = 5,
        wake: Callable[[], None] = lambda: None,
        max_frames: int = 64,
        max_bytes: int = DEFAULT_BUFFER_BYTES,
        context: SaveContext | None = None,
        prepare_storage: bool = True,
    ) -> None:
        if mode not in WORKSPACE_MODES:
            raise ValidationError("Invalid experiment mode")
        self.validate_csv_interval(csv_interval)
        self.started_monotonic = time.perf_counter()
        self.context = context or SaveContext(root / "data", mode, "continuous")
        self.context.validate(mode, "continuous")
        self.folder = self.context.folder
        self.raw_folder = self.context.raw_folder
        self.prepare_storage = prepare_storage
        self.csv_interval, self.wake = csv_interval, wake
        self.max_frames, self.max_bytes = max_frames, max_bytes
        self.lock = threading.RLock()
        self.event, self.csv_event = threading.Event(), threading.Event()
        self.queue: deque[tuple[int, MeasurementBatch, int] | JournalEntry] = deque()
        self.journal_sequence = 0
        self.journal_error = ""
        self.signal_gap: dict[str, Any] = {}
        self.configuration_discards = 0
        self.sampled_out = 0
        self.planned_saves = 0
        self.record_interval: float | None = None
        self.reserved = 0
        self.buffered = self.buffer_bytes = 0
        self.payload_bytes = 0
        self.capacity: dict[str, Any] = {}
        self.received = self.committed = self.converted = 0
        self.last_path = self.error = self.csv_error = self.pause_reason = ""
        self.stop_code = self.stop_reason = ""
        self.discarded_frames = 0
        self.integrity = CaptureIntegrity()
        self.write_seconds = self.csv_seconds = 0.0
        self.csv_lag_seconds = 0.0
        self.accepting, self.binary_done = True, False
        self.finished: Future[list[str]] = Future()
        self.finished.set_running_or_notify_cancel()
        self.segments = SegmentWriter(self.raw_folder)
        from lab_control.storage.recording_workers import BinaryRecordingWriter, CsvConversionSupervisor

        self.binary_writer = BinaryRecordingWriter(self)
        self.csv_supervisor = CsvConversionSupervisor(self)
        self.thread = threading.Thread(target=self._write_loop, name="binary-recording", daemon=True)
        self.csv_thread = threading.Thread(target=self._csv_loop, name="csv-supervisor", daemon=True)
        self.write_handles = ExitStack()
        try:
            if prepare_storage:
                self.context.prepare(writing=self.write_handles)
            self.thread.start()
            self.csv_thread.start()
        except BaseException:
            self.write_handles.close()
            if self.thread.is_alive():
                self.accepting = False
                self.event.set()
                self.thread.join()
            raise

    @staticmethod
    def validate_csv_interval(value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 3600:
            raise ValidationError("CSV conversion interval must be 1..3600 s")

    def reserve(self, size: int) -> bool:
        with self.lock:
            if not self.accepting or self.reserved:
                return False
            if self.buffered >= self.max_frames or self.buffer_bytes + size > self.max_bytes:
                self.pause_reason = (
                    f"记录已暂停：单帧估计需要 {size:,} 字节，超过保存容量 {self.max_bytes:,} 字节"
                    if size > self.max_bytes
                    else "记录已暂停：保存缓冲已满，正在排空已接收帧"
                )
                self.accepting = False
                self.event.set()
                return False
            self.reserved = size
            return True

    def cancel_reservation(self) -> None:
        with self.lock:
            self.reserved = 0
        self.event.set()

    def submit(self, batch: MeasurementBatch) -> bool:
        validate_recorded_batch(batch)
        completed = batch.performance.get("received_at_monotonic")
        if batch.timing.get("version") == 1 and isinstance(completed, (float, int)):
            batch = replace(
                batch,
                timing=FrozenDict(
                    {
                        **batch.timing,
                        "recording_elapsed_seconds": completed - self.started_monotonic,
                    }
                ),
            )
        size = batch_bytes(batch)
        with self.lock:
            if not self.reserved:
                raise RuntimeError("Recording frame requires a reservation")
            self.planned_saves += 1
            self.reserved = 0
            if self.error or self.buffer_bytes + size > self.max_bytes:
                self.pause_reason = self.error or "记录已暂停：本帧超出保存缓冲容量，未接纳该帧"
                self.accepting = False
                self.event.set()
                return False
            self.received += 1
            self.payload_bytes += size
            self.buffered += 1
            self.buffer_bytes += size
            self.queue.append((self.received, batch, size))
        self.event.set()
        return True

    def finish(self) -> Future[list[str]]:
        with self.lock:
            if self.signal_gap and self.accepting:
                self.note_event("acquisition_recovery_stopped", {**self.signal_gap, "stopped_at": utc_now()})
                self.signal_gap = {}
            self.accepting = False
        self.event.set()
        return self.finished

    def mark_interrupted(self, code: str, reason: str) -> None:
        with self.lock:
            if self.accepting and not self.stop_code:
                self.stop_code, self.stop_reason = code, reason
                self.pause_reason = self.pause_reason or reason

    def discard_revised_frame(self) -> None:
        """Count successful reads excluded by a genuine change of the requested channels."""
        with self.lock:
            if self.accepting:
                self.discarded_frames += 1

    def skip_frame(self) -> None:
        """A successful acquisition intentionally skipped by the explicit save interval."""
        with self.lock:
            self.sampled_out += 1

    def missing_frame(self, code: str, reason: str, *, terminal: bool = False) -> None:
        """Remember a non-transport gap until the next committed frame or stop."""
        with self.lock:
            if not self.accepting:
                return
            if code == "configuration_changed":
                self.configuration_discards += 1
            if not terminal and not self.received:
                return
            if not self.signal_gap:
                self.signal_gap = dict(id=uuid4().hex, started_at=utc_now(), code=code, error=reason)
                self.note_event("acquisition_interrupted", self.signal_gap)
            if terminal:
                self.mark_interrupted(code, reason)

    def resume_frame(self, batch: MeasurementBatch) -> MeasurementBatch:
        with self.lock:
            if not self.signal_gap:
                return batch
            gap = {**self.signal_gap, "resumed_at": batch.timestamp}
            self.signal_gap = {}
            self.note_event("acquisition_resumed", gap)
            return replace(batch, configuration=FrozenDict({**batch.configuration, "_acquisition_gap": gap}))

    def note_event(self, event: str, details: dict[str, Any]) -> None:
        """Order events with frames. The device worker writes its final event only after join."""
        if not self.prepare_storage:
            return
        with self.lock:
            if not self.accepting and not self.binary_done:
                return
            self.journal_sequence += 1
            entry = JournalEntry(
                event, {**details, "timestamp": utc_now(), "journal_sequence": self.journal_sequence}
            )
            if not self.binary_done:
                if len(self.queue) >= self.max_frames + 64:
                    self.journal_error = self.error = "采集缺口记录队列已满，记录已暂停"
                    self.accepting = False
                else:
                    self.queue.append(entry)
                self.event.set()
                return
            if event not in {"acquisition_finished", "acquisition_recovery_stopped"}:
                return
        self.write_event(entry)

    def write_event(self, entry: JournalEntry) -> None:
        try:
            with (self.raw_folder / "acquisition-events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(_json({"event": entry.event, **entry.details}) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            with self.lock:
                self.journal_error = self.error = f"采集缺口记录写入失败：{exc}"
                self.accepting = False
                self.event.set()
            raise RecordingError(self.outcome()) from exc
        with self.lock:
            if entry.event != "acquisition_started":
                self.integrity.event(entry.event, entry.details)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            state = "recording" if self.accepting else "draining"
            if self.error or self.stop_code:
                state = "partial" if self.committed else "failed"
            elif self.pause_reason or (self.binary_done and self.csv_error):
                state = "partial"
            elif self.binary_done:
                state = "complete" if self.converted == self.committed else "converting"
                if not self.committed:
                    state = "empty"
            integrity = self.integrity.snapshot()
            integrity["discarded_frames"] = self.discarded_frames + self.configuration_discards
            integrity["configuration_discards"] = self.configuration_discards
            return dict(
                recording_status=state,
                **integrity,
                complete=state == "complete" and not capture_warning(integrity),
                stop_code=self.stop_code,
                stop_reason=self.stop_reason,
                **self.capacity,
                acquired=self.planned_saves + self.sampled_out,
                planned_saves=self.planned_saves,
                record_interval=self.record_interval,
                received=self.received,
                pending=self.buffered,
                committed=self.committed,
                converted=self.converted,
                paused=self.pause_reason,
                error=self.error,
                csv_error=self.csv_error,
                binary_done=self.binary_done,
                last_path=self.last_path,
                write_seconds=self.write_seconds,
                csv_seconds=self.csv_seconds,
                csv_interval=self.csv_interval,
                csv_lag_seconds=self.csv_lag_seconds,
                buffer_bytes=self.buffer_bytes,
                folder=str(self.folder),
                started_local=self.context.started_at.isoformat(),
                started_utc=self.context.started_utc,
                analysis_state=(
                    "failed"
                    if self.csv_error
                    else "empty"
                    if self.binary_done and not self.committed
                    else "complete"
                    if self.binary_done and self.converted >= self.committed
                    else "generating"
                ),
            )

    def outcome(self) -> RecordingOutcome:
        with self.lock:
            return RecordingOutcome(
                tuple(self.segments.paths),
                self.received,
                self.committed,
                self.converted,
                self.error,
                self.csv_error,
                self.pause_reason,
            )

    def _write_loop(self) -> None:
        self.binary_writer.run()

    def _csv_loop(self) -> None:
        self.csv_supervisor.run()

    def _describe(self) -> None:
        if self.context.layout_version == 2:
            from lab_control.storage.analysis import write_description

            snapshot = self.snapshot()
            error = "；".join(filter(None, [recording_problem(snapshot), capture_warning(snapshot)]))
            write_description(
                self.folder, "保存未完整完成" if error else "原始数据已保存；分析 CSV 已完成", error=error
            )


def csv_worker(folder: Path) -> int:
    target = folder.resolve()
    if not target.is_dir():
        return 2
    try:
        result = convert_csv(target)
    except Exception as failure:
        result = {"error": str(failure)}
        try:
            if manifest(target).get("layout_version", 1) == 2:
                from lab_control.storage.analysis import write_description

                write_description(target, "分析 CSV 生成失败", error=str(failure))
        except (OSError, ValueError):
            pass
    try:
        _atomic_json(raw_folder(target) / "csv-status.json", result)
    except OSError:
        return 2
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--csv":
        raise SystemExit("Usage: python -m lab_control.storage.recording --csv RECORDING_FOLDER")
    raise SystemExit(csv_worker(Path(sys.argv[2])))
