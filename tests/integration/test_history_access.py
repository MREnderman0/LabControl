"""History admission uses current file ownership, including after a job was queued."""

import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
from PySide6.QtCore import QFile

from lab_control.application.processing import ProcessingService
from lab_control.domain.instruments import DeviceIdentity, Measurement, MeasurementBatch
from lab_control.storage.analysis import _export_lock
from lab_control.storage.layout import atomic_json
from lab_control.storage.paths import BatchSaveContext, SaveContext
from lab_control.storage.recording import Recording, SegmentWriter
from lab_control.storage.recording_catalog import scan_recordings
from lab_control.storage.repository import Repository

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and WAL ownership")


@pytest.fixture
def service(tmp_path, qapp, monkeypatch):
    # Even a regression in the admission check must never reach the system recycle bin.
    monkeypatch.setattr(QFile, "moveToTrash", lambda _: pytest.fail("unexpected trash operation"))
    with (
        closing(Repository(tmp_path / "runtime")) as repository,
        closing(ProcessingService(repository)) as app,
    ):
        yield app


def capture(root, *, batch=None, **summary):
    identity = DeviceIdentity("Joinwit", "JW8105", "TEST")
    context = SaveContext(
        root, "general", "continuous", identity=identity, adapter_id="joinwit.jw8105", batch=batch
    )
    context.prepare()
    with closing(SegmentWriter(context.raw_folder)) as writer:
        writer.append(1, MeasurementBatch(identity, (Measurement("power", "dBm", [-20.0]),), {}))
    atomic_json(
        context.raw_folder / "summary.json",
        {"binary_done": True, "analysis_state": "complete", "committed": 1, **summary},
    )
    return context


def assert_blocked(service, entry, target):
    state = service.availability(entry)
    assert state.manage_error and state.process_error and state.export_error
    for operation, args, reason in (
        (service.process, (), state.process_error),
        (service.check_history, (0,), state.export_error),
        (service.export_csv, (0, target), state.export_error),
        (service.move, (target,), state.manage_error),
        (service.rename, ("renamed",), state.manage_error),
        (service.trash, (), state.manage_error),
    ):
        with pytest.raises(ValueError) as exc:
            operation(entry, *args)
        assert str(exc.value) == reason
    assert entry.folder.is_dir() and not service.snapshot()


def test_finalized_summary_does_not_override_a_live_wal(service, tmp_path):
    context = capture(tmp_path / "data")
    (entry,) = scan_recordings((context.root,))
    segment = next(context.raw_folder.glob("*.sqlite3"))
    with closing(sqlite3.connect(segment)) as writer:
        writer.execute("PRAGMA user_version=2")
        assert Path(str(segment) + "-wal").stat().st_size > 0
        assert_blocked(service, entry, tmp_path)
    state = service.availability(entry)
    assert not (state.process_error or state.export_error or state.manage_error)
    assert service.check_history(entry, 0).result(10)["frames"] == 1


@pytest.mark.parametrize(
    "summary,converter",
    [({"binary_done": False}, False), ({"analysis_state": "generating"}, True)],
)
def test_abandoned_summary_allows_recovery_but_protects_original(service, tmp_path, summary, converter):
    context = capture(tmp_path / "data", **summary)
    (entry,) = scan_recordings((context.root,))
    raw = context.raw_folder
    segment = next(raw.glob("*.sqlite3"))
    assert not Path(str(segment) + "-wal").exists()
    with _export_lock(raw) if converter else segment.open("r+b"):
        assert_blocked(service, entry, tmp_path)

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in raw.iterdir() if p.is_file()}

    before = snapshot()
    state = service.availability(entry)
    assert not state.process_error and not state.export_error
    assert state.manage_error and state.warning
    with pytest.raises(ValueError):
        service.rename(entry, "blocked")
    checked = service.check_history(entry, 0).result(10)
    assert checked["frames"] == 1
    assert any("未正常收尾" in message for message in checked["warnings"])
    exported = service.export_csv(entry, 0, tmp_path).result(10)
    assert exported["warning"]
    csv = Path(exported["exported"]) / "数据_00001.csv"
    assert len(csv.read_text(encoding="utf-8-sig").splitlines()) == 2
    (result,) = service.process(entry).result(10)
    assert not result["error"] and result["frames"] == 1
    assert result["warning"] and not result["complete"]
    assert snapshot() == before


