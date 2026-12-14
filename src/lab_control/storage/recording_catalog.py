"""Read-only history discovery. Processing products never become source recordings."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np

from lab_control.domain.processing import RecordedDevice, RecordingEntry
from lab_control.storage.batch_manifest import BATCH_FILE, load_batch
from lab_control.storage.layout import manifest, raw_folder
from lab_control.storage.recording_source import journal_integrity, source_warning
from lab_control.storage.repository import Repository

PROCESSING_FOLDER = "数据处理"


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def read_device(folder: Path) -> RecordedDevice:
    try:
        metadata = manifest(folder)
        if not metadata:
            if (folder / "_raw").is_dir():
                raise ValueError("原始记录清单 recording.json 缺失")
            # Older standalone snapshots can carry their identity inside the snapshot.
            snapshot = read_json(folder / "snapshot.json", {})
            if not snapshot and (folder / "samples.npz").is_file():
                with np.load(folder / "samples.npz", allow_pickle=False) as arrays:
                    if "metadata_json" in arrays:
                        snapshot = json.loads(str(arrays["metadata_json"].item()))
            metadata = {
                "kind": "single_frame",
                "identity": snapshot.get("identity"),
                "started_local": snapshot.get("timestamp", ""),
            }
        if not metadata.get("adapter_id") and metadata.get("identity"):
            from lab_control.domain.instruments import DeviceIdentity
            from lab_control.instruments.registry import match

            metadata["adapter_id"] = match(DeviceIdentity(**metadata["identity"])) or ""
        summary = read_json(raw_folder(folder) / "summary.json", {})
        if not isinstance(summary, dict):
            raise ValueError("采集摘要不是有效对象")
        count = summary.get("committed", 0)
        if type(count) is not int or count < 0:
            raise ValueError("采集摘要中的帧数无效")
        identity = metadata.get("identity")
        if identity is not None and not isinstance(identity, dict):
            raise ValueError("设备身份元数据无效")
        for key in ("adapter_id", "run_id", "slot_label", "started_local", "started_utc"):
            if metadata.get(key) is not None and not isinstance(metadata[key], str):
                raise ValueError(f"记录字段 {key} 无效")
        if identity and not isinstance(identity.get("model", ""), str):
            raise ValueError("设备型号无效")
        return RecordedDevice(folder, metadata, summary)
    except Exception as exc:
        return RecordedDevice(folder, {}, {}, f"记录无法读取：{exc}")


def _derived(device: RecordedDevice) -> bool:
    # Prior offline exports also carried a source path, but no explicit derived tag.
    return bool(device.metadata.get("derived") or device.metadata.get("source"))


def _history_status(device: RecordedDevice) -> RecordedDevice:
    """Summaries and the event journal suffice for the list. Read frames only on demand."""
    if device.error:
        return device
    evidence = journal_integrity(device.folder).snapshot()
    for key, value in device.summary.items():
        if key in evidence and not evidence[key]:
            evidence[key] = value
    return replace(device, warning=source_warning(device, evidence=evidence))


def _batch_members(folder: Path, batch_id: str) -> list[RecordedDevice]:
    try:
        manifest_doc = load_batch(folder)
    except (OSError, ValueError):
        return []
    if manifest_doc and manifest_doc["batch_id"] != batch_id:
        return []
    if manifest_doc:
        declared = []
        for name, run_id in manifest_doc["members"].items():
            child = folder / name
            expected = {"scope": "batch", "batch_id": batch_id, "run_id": run_id, "slot_label": name}
            if linked(child) or not child.is_dir() or not (raw_folder(child) / "recording.json").is_file():
                declared.append(RecordedDevice(child, expected, error=f"批次成员缺失或不可读取：{name}"))
                continue
            device = read_device(child)
            if not device.error and (
                _derived(device)
                or device.metadata.get("batch_id") != batch_id
                or device.metadata.get("scope") != "batch"
                or device.metadata.get("run_id") != run_id
            ):
                device = RecordedDevice(child, expected, error=f"批次成员与清单标识不一致：{name}")
            declared.append(device)
        return declared
    members = []
    for child in folder.iterdir():
        if child.name in {PROCESSING_FOLDER, ".processing-cache", BATCH_FILE} or linked(child):
            continue
        if not child.is_dir():
            continue
        if not any(
            (raw_folder(child) / name).is_file()
            for name in ("recording.json", "snapshot.json", "samples.npz")
        ):
            continue
        device = read_device(child)
        if _derived(device):
            continue
        if device.metadata.get("scope") == "batch" and device.metadata.get("batch_id") == batch_id:
            members.append(device)
    if not manifest_doc and len(members) < 2 and not folder.name.endswith(f"_batch_{batch_id}"):
        # A single unmarked legacy child may have been copied to an unrelated folder.
        return []
    return members


def validate_operation_scope(entry: RecordingEntry) -> None:
    """Re-check identities and the exact batch membership immediately before file operations."""
    folder = entry.folder
    if folder.parent == folder or linked(folder) or not entry.devices:
        raise ValueError("采集目录范围无效")
    for original in entry.devices:
        if original.error:
            raise ValueError(original.error)
        device = read_device(original.folder)
        if (
            device.error
            or _derived(device)
            or device.metadata != original.metadata
            or not device.metadata.get("identity")
            and not device.metadata.get("run_id")
        ):
            raise ValueError("记录身份缺失或已变化，请刷新后核对")
    if entry.scope == "single_device":
        if len(entry.devices) != 1 or entry.devices[0].folder != folder:
            raise ValueError("单设备目录范围不一致")
        metadata = entry.devices[0].metadata
        if metadata.get("scope") == "batch" and (
            (folder.parent / BATCH_FILE).exists()
            or folder.parent.name.endswith(f"_batch_{metadata.get('batch_id')}")
        ):
            raise ValueError("无法确认完整批次，已阻止单独操作批次成员")
        return
    batch = load_batch(folder)
    batch_id = entry.devices[0].metadata.get("batch_id")
    if not batch_id or any(
        d.folder.parent != folder
        or d.metadata.get("batch_id") != batch_id
        or d.metadata.get("scope") != "batch"
        for d in entry.devices
    ):
        raise ValueError("批次标识不一致")
    members = {d.folder.name: d.metadata.get("run_id") for d in entry.devices}
    if batch and (batch["batch_id"] != batch_id or batch["members"] != members):
        raise ValueError("批次成员与清单不一致，请核对原始目录")
    if not batch and not folder.name.endswith(f"_batch_{batch_id}"):
        raise ValueError("旧批次缺少可核对的根目录标识，请单独备份原始数据")
    for child in folder.iterdir():
        if child.name == BATCH_FILE and batch:
            continue
        if (
            not linked(child)
            and child.is_dir()
            and child.name in {*members, PROCESSING_FOLDER, ".processing-cache"}
        ):
            continue
        raise ValueError("批次目录包含其他文件或设备，已停止整批文件操作")


def scan_recordings(roots: tuple[Path, ...]) -> tuple[RecordingEntry, ...]:
    devices: dict[Path, RecordedDevice] = {}
    manifests: dict[Path, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        if linked(root) or root.name == PROCESSING_FOLDER or root.name.startswith(".processing-"):
            continue
        root = root.resolve()
        for parent, children, files in os.walk(root, followlinks=False):
            folder = Path(parent)
            if BATCH_FILE in files:
                try:
                    if batch_doc := load_batch(folder):
                        manifests[folder] = batch_doc["batch_id"]
                except (OSError, ValueError):
                    pass
            children[:] = [
                name
                for name in children
                if name != PROCESSING_FOLDER
                and not name.startswith(".processing-")
                and not linked(folder / name)
            ]
            if any(name in files for name in ("recording.json", "snapshot.json", "samples.npz")):
                capture = folder.parent if folder.name == "_raw" else folder
                device = read_device(capture)
                if not _derived(device):
                    devices.setdefault(capture, device)
                children.clear()
    batches: dict[Path, set[str]] = {}
    for device in devices.values():
        batch_id = device.metadata.get("batch_id")
        if device.metadata.get("scope") == "batch" and isinstance(batch_id, str) and batch_id:
            batches.setdefault(device.folder.parent, set()).add(batch_id)
    for folder, declared_id in manifests.items():
        batches[folder] = {declared_id}
    grouped_members = set()
    for batch_folder, ids in batches.items():
        if len(ids) != 1:
            continue
        for member in _batch_members(batch_folder, next(iter(ids))):
            devices[member.folder] = member
            grouped_members.add(member.folder)
    grouped: dict[Path, list[RecordedDevice]] = {}
    for device in devices.values():
        batch = device.folder in grouped_members
        folder = device.folder.parent if batch else device.folder
        grouped.setdefault(folder, []).append(device)
    entries = []
    for folder, members in grouped.items():
        scope = "batch" if any(d.folder != folder for d in members) else "single_device"
        starts = [d.metadata.get("started_local") or d.metadata.get("started_utc") or "" for d in members]
        entries.append(
            RecordingEntry(
                folder,
                scope,
                min(filter(None, starts), default="时间未知"),
                tuple(_history_status(d) for d in sorted(members, key=lambda d: d.label)),
            )
        )

    def sort_key(entry):
        try:
            return datetime.fromisoformat(entry.started).timestamp()
        except (ValueError, TypeError):
            return 0.0

    return tuple(sorted(entries, key=sort_key, reverse=True))


class RecordingCatalog:
    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def roots(self) -> tuple[Path, ...]:
        roots = [self.repository.data_root, self.repository.root / "data"]
        roots.extend(Path(value) for value in self.repository.load_workspace("processing/roots", []))
        # A crash after publishing a move but before saving its new root remains
        # discoverable on restart. Never replay a deletion from this journal.
        for journal in (self.repository.root / "processing-operations").glob("*.json"):
            try:
                destination = read_json(journal, {}).get("destination")
                if destination and Path(destination).is_dir():
                    roots.append(Path(destination))
            except (OSError, ValueError, TypeError):
                continue
        return tuple(dict.fromkeys(path.resolve() for path in roots))

    def add_root(self, path: Path) -> None:
        path = path.resolve(strict=True)
        if not path.is_dir():
            raise ValueError("请选择采集文件夹或数据根目录")
        with self.repository.lock:
            roots = self.repository.load_workspace("processing/roots", [])
            self.repository.save_workspace("processing/roots", list(dict.fromkeys([*roots, str(path)])))

    def scan(self) -> tuple[RecordingEntry, ...]:
        return scan_recordings(self.roots())
