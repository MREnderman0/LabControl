"""On-demand, read-only checks of historical continuous recordings."""

import csv
import json
import sqlite3
from contextlib import closing
from typing import Any

from lab_control.instruments.registry import DEVICE_DEFINITIONS
from lab_control.storage.layout import raw_folder
from lab_control.storage.processing import ProcessingCancelled
from lab_control.storage.recording_catalog import linked, read_device
from lab_control.storage.recording_guard import unfinished
from lab_control.storage.recording_source import offline_device, segment_paths, source_segment


def priority(device):
    summary = device.summary
    if device.error:
        return 0
    if device.metadata.get("kind") != "continuous":
        return None
    if summary.get("csv_error") or summary.get("converted", summary.get("committed")) != summary.get(
        "committed"
    ):
        return 1
    if "committed" not in summary:
        return 2
    if not summary["committed"]:
        return 3
    if device.warning or summary.get("complete") is False:
        return 4
    return None


def check_recording(folder, cancel):
    device = read_device(folder)
    if device.error:
        raise ValueError(device.error)
    if linked(folder) or linked(raw_folder(folder)):
        raise ValueError("不能检查目录链接")
    device = offline_device(folder, device.metadata)
    result: dict[str, Any] = {"frames": 0, "first": "", "last": "", "csv": None, "warnings": []}
    for path in segment_paths(raw_folder(folder)):
        if cancel.is_set():
            raise ProcessingCancelled("已取消核对")
        if linked(path):
            raise ValueError("不能检查链接片段")
        with source_segment(path, finalized=bool(device.summary.get("binary_done"))) as source:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                count, low, high = db.execute("SELECT count(*), min(seq), max(seq) FROM frames").fetchone()
                if not count:
                    continue
                if low != result["frames"] + 1 or high != result["frames"] + count:
                    raise ValueError("帧序号不连续")
                for seq, doc in db.execute(
                    "SELECT seq,document FROM frames WHERE seq IN (?,?) ORDER BY seq", (low, high)
                ):
                    stamp = json.loads(doc).get("timestamp", "")
                    result["first"] = result["first"] or stamp
                    result["last"] = stamp
                result["frames"] += count
    if unfinished(device.summary):
        result["warnings"].append("原记录未正常收尾，采集完整性未确认")
    if result["frames"] != device.summary.get("committed"):
        result["warnings"].append("原始帧与提交数不一致或摘要缺失")
    definition = DEVICE_DEFINITIONS.get(device.metadata.get("adapter_id") or "")
    if definition and definition.offline_processing and definition.offline_processing.kind == "scalar":
        rows = 0
        for path in sorted(folder.glob("数据_*.csv")):
            if linked(path):
                raise ValueError("不能读取 CSV 链接")
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.reader(stream, strict=True)
                header = next(reader, None)
                if not header:
                    raise ValueError("CSV 表头缺失")
                for row in reader:
                    if rows % 1024 == 0 and cancel.is_set():
                        raise ProcessingCancelled("已取消核对")
                    if len(row) != len(header):
                        raise ValueError("CSV 行宽与表头不一致")
                    rows += 1
        result["csv"] = rows
        if rows != result["frames"]:
            result["warnings"].append("标量 CSV 与原始帧数不同")
    return result
