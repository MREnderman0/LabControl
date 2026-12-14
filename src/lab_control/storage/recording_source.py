"""Shared read-only validation for historical processing and standalone CSV export."""

import csv
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator

import numpy as np

from lab_control.domain.processing import RecordedDevice
from lab_control.domain.recording import CaptureIntegrity, capture_warning, recording_problem
from lab_control.storage.layout import raw_folder
from lab_control.storage.raw_validation import validate_identity
from lab_control.storage.recording import read_frames


def source_warning(device: RecordedDevice, *, rebuilt_csv: bool = False, evidence: dict | None = None) -> str:
    """Summary-only in history lists. Processing and export also pass frame evidence."""
    summary = device.summary
    problem = recording_problem({**summary, "csv_error": ""} if rebuilt_csv else summary)
    warnings = [problem]
    if device.metadata.get("kind") == "continuous" and "committed" not in summary:
        warnings.append("缺少采集摘要，无法核实原始帧总数")
    elif summary.get("binary_done") is False or summary.get("analysis_state") == "generating":
        warnings.append("记录尚未完成收尾")
    elif summary.get("received", summary.get("committed")) != summary.get("committed"):
        warnings.append("接收和已提交帧数不一致")
    if not rebuilt_csv and summary.get("converted", summary.get("committed")) != summary.get("committed"):
        warnings.append(f"原 CSV 仅转换 {summary.get('converted')}/{summary.get('committed')} 帧")
    state = {**summary, **(evidence or {})}
    warnings.extend(
        [capture_warning(state), state.get("csv_warning", ""), state.get("verification_warning", "")]
    )
    if (
        (summary.get("complete") is False or summary.get("recording_status") in ("partial", "failed"))
        and not any(warnings)
        and not (rebuilt_csv and summary.get("csv_error"))
    ):
        warnings.append("原记录标记为未完整采集")
    return "；".join(dict.fromkeys(filter(None, warnings)))


def journal_integrity(folder: Path) -> CaptureIntegrity:
    evidence = CaptureIntegrity()
    path = raw_folder(folder) / "acquisition-events.jsonl"
    if path.is_symlink():
        evidence.finish_reason = "采集事件记录为链接，缺口数量未核实"
        return evidence
    if path.is_file():
        try:
            with path.open(encoding="utf-8-sig") as stream:
                for line in stream:
                    item = json.loads(line)
                    if not isinstance(item, dict) or not isinstance(item.get("event"), str):
                        raise ValueError("无效事件")
                    event = item.pop("event")
                    if event == "acquisition_resumed" and item.get("timestamp"):
                        item.setdefault("resumed_at", item["timestamp"])
                    evidence.event(event, item)
        except (OSError, TypeError, ValueError):
            evidence.finish_reason = "采集事件记录损坏，缺口数量未核实"
    return evidence


class SourceInspection:
    """Read raw evidence once. Compare an unfinished scalar CSV with the raw timestamps."""

    def __init__(self, device: RecordedDevice) -> None:
        self.device = device
        self.integrity = journal_integrity(device.folder)
        self.frames = self.rows = 0
        self.first_at = ""
        self.unverified_identity = False
        self.legacy_payload = False

    def frame(self, frame: dict) -> None:
        self.unverified_identity |= not validate_identity(frame, self.device.metadata)
        self.legacy_payload |= bool(frame.pop("_legacy_payload", False))
        if self.device.metadata.get("kind") == "single_frame":
            self.legacy_payload |= "archive_sha256" not in self.device.summary
        self.integrity.frame(frame)
        self.frames += 1
        self.rows += max(1, max(np.size(m["values"]) for m in frame["measurements"]))
        self.first_at = self.first_at or self.integrity.last_valid_at

    def snapshot(self) -> dict:
        state = self.integrity.snapshot()
        summary = self.device.summary
        # Prefer positive evidence even if a historical journal has since been lost.
        if type(summary.get("gap_count")) is int and summary["gap_count"] > state["gap_count"]:
            state.update(gap_count=summary["gap_count"], last_gap=summary.get("last_gap", {}))
        if not state["overload_counts"] and summary.get("overload_counts"):
            state["overload_counts"] = summary["overload_counts"]
        state["has_data_gaps"] = state["has_data_gaps"] or bool(summary.get("has_data_gaps"))
        state["discarded_frames"] = summary.get("discarded_frames", 0)
        state["configuration_discards"] = summary.get("configuration_discards", 0)
        state["verification_warning"] = "；".join(
            filter(
                None,
                (
                    "历史记录设备身份未完整核实" if self.unverified_identity else "",
                    "历史格式没有写入时载荷校验值" if self.legacy_payload else "",
                ),
            )
        )
        state.update(committed=self.frames, first_valid_at=self.first_at)
        if self.device.metadata.get("kind") == "continuous" and "committed" not in summary:
            state["csv_warning"] = self._compare_unfinished_csv()
        return state

    def _compare_unfinished_csv(self) -> str:
        from lab_control.storage.analysis import _local, _zone

        rows = 0
        first = last = ""
        try:
            for path in sorted(self.device.folder.glob("数据_*.csv")):
                if path.is_symlink():
                    return "原 CSV 为链接，未读取"
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.reader(stream)
                    header = next(reader)
                    for row in reader:
                        if len(row) != len(header):
                            return "原 CSV 行不完整，建议另存补导"
                        rows += 1
                        if header[0].startswith("本地时间"):
                            first = first or row[0]
                            last = row[0]
        except (OSError, csv.Error, UnicodeError, StopIteration, IndexError):
            return "原 CSV 无法核实，建议另存补导"
        if rows != self.rows:
            return f"原始 {self.frames} 帧应有 {self.rows} 行数据，原 CSV 有 {rows} 行，建议另存补导"
        zone = _zone(self.device.metadata)
        if first and (
            first != _local(self.first_at, zone) or last != _local(self.integrity.last_valid_at, zone)
        ):
            return "原 CSV 首末时间与原始帧不一致，建议另存补导"
        return ""


