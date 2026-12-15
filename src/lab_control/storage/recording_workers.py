"""Binary and CSV worker responsibilities, coordinated by the Recording facade."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from lab_control.storage import recording as format

if TYPE_CHECKING:
    from lab_control.storage.recording import Recording

CSV_STALL_SECONDS = 300.0
CAPACITY_INTERVAL = 10.0
_cleanup_lock = threading.Lock()
_cleanup_folders: set[Path] = set()


def conversion_cleanup_pending(folder: Path) -> bool:
    with _cleanup_lock:
        return folder.resolve() in _cleanup_folders


def _reap_later(process: format.subprocess.Popen, folder: Path) -> None:
    """Retain the slot and block file operations until the owned worker exits."""
    key = folder.resolve()
    with _cleanup_lock:
        _cleanup_folders.add(key)

    def reap():
        while True:
            try:
                process.wait()
                break
            except OSError:
                time.sleep(1)
        with _cleanup_lock:
            _cleanup_folders.discard(key)
        format._CSV_SLOTS.release()

    threading.Thread(target=reap, daemon=True, name="csv-cleanup").start()


def _sample_capacity(recording: Recording) -> None:
    """Sample away from the writer and device threads. Never gate capture on an estimate."""
    if not recording.prepare_storage:
        return
    try:
        free = shutil.disk_usage(recording.raw_folder).free
    except OSError:
        return
    elapsed = time.perf_counter() - recording.started_monotonic
    with recording.lock:
        seconds = (
            int(free * elapsed / recording.payload_bytes)
            if elapsed >= 1 and recording.payload_bytes
            else None
        )
        low = free < 1024**3 or (seconds is not None and seconds < 600)
        recording.capacity = {
            "disk_free_bytes": free,
            "estimated_raw_seconds": seconds,
            "capacity_warning": f"保存盘剩余 {free / 1024**3:.2f} GiB，请检查可用空间" if low else "",
        }


class ConversionProgress:
    """Watch only the current conversion's durable checkpoints, never new binary frames."""

    def __init__(self, recording: Recording) -> None:
        self.raw = recording.raw_folder
        self.changed_at = time.monotonic()
        self.last_check = self.changed_at
        self.stamp = self._checkpoint()

    def _checkpoint(self) -> int:
        try:
            current = self.raw / "analysis-checkpoint.json"
            if current.is_file():
                return current.stat().st_mtime_ns
            return max(
                (p.stat().st_mtime_ns for p in self.raw.glob("segment-*.csv.checkpoint.json")), default=0
            )
        except OSError:
            return self.stamp if hasattr(self, "stamp") else 0

    def stalled(self) -> bool:
        now = time.monotonic()
        if now - self.last_check < min(1.0, CSV_STALL_SECONDS):
            return False
        self.last_check = now
        stamp = self._checkpoint()
        if stamp != self.stamp:
            self.stamp, self.changed_at = stamp, now
        return now - self.changed_at >= CSV_STALL_SECONDS


class BinaryRecordingWriter:
    def __init__(self, recording: Recording) -> None:
        self.recording = recording

    def run(self) -> None:
        recording = self.recording
        try:
            while True:
                recording.event.clear()
                with recording.lock:
                    item = recording.queue.popleft() if recording.queue else None
                    done = not recording.accepting and not recording.reserved and item is None
                if done:
                    break
                if item is None:
                    recording.event.wait()
                    continue
                if isinstance(item, format.JournalEntry):
                    recording.write_event(item)
                    recording.wake()
                    continue
                sequence, batch, size = item
                started = time.perf_counter()
                path = recording.segments.append(sequence, batch)
                with recording.lock:
                    recording.committed += 1
                    recording.integrity.frame(batch)
                    recording.buffered -= 1
                    recording.buffer_bytes -= size
                    recording.last_path, recording.write_seconds = path, time.perf_counter() - started
                recording.wake()
        except Exception as exc:
            with recording.lock:
                recording.error = str(exc)
                recording.pause_reason = "记录已暂停：二进制写入失败 · " + str(exc)
                recording.accepting = False
                # Counts retain uncommitted evidence; completed failures need not
                # retain up to 128 MiB of arrays for the lifetime of the runtime.
                recording.queue.clear()
                recording.buffer_bytes = 0
        finally:
            try:
                recording.segments.close()
            except Exception as exc:
                with recording.lock:
                    recording.error = recording.error or str(exc)
                    recording.pause_reason = "记录已暂停：二进制文件收尾失败 · " + str(exc)
                    recording.accepting = False
            with recording.lock:
                recording.binary_done = True
            recording.csv_event.set()
            recording.wake()


