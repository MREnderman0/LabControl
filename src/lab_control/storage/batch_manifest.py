"""Own the batch container explicitly. A copied device alone cannot claim its parent."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from lab_control.storage.layout import atomic_json

BATCH_FILE = "batch.json"
_lock = threading.RLock()


def load_batch(folder: Path) -> dict[str, Any] | None:
    path = folder / BATCH_FILE
    if path.is_symlink() or path.is_junction():
        raise ValueError("批次清单不能是链接")
    if not path.exists():
        return None
    with _lock:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("batch_id"), str)
        or not value["batch_id"]
        or not isinstance(value.get("members"), dict)
        or not value["members"]
        or any(
            not name or name in (".", "..") or Path(name).name != name or not isinstance(run, str) or not run
            for name, run in value["members"].items()
        )
    ):
        raise ValueError("批次清单格式无效")
    return value


def register_member(device: Path, batch_id: str, run_id: str) -> None:
    # Different devices may prepare simultaneously in one desktop runtime.
    with _lock:
        path = device.parent / BATCH_FILE
        doc = load_batch(device.parent) or {"version": 1, "batch_id": batch_id, "members": {}}
        if doc["batch_id"] != batch_id or device.name in doc["members"]:
            raise ValueError("批次标识或设备目录发生冲突")
        doc["members"][device.name] = run_id
        atomic_json(path, doc)


def preserve_batch_identity(folder: Path, batch_id: str, members: dict[str, str]) -> None:
    """Before renaming an identified legacy batch, retain its ownership outside the raw data."""
    with _lock:
        if load_batch(folder) is not None:
            return
        if not folder.name.endswith(f"_batch_{batch_id}") or not all(members.values()):
            raise ValueError("旧批次缺少原始标识，无法安全重命名")
        atomic_json(folder / BATCH_FILE, {"version": 1, "batch_id": batch_id, "members": members})