def segment_paths(raw: Path) -> list[Path]:
    paths = sorted(raw.glob("segment-*.sqlite3"), key=lambda p: (len(p.name), p.name))
    if any(p.name != f"segment-{i:05d}.sqlite3" for i, p in enumerate(paths, 1)):
        raise ValueError("原始数据片段缺失或编号不连续")
    return paths


def offline_device(folder: Path, metadata: dict[str, Any]) -> RecordedDevice:
    raw = raw_folder(folder)
    summary_path = raw / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8-sig")) if summary_path.exists() else {}
    if (
        not isinstance(summary, dict)
        or type(summary.get("committed", 0)) is not int
        or summary.get("committed", 0) < 0
    ):
        raise ValueError("采集摘要无效，不能确认原始帧数")
    if metadata.get("source") or metadata.get("derived") or summary.get("binary_done") is False:
        raise ValueError("请选择已结束的原始采集记录")
    device = RecordedDevice(folder, metadata, summary)
    source_paths(device)
    return device


@contextmanager
def _read_only_wal(path: Path, *, finalized: bool):
    """Deny existing and new writer handles while making a private Windows WAL copy."""
    with ExitStack() as stack:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = (
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            )
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = (wintypes.HANDLE,)
            close.restype = wintypes.BOOL
            try:
                for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
                    if item.name.endswith("-shm") and not item.exists():
                        continue
                    if item.is_symlink() or not item.is_file():
                        raise ValueError("原始数据库或旁路文件不可用")
                    # FILE_SHARE_READ (1) excludes both writers and deletes.
                    # Use the wide API for the original Unicode pathname, including non-BMP
                    # characters. Never fall back to copying via an unguarded file handle.
                    handle = create(str(item.absolute()), 0x80000000, 1, None, 3, 0, None)
                    if handle == wintypes.HANDLE(-1).value:
                        raise ctypes.WinError(ctypes.get_last_error())
                    stack.callback(close, handle)
            except OSError as exc:
                if exc.winerror in (2, 3, 206):
                    raise ValueError(f"原始数据库路径不可用，请核对目录（Windows {exc.winerror}）") from exc
                if exc.winerror == 5:
                    raise ValueError("原始数据库拒绝读取，请检查访问权限") from exc
                raise ValueError("原始数据库仍有活动写入或无法排除写入，请待收尾后重试") from exc
        elif not finalized:
            raise ValueError("无法核实原始数据库是否仍有活动写入，请使用 Windows 上的离线副本")
        yield


def check_offline_wals(raw: Path, *, finalized: bool = False) -> None:
    for wal in raw.glob("segment-*.sqlite3-wal"):
        with _read_only_wal(wal.with_suffix(".sqlite3"), finalized=finalized):
            pass


