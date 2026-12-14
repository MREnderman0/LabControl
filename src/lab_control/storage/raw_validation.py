"""Value, provenance and payload checks shared by online CSV and historical readers."""

import hashlib
from pathlib import Path

import numpy as np

from lab_control.domain.instruments import is_channel_overload


def payload_digest(*parts: str | bytes | None) -> bytes:
    digest = hashlib.sha256()
    for part in parts:
        if isinstance(part, str):
            part = part.encode("utf-8")
        length = -1 if part is None else len(part)
        digest.update(length.to_bytes(8, "big", signed=True))
        if part:
            digest.update(part)
    return digest.digest()


def archive_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_identity(frame: dict, metadata: dict) -> bool:
    actual = frame.get("identity") or {}
    expected = metadata.get("identity") or {}
    verified = True
    for field in ("manufacturer", "model", "serial"):
        if not actual.get(field) or not expected.get(field):
            verified = False
        elif actual[field] != expected[field]:
            raise ValueError(f"第 {frame['sequence']} 帧的设备身份与记录清单不一致（{field}）")
    return verified


def validate_sample(sample: dict, location: str) -> None:
    values = np.asarray(sample["values"])
    axis = sample.get("axis")
    metadata = sample.get("metadata", {})
    quality = sample.get("quality", "good")
    if is_channel_overload(quality, values, axis, metadata):
        return
    if quality not in ("good", "simulated"):
        raise ValueError(f"{location} 测量质量无效（{quality}）")
    if not values.size and axis is None and "display_value" in metadata:
        # Historical readback/status frames sometimes contain text only.
        return
    if not values.size or values.dtype.kind not in "fiuc" or not np.isfinite(values).all():
        raise ValueError(f"{location} 记录包含无效测量值")
    if axis is not None:
        axis = np.asarray(axis)
        if axis.dtype.kind not in "fiu" or axis.shape != values.shape or not np.isfinite(axis).all():
            raise ValueError(f"{location} 曲线横轴无效或与数据形状不一致")