def test_recorder_between_segments_takes_precedence_over_incomplete_summary(service, tmp_path):
    context = capture(tmp_path / "data", binary_done=False)
    (entry,) = scan_recordings((context.root,))
    service.active = lambda folder: folder == entry.folder
    assert_blocked(service, entry, tmp_path)
    service.active = lambda _: False
    state = service.availability(entry)
    assert not state.process_error and not state.export_error and state.manage_error


def test_batch_checks_every_member_and_rereads_changed_summary(service, tmp_path):
    batch = BatchSaveContext(tmp_path / "data")
    capture(batch.root, batch=batch)
    capture(batch.root, batch=batch)
    (entry,) = scan_recordings((batch.root,))
    assert len(entry.devices) == 2
    other = entry.devices[1].folder / "_raw"
    atomic_json(other / "summary.json", {"binary_done": False, "committed": 1})
    with _export_lock(other):
        assert_blocked(service, entry, tmp_path)
    state = service.availability(entry)
    assert state.refresh_required and state.manage_error and not state.process_error
    (refreshed,) = scan_recordings((batch.root,))
    assert not service.availability(refreshed).refresh_required


def test_queued_recovery_rechecks_ownership_before_export(service, tmp_path):
    context = capture(tmp_path / "data", analysis_state="generating")
    (entry,) = scan_recordings((context.root,))
    release = threading.Event()
    service.worker.submit(release.wait, 10)
    try:
        future = service.export_csv(entry, 0, tmp_path)
        with _export_lock(context.raw_folder):
            release.set()
            with pytest.raises(ValueError):
                future.result(10)
    finally:
        release.set()
    assert not list(tmp_path.glob("*_CSV_*"))
    assert service.check_history(entry, 0).result(10)["frames"] == 1


def test_recording_guards_before_first_segment_without_runtime_callback(service, tmp_path):
    identity = DeviceIdentity("Joinwit", "JW8105", "TEST")
    ctx = SaveContext(
        tmp_path / "data", "general", "continuous", identity=identity, adapter_id="joinwit.jw8105"
    )
    writer = Recording(tmp_path, "general", context=ctx)
    try:
        (entry,) = scan_recordings((ctx.root,))
        assert not list(ctx.raw_folder.glob("*.sqlite3"))
        assert_blocked(service, entry, tmp_path)
    finally:
        writer.finish().result(10)
    assert not service.availability(entry).manage_error


@pytest.mark.parametrize("phase", ["no_array", "published", "conversion"])
def test_snapshot_writer_and_interrupted_recovery(service, tmp_path, phase, monkeypatch):
    from lab_control.storage import layout

    identity = DeviceIdentity("Joinwit", "JW8105", "TEST")
    ctx = SaveContext(
        tmp_path / "data", "general", "single_frame", identity=identity, adapter_id="joinwit.jw8105"
    )
    frame = MeasurementBatch(identity, (Measurement("power", "dBm", [-20.0]),), {})

    def fail_after_write(path, value):
        atomic_json(path, value)
        target = {"no_array": "summary.json", "published": "snapshot.json", "conversion": "summary.json"}[
            phase
        ]
        if path.name == target and (phase != "conversion" or value.get("binary_done")):
            (entry,) = scan_recordings((ctx.root,))
            assert_blocked(service, entry, tmp_path)
            raise OSError("interrupted fixture")

    with monkeypatch.context() as patch:
        patch.setattr(layout, "atomic_json", fail_after_write)
        with pytest.raises(OSError, match="interrupted fixture"):
            service.repository.export(frame, context=ctx)
    (entry,) = scan_recordings((ctx.root,))
    if phase == "no_array":
        assert_blocked(service, entry, tmp_path)
        return
    original = {p.name: p.read_bytes() for p in ctx.raw_folder.iterdir()}
    state = service.availability(entry)
    assert state.manage_error and not state.process_error and not state.export_error
    result = service.export_csv(entry, 0, tmp_path).result(10)
    assert result["warning"] and (Path(result["exported"]) / "数据_00001.csv").is_file()
    (saved,) = service.process(entry).result(10)
    assert not saved["error"] and saved["frames"] == 1 and not saved["complete"]
    assert original == {p.name: p.read_bytes() for p in ctx.raw_folder.iterdir()}


def test_unfinished_summary_does_not_waive_count_validation(service, tmp_path):
    context = capture(tmp_path / "data", binary_done=False, committed=17)
    (entry,) = scan_recordings((context.root,))
    with pytest.raises(ValueError, match="原始帧数与记录摘要不一致"):
        service.export_csv(entry, 0, tmp_path).result(10)
    (result,) = service.process(entry).result(10)
    assert "原始帧数与记录摘要不一致" in result["error"]
