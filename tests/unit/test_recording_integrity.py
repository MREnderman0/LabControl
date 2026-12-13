"""Offline regression coverage for corruption and history operation boundaries."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from lab_control.application.processing import ProcessingService
from lab_control.domain.instruments import DeviceIdentity, Measurement, MeasurementBatch
from lab_control.storage.analysis import export_analysis
from lab_control.storage.layout import atomic_json
from lab_control.storage.paths import BatchSaveContext, SaveContext
from lab_control.storage.recording import SegmentWriter
from lab_control.storage.recording_catalog import scan_recordings, validate_operation_scope
from lab_control.storage.repository import Repository


def create(root: Path, batch=None, channels=1):
    identity = DeviceIdentity("Joinwit", "JW8105", "OFFLINE-FIXTURE")
    context = SaveContext(
        root, "general", "continuous", identity=identity, adapter_id="joinwit.jw8105", batch=batch
    )
    context.prepare()
    writer = SegmentWriter(context.raw_folder, size=1)
    for seq in range(1, 4):
        writer.append(seq, MeasurementBatch(identity, (Measurement("power", "dBm", [seq]),) * channels, {}))
    writer.close()
    atomic_json(context.raw_folder / "summary.json", {"committed": 3, "binary_done": True})
    return context


@pytest.mark.parametrize("damage", ["middle", "tail", "seq", "config", "samples", "negative_count"])
def test_offline_export_rejects_incomplete_recording(tmp_path, damage):
    c = create(tmp_path)
    segments = sorted(c.raw_folder.glob("*.sqlite3"))
    if damage == "middle":
        segments[1].unlink()
    elif damage == "tail":
        segments[2].unlink()
    elif damage == "negative_count":
        atomic_json(c.raw_folder / "summary.json", {"committed": -1})
    else:
        db = sqlite3.connect(segments[1])
        try:
            with db:
                db.execute(
                    {
                        "seq": "UPDATE frames SET seq=6",
                        "config": "DELETE FROM configs",
                        "samples": "DELETE FROM samples",
                    }[damage]
                )
        finally:
            db.close()
    destination = tmp_path / "output"
    with pytest.raises(ValueError):
        export_analysis(c.folder, destination)
    note = destination / "记录说明.txt"
    if note.exists():
        assert "生成失败" in note.read_text(encoding="utf-8-sig")


def test_export_is_not_a_second_recording_and_names_acquisition_build(tmp_path):
    c = create(tmp_path)
    build = json.loads((c.raw_folder / "recording.json").read_text(encoding="utf-8"))["acquisition_build"]
    assert build["software_version"] and len(build["source_sha256"]) == 64
    export_analysis(c.folder, tmp_path / "offline")
    (entry,) = scan_recordings((tmp_path,))
    assert entry.folder == c.folder


def test_copied_child_cannot_claim_its_new_parent(tmp_path):
    c = create(tmp_path, BatchSaveContext(tmp_path))
    foreign = tmp_path / "unrelated"
    child = foreign / "copy"
    shutil.copytree(c.folder, child)
    (foreign / "notes.txt").write_text("keep")
    (entry,) = scan_recordings((child,))
    assert entry.folder == child and entry.scope == "single_device"
    assert (foreign / "notes.txt").is_file()


@pytest.mark.parametrize("action", ["move", "rename", "trash"])
def test_mixed_batch_never_moves_or_trashes_foreign_files(tmp_path, monkeypatch, action):
    from PySide6.QtCore import QFile

    batch = BatchSaveContext(tmp_path)
    a = create(tmp_path, batch)
    b = create(tmp_path, batch)
    (entry,) = scan_recordings((a.folder,))
    assert entry.folder == batch.folder and len(entry.devices) == 2
    validate_operation_scope(entry)
    note = batch.folder / "unrelated.txt"
    note.write_text("keep")
    monkeypatch.setattr(QFile, "moveToTrash", lambda _: pytest.fail("must reject before trash"))
    repo = Repository(tmp_path / "runtime")
    svc = ProcessingService(repo)
    try:
        with pytest.raises(ValueError, match="其他文件"):
            {
                "trash": lambda: svc.trash(entry),
                "rename": lambda: svc.rename(entry, "renamed"),
                "move": lambda: svc.move(entry, tmp_path),
            }[action]().result(5)
        assert note.read_text() == "keep" and b.folder.exists()
    finally:
        svc.close()
        repo.close()


def test_legacy_batch_with_original_name_and_no_manifest_remains_usable(tmp_path):
    batch = BatchSaveContext(tmp_path)
    child = create(tmp_path, batch)
    (batch.folder / "batch.json").unlink()
    (entry,) = scan_recordings((child.folder,))
    assert entry.folder == batch.folder
    validate_operation_scope(entry)


def test_damaged_batch_cannot_silently_be_split(tmp_path):
    batch = BatchSaveContext(tmp_path)
    child = create(tmp_path, batch)
    (batch.folder / "batch.json").write_text("{", encoding="utf-8")
    (entry,) = scan_recordings((child.folder,))
    with pytest.raises(ValueError, match="批次"):
        validate_operation_scope(entry)


@pytest.mark.parametrize("count", [1, 2])
def test_renamed_legacy_batch_retains_ownership(tmp_path, count):
    batch = BatchSaveContext(tmp_path)
    for _ in range(count):
        create(tmp_path, batch)
    (batch.folder / "batch.json").unlink()
    repo = Repository(tmp_path / "runtime")
    service = ProcessingService(repo)
    try:
        for name in ("first", "second"):
            (entry,) = scan_recordings((tmp_path,))
            assert entry.scope == "batch" and len(entry.devices) == count
            service.rename(entry, name).result(5)
        (entry,) = scan_recordings((tmp_path,))
        assert entry.folder.name == "second" and entry.scope == "batch"
        validate_operation_scope(entry)
    finally:
        service.close()
        repo.close()


@pytest.mark.parametrize("damage", ["first", "last", "wrong_device"])
def test_frames_keep_channel_count_and_identity(tmp_path, damage):
    c = create(tmp_path, channels=2)
    db = sqlite3.connect(c.raw_folder / "segment-00002.sqlite3")
    try:
        with db:
            if damage == "wrong_device":
                db.execute("UPDATE frames SET document=json_set(document, '$.identity.serial', 'another')")
            else:
                db.execute("DELETE FROM samples WHERE idx=?", (int(damage == "last"),))
    finally:
        db.close()
    with pytest.raises(ValueError, match="测量项|设备身份"):
        export_analysis(c.folder, tmp_path / "output")


def test_disappearing_published_copy_never_costs_source(tmp_path, monkeypatch):
    c = create(tmp_path)
    (entry,) = scan_recordings((c.folder,))
    repo = Repository(tmp_path / "runtime")
    service = ProcessingService(repo)
    parent = tmp_path / "target"
    parent.mkdir()
    monkeypatch.setattr(service, "_same_volume", lambda *_: False)
    monkeypatch.setattr(
        service.catalog, "add_root", lambda destination: (destination / "_raw" / "summary.json").unlink()
    )
    try:
        original = service._signature(entry.folder)
        with pytest.raises(OSError, match="目标目录"):
            service.move(entry, parent).result(8)
        assert service._signature(entry.folder) == original
    finally:
        service.close()
        repo.close()


def test_unconfirmed_converter_exit_blocks_file_operations_until_reaped(tmp_path, monkeypatch):
    import threading

    from lab_control.storage import recording as module
    from lab_control.storage import recording_workers as workers

    c = create(tmp_path)
    (entry,) = scan_recordings((c.folder,))
    release = threading.Event()
    slots = threading.BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    monkeypatch.setattr(module, "_CSV_SLOTS", slots)

    class Child:
        def wait(self):
            release.wait(10)

    workers._reap_later(Child(), c.folder)
    repo = Repository(tmp_path / "runtime")
    service = ProcessingService(repo)
    try:
        with pytest.raises(ValueError, match="进程"):
            service.check_idle(entry)
        assert not slots.acquire(blocking=False)
        release.set()
        assert slots.acquire(timeout=5)
        service.check_idle(entry)
    finally:
        release.set()
        service.close()
        repo.close()


def test_missing_summary_warns_in_processing_and_export(tmp_path):
    import threading

    from lab_control.storage.processing import process_device

    c = create(tmp_path)
    (c.raw_folder / "summary.json").unlink()
    (entry,) = scan_recordings((c.folder,))
    result = process_device(entry.devices[0], c.folder, threading.Event())
    saved = json.loads((result / "result.json").read_text(encoding="utf-8"))
    assert "缺少采集摘要" in saved["warning"]
    destination = export_analysis(c.folder, tmp_path / "export")
    assert saved["warning"] in (destination / "记录说明.txt").read_text(encoding="utf-8-sig")
