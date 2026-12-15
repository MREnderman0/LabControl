"""Read-only writer checks shared by history, offline export and processing."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path

from lab_control.storage.processing_paths import filesystem_path


@cache
def _windows_api():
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
    return create, close


def _hold_read_only(stack: ExitStack, item: Path, label: str) -> None:
    if item.is_symlink() or not item.is_file():
        raise ValueError(f"{label}文件不可用，请核对目录")
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            # GENERIC_READ + FILE_SHARE_READ + OPEN_EXISTING. Never create, delete
            # or checkpoint an original. Deny writers for the lifetime of the handle.
            create, close = _windows_api()
            handle = create(str(filesystem_path(item)), 0x80000000, 1, None, 3, 0, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(close, handle)
        else:
            import fcntl

            stream = stack.enter_context(item.open("rb"))
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", 0) in (2, 3, 206):
            raise ValueError(f"{label}路径已变化或不可用，请刷新列表") from exc
        if isinstance(exc, PermissionError) and getattr(exc, "winerror", 5) == 5:
            raise ValueError(f"{label}拒绝读取，请检查访问权限") from exc
        raise ValueError(f"{label}被占用，仍有活动写入或无法排除写入，释放后会自动复核") from exc


@contextmanager
def read_only_wal(path: Path, *, finalized: bool) -> Iterator[None]:
    """Keep both files and any SHM protected together while taking a copy."""
    if os.name != "nt" and not finalized:
        raise ValueError("无法核实原始数据库是否仍有活动写入，请使用 Windows 上的离线副本")
    with ExitStack() as stack:
        _hold_read_only(stack, path, "原始数据库")
        _hold_read_only(stack, Path(str(path) + "-wal"), "原始数据库")
        shm = Path(str(path) + "-shm")
        if shm.exists() or shm.is_symlink():
            _hold_read_only(stack, shm, "原始数据库")
        yield


def unfinished(summary: dict) -> bool:
    return summary.get("binary_done") is False or summary.get("analysis_state") == "generating"


def check_recording_files(raw: Path, summary: dict, kind: str) -> bool:
    """Check live handles without reading payloads. Return True for recovery only."""
    if raw.is_symlink() or raw.is_junction():
        raise ValueError("不能核验原始数据目录链接")
    pending = unfinished(summary)
    finalized = summary.get("binary_done") is True
    with ExitStack() as stack:
        for name, label in (("recording.json", "采集记录"), ("analysis.lock", "CSV 转换")):
            path = raw / name
            if path.exists() or path.is_symlink():
                _hold_read_only(stack, path, label)
        # A segment is append-only and only the last one is writable. Check
        # all WALs independently, including those left by older conversions.
        tail = ""
        wal = False
        with os.scandir(raw) as files:
            for file in files:
                name = file.name
                if not name.startswith("segment-"):
                    continue
                if name.endswith(".sqlite3-wal"):
                    wal = True
                    with read_only_wal(raw / name[:-4], finalized=finalized):
                        pass
                elif name.endswith(".sqlite3") and (len(name), name) > (len(tail), tail):
                    tail = name
                elif name.endswith(".csv") and (pending or not finalized):
                    with ExitStack() as opened:
                        _hold_read_only(opened, raw / name, "CSV 转换")
        if tail:
            _hold_read_only(stack, raw / tail, "原始数据库")
        elif kind == "single_frame":
            for filename in ("snapshot.json", "samples.npz"):
                item = raw / filename
                if item.exists():
                    _hold_read_only(stack, item, "单帧数据")
            if pending and not (raw / "samples.npz").is_file():
                raise ValueError("单帧尚未完成收尾，缺少原始数组，暂时无法恢复")
        elif pending:
            raise ValueError("记录未正常收尾，未找到可核验的原始数据")
    return pending or (wal and not finalized)