class CsvConversionSupervisor:
    def __init__(self, recording: Recording) -> None:
        self.recording = recording

    def run(self) -> None:
        recording = self.recording
        process: format.subprocess.Popen | None = None
        target_count = 0
        next_at = time.monotonic() + recording.csv_interval
        sample_at = 0.0
        progress = None
        try:
            while True:
                recording.csv_event.clear()
                if time.monotonic() >= sample_at:
                    _sample_capacity(recording)
                    sample_at = time.monotonic() + CAPACITY_INTERVAL
                if process is not None and process.poll() is not None:
                    completed, process = process, None
                    try:
                        status_path = recording.raw_folder / "csv-status.json"
                        status = json.loads(status_path.read_text(encoding="utf-8"))
                    finally:
                        format._CSV_SLOTS.release()
                    with recording.lock:
                        recording.converted = int(status.get("converted", recording.converted))
                        recording.csv_seconds = float(status.get("seconds", 0))
                        recording.csv_lag_seconds = float(status.get("csv_lag_seconds", 0))
                        recording.csv_error = status.get("error", "") or (
                            f"CSV process exited {completed.returncode}" if completed.returncode else ""
                        )
                        if not recording.csv_error and recording.converted < target_count:
                            recording.csv_error = "CSV conversion did not reach the committed target"
                    next_at = time.monotonic() + recording.csv_interval
                    recording.wake()
                elif process is not None and progress is not None and progress.stalled():
                    raise TimeoutError(
                        f"CSV 转换超时，连续 {CSV_STALL_SECONDS:g} 秒未更新检查点，可从原始记录重新导出"
                    )
                with recording.lock:
                    done, committed, converted, error = (
                        recording.binary_done,
                        recording.committed,
                        recording.converted,
                        recording.csv_error,
                    )
                if (
                    process is None
                    and committed > converted
                    and not error
                    and (done or time.monotonic() >= next_at)
                    and format._CSV_SLOTS.acquire(blocking=False)
                ):
                    try:
                        from lab_control.launcher import worker_command

                        progress = ConversionProgress(recording)
                        process = format.subprocess.Popen(
                            worker_command(recording.folder),
                            stdin=format.subprocess.DEVNULL,
                            stdout=format.subprocess.DEVNULL,
                            stderr=format.subprocess.DEVNULL,
                            creationflags=getattr(format.subprocess, "CREATE_NO_WINDOW", 0),
                        )
                        target_count = committed
                    except Exception:
                        format._CSV_SLOTS.release()
                        raise
                if done and process is None and (committed <= converted or error):
                    break
                recording.csv_event.wait(0.1 if process else min(0.25, max(0.01, next_at - time.monotonic())))
            if recording.folder.exists():
                if (
                    recording.context.layout_version == 2
                    and recording.prepare_storage
                    and recording.committed
                    and not recording.error
                    and not recording.csv_error
                ):
                    from lab_control.storage.analysis import validate_final_checkpoint

                    validate_final_checkpoint(
                        recording.folder, recording.committed, len(recording.segments.paths)
                    )
                format._atomic_json(
                    recording.raw_folder / "summary.json",
                    recording.snapshot() | {"version": 1, "segments": recording.segments.paths},
                )
                recording._describe()
        except Exception as exc:
            message = str(exc)
            if process is not None:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except (OSError, format.subprocess.TimeoutExpired) as cleanup:
                    message += f" · CSV 子进程未确认退出：{cleanup}"
                    _reap_later(process, recording.folder)
                else:
                    format._CSV_SLOTS.release()
            with recording.lock:
                recording.csv_error = message
            recording.wake()
            # Preserve binary writing even if conversion cannot start.
            recording.thread.join()
            if recording.folder.exists():
                try:
                    format._atomic_json(
                        recording.raw_folder / "summary.json",
                        recording.snapshot() | {"version": 1, "segments": recording.segments.paths},
                    )
                    recording._describe()
                except Exception:
                    pass  # The in-memory error/counts remain available if the disk itself failed.
        finally:
            # Even a secondary summary/description failure must settle waiters.
            try:
                recording.write_handles.close()
            except OSError as exc:
                recording.csv_error = recording.csv_error or str(exc)
            if not recording.finished.done():
                recording.finished.set_result(list(recording.segments.paths))
            recording.wake()
