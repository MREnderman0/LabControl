"""Shared read-only validation for historical processing and standalone CSV export."""

import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator

from lab_control.domain.processing import RecordedDevice
from lab_control.domain.recording import recording_problem
from lab_control.storage.layout import raw_folder
from lab_control.storage.recording import read_frames


def source_warning(device: RecordedDevice, *, rebuilt_csv: bool = False) -> str:
    summary = device.summary
    problem = recording_problem({**summary, "csv_error": ""} if rebuilt_csv else summary)
    if device.metadata.get("kind") == "continuous" and "committed" not in summary:
        return problem or "缺少采集摘要，无法核实原始帧总数"
    return problem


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


def source_paths(device: RecordedDevice) -> tuple[Path, ...]:
    raw = raw_folder(device.folder)
    if any(raw.glob("segment-*.sqlite3-wal")) and not device.summary.get("binary_done"):
        raise ValueError("原始数据库仍有活动写入，请待收尾后重试")
    files = [raw / "recording.json", raw / "summary.json", raw / "acquisition-events.jsonl"]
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
def source_segment(path: Path):
    """Read a finalized WAL on a private copy; SQLite never writes source sidecars."""
    wal = Path(str(path) + "-wal")
    if not wal.exists():
        yield path
        return
    with TemporaryDirectory(prefix="lab-history-") as temporary:
        target = Path(temporary) / path.name
        shutil.copyfile(path, target)
        shutil.copyfile(wal, Path(str(target) + "-wal"))
        # Checkpoint only this disposable copy. Both count and frame reads then
        # see the same complete snapshot, including committed WAL transactions.
        with closing(sqlite3.connect(target)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        yield target


def iter_source_frames(device: RecordedDevice) -> Iterator[dict[str, Any]]:
    raw = raw_folder(device.folder)
    paths = segment_paths(raw)
    total = previous = 0
    if paths:
        for path in paths:
            with source_segment(path) as snapshot:
                with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    expected = db.execute("SELECT count(*) FROM frames").fetchone()[0]
                count = 0
                for frame in read_frames(snapshot):
                    sequence = frame["sequence"]
                    if sequence != previous + 1:
                        raise ValueError("原始帧编号缺失、重复或乱序")
                    if not frame["measurements"]:
                        raise ValueError("原始帧缺少测量数据")
                    actual = frame.get("identity") or {}
                    expected_identity = device.metadata.get("identity") or {}
                    if any(
                        actual.get(key)
                        and expected_identity.get(key)
                        and actual[key] != expected_identity[key]
                        for key in ("manufacturer", "model", "serial")
                    ):
                        raise ValueError(f"第 {sequence} 帧的设备身份与记录清单不一致")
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