def source_paths(device: RecordedDevice) -> tuple[Path, ...]:
    raw = raw_folder(device.folder)
    check_offline_wals(raw, finalized=bool(device.summary.get("binary_done")))
    files = [raw / "recording.json", raw / "summary.json", raw / "acquisition-events.jsonl"]
    if device.metadata.get("kind") == "continuous" and "committed" not in device.summary:
        files += sorted(device.folder.glob("数据_*.csv"))
    segments = segment_paths(raw)
    declared = device.summary.get("segments")
    if declared is not None and (not isinstance(declared, list) or len(declared) != len(segments)):
        raise ValueError("原始片段数量与记录摘要不一致")
    if segments:
        files += segments
        files += [Path(str(segment) + "-wal") for segment in segments]
    else:
        files += [raw / "snapshot.json", raw / "samples.npz"]
        if device.metadata.get("kind") == "continuous" and device.summary.get("committed", 0):
            raise ValueError("原始数据片段缺失")
    return tuple(path for path in files if path.is_file())


@contextmanager
def source_segment(path: Path, *, finalized: bool = False):
    """Read a stable WAL on a private copy; SQLite never writes source sidecars."""
    wal = Path(str(path) + "-wal")
    if not wal.exists():
        yield path
        return
    with TemporaryDirectory(prefix="lab-history-") as temporary:
        target = Path(temporary) / path.name
        with _read_only_wal(path, finalized=finalized):
            shutil.copyfile(path, target)
            shutil.copyfile(wal, Path(str(target) + "-wal"))
        # Checkpoint only this disposable copy. Both count and frame reads then
        # see the same complete snapshot, including committed WAL transactions.
        with closing(sqlite3.connect(target)) as db:
            result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if result[0] or db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("离线副本的数据库或 WAL 校验失败")
        yield target


def _source_evidence(device: RecordedDevice) -> dict[Path, tuple]:
    """Check the whole input list and hash the mutable tail, even on coarse timestamp filesystems."""
    evidence: dict[Path, tuple] = {}
    for path in source_paths(device):
        stat = path.stat()
        evidence[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if path.name.endswith(".sqlite3-wal"):
            db = path.with_suffix(".sqlite3")
            with _read_only_wal(db, finalized=bool(device.summary.get("binary_done"))):
                for item in (db, path, Path(str(db) + "-shm")):
                    if item.is_file():
                        with item.open("rb") as stream:
                            digest = hashlib.file_digest(stream, "sha256").digest()
                        evidence[item] = (*evidence.get(item, ()), digest)
    return evidence


def iter_source_frames(device: RecordedDevice) -> Iterator[dict[str, Any]]:
    raw = raw_folder(device.folder)

    before = _source_evidence(device) if any(raw.glob("segment-*.sqlite3-wal")) else None
    yield from _source_frames(device, raw)
    if before is not None and before != _source_evidence(device):
        raise ValueError("离线恢复期间原始文件发生变化，请等待收尾或使用稳定副本")


def _source_frames(device: RecordedDevice, raw: Path) -> Iterator[dict[str, Any]]:
    paths = segment_paths(raw)
    total = previous = 0
    if paths:
        for path in paths:
            with source_segment(path, finalized=bool(device.summary.get("binary_done"))) as snapshot:
                with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    expected = db.execute("SELECT count(*) FROM frames").fetchone()[0]
                    legacy = db.execute("PRAGMA user_version").fetchone()[0] == 1
                count = 0
                # An orphan SHM alone must never cause SQLite to create a WAL in the source.
                for frame in read_frames(snapshot, immutable=True):
                    sequence = frame["sequence"]
                    if sequence != previous + 1:
                        raise ValueError("原始帧编号缺失、重复或乱序")
                    if not frame["measurements"]:
                        raise ValueError("原始帧缺少测量数据")
                    validate_identity(frame, device.metadata)
                    if legacy:
                        frame["_legacy_payload"] = True
                    count += 1
                    total += 1
                    previous = sequence
                    yield frame
                if count != expected:
                    raise ValueError("原始帧配置缺失，不能完整解析")
        committed = device.summary.get("committed")
        if committed is not None and total != committed:
            raise ValueError(f"原始帧数与记录摘要不一致：{total} / {committed}")
    elif (raw / "snapshot.json").is_file() or (raw / "samples.npz").is_file():
        from lab_control.storage.analysis import _snapshot

        yield _snapshot(raw)
    elif device.metadata.get("kind") != "continuous" or device.summary.get("committed") != 0:
        raise ValueError("原始数据缺失；无法确认这是空记录")
