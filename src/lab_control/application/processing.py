"""Offline history jobs and whole-capture file operations. Never opens hardware."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from lab_control.domain.processing import RecordingEntry
from lab_control.storage.batch_manifest import preserve_batch_identity
from lab_control.storage.layout import atomic_json, raw_folder
from lab_control.storage.processing import ProcessingCancelled, image_home, process_device
from lab_control.storage.processing_paths import filesystem_path
from lab_control.storage.recording_catalog import (
    RecordingCatalog,
    linked,
    read_device,
    read_json,
    validate_operation_scope,
)
from lab_control.storage.recording_guard import check_recording_files
from lab_control.storage.recording_workers import conversion_cleanup_pending
from lab_control.storage.repository import Repository


@dataclass(frozen=True)
class HistoryAccess:
    process_error: str = ""
    export_error: str = ""
    manage_error: str = ""
    warning: str = ""
    refresh_required: bool = False

    @classmethod
    def blocked(cls, reason: str) -> HistoryAccess:
        return cls(process_error=reason, export_error=reason, manage_error=reason)


class ProcessingService:
    def __init__(self, repository: Repository, active: Callable[[Path], bool] = lambda _path: False):
        self.repository = repository
        self.catalog = RecordingCatalog(repository)
        self.active = active
        self.lock = threading.RLock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="offline-processing")
        self.read_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="history-reader")
        self.jobs: dict[str, dict[str, Any]] = {}
        self.cancel_events: dict[str, threading.Event] = {}
        self.closed = False

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            return deepcopy(self.jobs)

    def _update(self, key: str, **values) -> None:
        with self.lock:
            self.jobs[key].update(values)

    def availability(self, entry: RecordingEntry) -> HistoryAccess:
        """Use the same admission decision for buttons, submission and worker execution."""
        if not entry.folder.is_dir() or linked(entry.folder):
            return HistoryAccess.blocked("采集目录已不存在或是目录链接，请刷新列表")
        if self.active(entry.folder):
            return HistoryAccess.blocked("此记录正在采集、收尾或转换，请等待完成")
        recovery = refresh = False
        damaged = ""
        for device in entry.devices:
            if conversion_cleanup_pending(device.folder):
                return HistoryAccess.blocked("CSV 转换进程仍在退出，暂时不能操作记录")
            if device.error:
                damaged = damaged or device.error
                continue
            raw = raw_folder(device.folder)
            try:
                state = read_json(raw / "summary.json", {})
                if not isinstance(state, dict):
                    raise ValueError("采集摘要不是有效对象")
            except (OSError, ValueError) as exc:
                damaged = damaged or f"无法读取采集摘要，{exc}"
                continue
            try:
                if check_recording_files(raw, state, device.metadata.get("kind", "")):
                    recovery = True
            except (OSError, ValueError) as exc:
                return HistoryAccess.blocked(str(exc))
            refresh |= state != device.summary
        warning = "可离线处理 · 原记录未正常收尾，允许核对和另存 CSV，原件仍受保护" if recovery else ""
        return HistoryAccess(
            process_error=damaged if entry.scope != "batch" else "",
            export_error=damaged,
            manage_error=damaged or warning,
            warning=warning,
            refresh_required=refresh,
        )

    def check_idle(self, entry: RecordingEntry, *, allow_corrupt=False, allow_recovery=False) -> None:
        access = self.availability(entry)
        error = access.manage_error
        if allow_corrupt:
            error = access.process_error
        elif allow_recovery:
            error = access.export_error
        if error:
            raise ValueError(error)

    def _submit(self, entry: RecordingEntry, action: str, operation) -> Future:
        with self.lock:
            if self.closed:
                raise RuntimeError("数据处理服务已关闭")
            if any(
                job["state"] in {"queued", "running"}
                and (
                    Path(key) == entry.folder
                    or Path(key) in entry.folder.parents
                    or entry.folder in Path(key).parents
                )
                for key, job in self.jobs.items()
            ):
                raise ValueError("此采集记录已有任务，请等待完成或取消处理")
            self.check_idle(
                entry,
                allow_corrupt=action == "process",
                allow_recovery=action in {"export_csv", "check_history"},
            )
            reservation = self.repository.record_access.acquire(entry.folder)
            cancel = threading.Event()
            self.cancel_events[entry.key] = cancel
            self.jobs[entry.key] = {
                "state": "queued",
                "action": action,
                "done": 0,
                "total": 0,
                "device": "",
                "results": [],
                "error": "",
            }

        def run():
            try:
                self.check_idle(
                    entry,
                    allow_corrupt=action == "process",
                    allow_recovery=action in {"export_csv", "check_history"},
                )
                self._update(entry.key, state="running")
                value = operation(cancel)
                failed = isinstance(value, list) and value and all(item.get("error") for item in value)
                self._update(
                    entry.key,
                    state="failed" if failed else "complete",
                    error="全部设备处理失败，查看设备详情" if failed else "",
                )
                self.repository.audit("history_" + action, source=entry.key, result=value)
                return value
            except ProcessingCancelled as exc:
                self._update(entry.key, state="cancelled", error=str(exc))
                raise
            except Exception as exc:
                self._update(entry.key, state="failed", error=str(exc))
                self.repository.audit("history_" + action + "_failed", source=entry.key, error=str(exc))
                raise
            finally:
                self.repository.record_access.release(reservation)

        try:
            return self.worker.submit(run)
        except Exception:
            self.repository.record_access.release(reservation)
            self._update(entry.key, state="failed", error="无法提交后台任务")
            raise

    def process(self, entry: RecordingEntry) -> Future:
        from lab_control.application.processing_figures import generate_pngs, publish_pngs
        from lab_control.rendering.publication_figure import prepare_publication_font

        # Resolve the installed font on the calling GUI thread before workers
        # paint offscreen QImages. The storage-only API remains Qt-independent.
        prepare_publication_font()

        def operation(cancel):
            results = []
            for original in entry.devices:
                device = original if original.error else read_device(original.folder)
                if cancel.is_set():
                    raise ProcessingCancelled("处理已取消，已完成设备的结果保留")
                self._update(
                    entry.key,
                    device=device.label,
                    stage="整理数据",
                    unit="帧",
                    done=0,
                    total=device.summary.get("committed", 0),
                )

                def figures(folder):
                    self._update(entry.key, stage="生成 PNG", done=0, total=0, unit="帧/组")
                    generate_pngs(
                        folder, cancel, lambda done, total: self._update(entry.key, done=done, total=total)
                    )

                try:
                    if device.error:
                        raise ValueError(device.error)
                    if entry.scope == "batch" and (
                        device.metadata.get("run_id") != original.metadata.get("run_id")
                        or device.metadata.get("batch_id") != original.metadata.get("batch_id")
                    ):
                        raise ValueError("批次成员标识已经变化，请刷新记录")
                    result = process_device(
                        device,
                        entry.folder,
                        cancel,
                        lambda done, total: self._update(entry.key, done=done, total=total),
                        finalize=figures,
                    )
                    saved = read_json(filesystem_path(result) / "result.json", {})
                    self._update(entry.key, stage="整理图片目录")
                    images = image_home(entry.folder, device)
                    publish_pngs(result, images, cancel)
                    results.append(
                        {
                            "device": device.label,
                            "source": str(device.folder),
                            "result": str(result),
                            "images": str(images),
                            "frames": saved["frames"],
                            "warning": saved.get("warning", ""),
                            "complete": saved.get("complete", False),
                            "error": "",
                        }
                    )
                except ProcessingCancelled:
                    raise
                except Exception as exc:
                    results.append(
                        {
                            "device": device.label,
                            "source": str(device.folder),
                            "result": "",
                            "missing": not device.folder.is_dir() or device.error.startswith("批次成员缺失"),
                            "error": str(exc),
                        }
                    )
                missing = sum(bool(item.get("missing")) for item in results)
                succeeded = sum(not item["error"] for item in results)
                self._update(
                    entry.key,
                    results=list(results),
                    expected=len(entry.devices),
                    succeeded=succeeded,
                    missing=missing,
                    failed=len(results) - succeeded - missing,
                )
            return results

        return self._submit(entry, "process", operation)

    def check_history(self, entry: RecordingEntry, index: int) -> Future:
        from lab_control.storage.history_check import check_recording

        def operation(cancel):
            return check_recording(entry.devices[index].folder, cancel)

        return self._submit(entry, "check_history", operation)

    def export_csv(self, entry: RecordingEntry, index: int, parent: Path) -> Future:
        """Standalone rebuild of one device. Never resume into the source or a prior export."""
        from lab_control.storage.analysis import export_analysis

        device = entry.devices[index]
        parent = parent.resolve(strict=True)
        if not parent.is_dir() or parent.is_relative_to(entry.folder.resolve()):
            raise ValueError("请在原始采集目录外选择另存位置")
        destination = parent / f"{device.folder.name}_CSV_{uuid4().hex[:8]}"

        def operation(_cancel):
            self._update(entry.key, stage="另存 CSV", device=device.label)
            export_analysis(device.folder, destination, cancel=_cancel)
            evidence = read_json(raw_folder(destination) / "source-integrity.json", {})
            return {"exported": str(destination), "warning": evidence.get("warning", "")}

        return self._submit(entry, "export_csv", operation)

    def cancel(self, entry: RecordingEntry) -> None:
        with self.lock:
            if event := self.cancel_events.get(entry.key):
                event.set()

    def move(self, entry: RecordingEntry, parent: Path) -> Future:
        return self._submit(entry, "move", lambda _cancel: self._move(entry, parent / entry.name))

    def rename(self, entry: RecordingEntry, name: str) -> Future:
        if (
            not name
            or name in {".", ".."}
            or name != name.strip(" .")
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name, re.I)
        ):
            raise ValueError("文件夹名称为空、含非法字符或为 Windows 保留名称")
        return self._submit(entry, "rename", lambda _cancel: self._move(entry, entry.folder.parent / name))

    def trash(self, entry: RecordingEntry) -> Future:
        def operation(_cancel):
            self.check_idle(entry)
            self._files(entry.folder)
            validate_operation_scope(entry)
            from PySide6.QtCore import QFile

            result = QFile.moveToTrash(str(entry.folder))
            # PySide bindings expose either bool or (bool, pathInTrash).
            success, location = result if isinstance(result, tuple) else (result, "")
            if not success:
                raise OSError("无法移入系统回收站，原目录保留；未执行永久删除")
            return {"trash": location}

        return self._submit(entry, "trash", operation)

    @staticmethod
    def _files(root: Path) -> tuple[Path, ...]:
        if linked(root):
            raise ValueError("不能操作符号链接或目录联接")
        result: list[Path] = []
        for directory, names, files in os.walk(root, followlinks=False):
            for name in [*names, *files]:
                path = Path(directory) / name
                if linked(path):
                    raise ValueError("采集目录包含链接，已停止文件操作")
            result.extend(Path(directory) / name for name in files)
        return tuple(result)

    @classmethod
    def _signature(cls, root: Path) -> dict[str, str]:
        result = {}
        for path in cls._files(root):
            with path.open("rb") as stream:
                result[str(path.relative_to(root))] = hashlib.file_digest(stream, "sha256").hexdigest()
        return result

    @staticmethod
    def _same_volume(source: Path, parent: Path) -> bool:
        return source.stat().st_dev == parent.stat().st_dev

    def _move(self, entry: RecordingEntry, destination: Path) -> dict:
        self.check_idle(entry)
        source = entry.folder.resolve(strict=True)
        if not entry.devices or any(not d.folder.is_relative_to(source) for d in entry.devices):
            raise ValueError("采集记录范围不一致，请刷新后重试")
        parent = destination.parent.resolve(strict=True)
        destination = parent / destination.name
        if destination.exists() or destination == source or source in destination.parents:
            raise ValueError("目标已存在或位于源目录内，未覆盖任何文件")
        self._files(source)
        validate_operation_scope(entry)
        operation = uuid4().hex
        journal = self.repository.root / "processing-operations" / f"{operation}.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        state = {"version": 1, "source": str(source), "destination": str(destination), "state": "starting"}
        atomic_json(journal, state)
        staging = parent / f".processing-move-{operation}"
        try:
            if self._same_volume(source, parent):
                if entry.scope == "batch" and destination.name != source.name:
                    preserve_batch_identity(
                        source,
                        entry.devices[0].metadata["batch_id"],
                        {d.folder.name: d.metadata.get("run_id", "") for d in entry.devices},
                    )
                    validate_operation_scope(entry)
                source.rename(destination)
            else:
                original = self._signature(source)
                shutil.copytree(source, staging)
                if self._signature(staging) != original or self._signature(source) != original:
                    raise OSError("复制校验失败或源文件发生变化，源目录保留")
                self.check_idle(entry)
                staging.rename(destination)
                state.update(state="copied_verified")
                atomic_json(journal, state)
                self.catalog.add_root(destination)
                # Remove only the verified original after publishing a complete destination.
                if source != entry.folder.resolve(strict=True) or source == source.parent:
                    raise ValueError("源目录边界发生变化")
                self._files(source)
                self.check_idle(entry)
                validate_operation_scope(entry)
                if self._signature(source) != original:
                    raise OSError("发布后源数据发生变化，请核对两个副本")
                if not destination.is_dir() or self._signature(destination) != original:
                    raise OSError("目标目录已不可用或校验失败，源数据保留")
                shutil.rmtree(source)
            self.catalog.add_root(destination)
            state.update(state="complete")
            atomic_json(journal, state)
            return {"destination": str(destination)}
        except Exception as exc:
            state.update(state="failed", error=str(exc), destination_exists=destination.exists())
            atomic_json(journal, state)
            raise OSError(f"文件操作未完整完成：{exc}；详情：{journal}") from exc
        finally:
            if staging.exists() and staging.resolve().parent == parent and not linked(staging):
                shutil.rmtree(staging)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            for event in self.cancel_events.values():
                event.set()
        self.worker.shutdown(wait=True, cancel_futures=False)
        self.read_worker.shutdown(wait=True, cancel_futures=True)
