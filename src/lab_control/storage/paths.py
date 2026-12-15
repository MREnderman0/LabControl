"""Immutable save destinations. Constructing a context performs no filesystem writes."""

from __future__ import annotations

import json
import re
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from lab_control.domain.instruments import DeviceIdentity, ValidationError, jsonable, readable_serial
from lab_control.domain.workspace import WORKSPACE_MODES
from lab_control.storage.batch_manifest import register_member
from lab_control.storage.provenance import acquisition_build

SaveKind = Literal["single_frame", "continuous"]


def local_now() -> datetime:
    return datetime.now().astimezone()


def filename_part(value: str, fallback: str = "unknown") -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")[:48].rstrip(" .")
    if not value:
        value = fallback
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", value, re.I):
        value = "_" + value
    return value


def _time_name(started_at: datetime) -> str:
    return started_at.strftime("%H-%M-%S-") + f"{started_at.microsecond // 1000:03d}"


def _validate_time(started_at: datetime) -> None:
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValidationError("Save start time must include a timezone")


@dataclass(frozen=True)
class BatchSaveContext:
    root: Path
    started_at: datetime = field(default_factory=lambda: local_now())
    batch_id: str = field(default_factory=lambda: uuid4().hex[:12])

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.absolute())
        _validate_time(self.started_at)

    @property
    def folder(self) -> Path:
        return (
            self.root
            / "批量采集"
            / self.started_at.strftime("%Y-%m-%d")
            / f"{_time_name(self.started_at)}_batch_{filename_part(self.batch_id)}"
        )


@dataclass(frozen=True)
class SaveContext:
    root: Path
    mode: str
    kind: SaveKind
    device_id: str = ""
    identity: DeviceIdentity | None = None
    adapter_id: str = ""
    started_at: datetime = field(default_factory=lambda: local_now())
    run_id: str = field(default_factory=lambda: uuid4().hex[:12])
    batch: BatchSaveContext | None = None
    layout_version: int = 2
    slot: str = ""
    slot_label: str = ""
    channel_names: dict[str, str] = field(default_factory=dict, hash=False)
    resource: str = ""
    export_parent: Path | None = None
    require_existing_root: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.absolute())
        if self.export_parent is not None and (
            not self.export_parent.is_absolute() or self.kind != "single_frame" or self.batch is not None
        ):
            raise ValidationError("请选择单帧导出的绝对目录")
        if self.mode not in WORKSPACE_MODES or self.kind not in {"single_frame", "continuous"}:
            raise ValidationError("Invalid save mode or type")
        if self.batch:
            object.__setattr__(self, "root", self.batch.root)
            object.__setattr__(self, "started_at", self.batch.started_at)
        _validate_time(self.started_at)
        if self.layout_version not in (1, 2):
            raise ValidationError("Unsupported recording layout version")

    @property
    def raw_folder(self) -> Path:
        return self.folder / "_raw" if self.layout_version == 2 else self.folder

    @property
    def started_utc(self) -> str:
        return self.started_at.astimezone(UTC).isoformat()

    @property
    def folder(self) -> Path:
        identity = self.identity
        model = filename_part(
            (identity.model if identity else "").strip() or self.adapter_id or self.device_id,
            "unknown-device",
        )
        serial = identity.serial if identity else ""
        if serial.strip().upper() in {"", "0", "N/A", "UNKNOWN"}:
            serial = self.device_id or "unknown-id"
        device = f"{model}_{filename_part(serial)}_{self.kind}_{filename_part(self.run_id)}"
        if self.slot:
            device = f"{filename_part(self.slot_label or self.slot)}_{device}"
        if self.batch:
            return self.batch.folder / device
        parent = self.export_parent or self.root / "单设备采集" / self.started_at.strftime("%Y-%m-%d")
        return parent / f"{_time_name(self.started_at)}_{device}"

    def validate(self, mode: str, kind: SaveKind) -> None:
        if self.mode != mode or self.kind != kind:
            raise ValidationError("Save context does not match the requested mode/type")

    def prepare(self, *, writing: ExitStack | None = None) -> Path:
        """Reserve a new leaf exclusively. Existing data is never overwritten."""
        folder = self.folder
        if self.require_existing_root and self.export_parent is None:
            # A disconnected custom mount must not be silently recreated on another drive.
            # Reserve below the captured root, without filesystem work at context creation.
            parent = self.root
            try:
                for part in folder.relative_to(parent).parts[:-1]:
                    parent = parent / part
                    parent.mkdir(exist_ok=True)
                folder.mkdir()
            except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
                raise OSError(f"采集保存位置不可用，请恢复目录或在系统设置中更换位置：{self.root}") from exc
        else:
            folder.mkdir(parents=True, exist_ok=False)
        self.raw_folder.mkdir(exist_ok=True)
        metadata = {
            "version": 1,
            "acquisition_build": acquisition_build(),
            "layout_version": self.layout_version,
            "run_id": self.run_id,
            "kind": self.kind,
            "mode": self.mode,
            "scope": "batch" if self.batch else "single_device",
            "batch_id": self.batch.batch_id if self.batch else None,
            "started_local": self.started_at.isoformat(),
            "started_utc": self.started_utc,
            "device_id": self.device_id,
            "adapter_id": self.adapter_id,
            "slot": self.slot,
            "slot_label": self.slot_label,
            "channel_names": self.channel_names,
            "identity": jsonable(self.identity),
        }
        if self.identity and not readable_serial(self.identity.serial) and self.resource:
            metadata["resource"] = self.resource
        # Keep the original write handle through binary and CSV finalization.
        # A history reader can detect it without creating files or trusting a PID.
        with ExitStack() as opened:
            stream = opened.enter_context((self.raw_folder / "recording.json").open("x", encoding="utf-8"))
            if writing is not None and sys.platform != "win32":
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            json.dump(metadata, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            if writing is not None:
                writing.enter_context(opened.pop_all())
        if self.batch:
            register_member(folder, self.batch.batch_id, self.run_id)
        if self.layout_version == 2:
            from lab_control.storage.analysis import write_description

            write_description(folder, "准备保存数据")
        return folder
