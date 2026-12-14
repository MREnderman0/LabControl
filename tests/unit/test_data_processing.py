"""Offline processing tests never instantiate instrument transports."""

import csv
import json
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from lab_control.application.processing import ProcessingService
from lab_control.domain.instruments import DeviceIdentity, Measurement, MeasurementBatch, Quality
from lab_control.instruments.registry import DEVICE_DEFINITIONS
from lab_control.storage import processing
from lab_control.storage.analysis import export_analysis
from lab_control.storage.layout import atomic_json
from lab_control.storage.paths import BatchSaveContext, SaveContext
from lab_control.storage.processing import ProcessingCancelled, current_result, process_device, result_home
from lab_control.storage.processing_results import ResultReader
from lab_control.storage.recording import SegmentWriter, convert_csv, read_frames
from lab_control.storage.recording_catalog import read_device, scan_recordings
from lab_control.storage.repository import Repository

START = datetime.fromisoformat("2026-10-31T10:00:00+08:00")
IDENTITY = DeviceIdentity("Joinwit", "JW8105", "OFFLINE-FIXTURE")


def frame(number=0, *, measurements=None, configuration=None):
    return MeasurementBatch(
        IDENTITY,
        tuple(measurements or [Measurement("power", "dBm", [-20.123456789012345 + number])]),
        configuration or {"range": 1},
        timestamp=f"2026-10-31T02:00:{number % 60:02d}+00:00",
        timing={"recording_elapsed_seconds": number * 0.125},
        settings_timestamps={"read": str(number)},
    )


def capture(
    root, batches=None, *, adapter="joinwit.jw8105", identity=IDENTITY, batch=None, layout_version=2, size=1
):
    context = SaveContext(
        root,
        "general",
        "continuous",
        identity=identity,
        adapter_id=adapter,
        started_at=START,
        batch=batch,
        layout_version=layout_version,
    )
    context.prepare()
    writer = SegmentWriter(context.raw_folder, size=size)
    frames = [frame(0), frame(1), frame(2)] if batches is None else batches
    for index, item in enumerate(frames, 1):
        writer.append(index, item)
    writer.close()
    atomic_json(
        context.raw_folder / "summary.json",
        {"committed": len(frames), "binary_done": True, "analysis_state": "complete"},
    )
    return context


def processed(context):
    device = read_device(context.folder)
    folder = context.batch.folder if context.batch else context.folder
    return process_device(device, folder, threading.Event())


@pytest.mark.parametrize("damage", ["nan", "finite", "axis", "identity", "archive"])
def test_processing_and_offline_export_share_raw_payload_validation(tmp_path, damage):
    if damage in {"identity", "archive"}:
        c = SaveContext(
            tmp_path / "source", "general", "single_frame", identity=IDENTITY, adapter_id="joinwit.jw8105"
        )
        with closing(Repository(tmp_path / "repo")) as repo:
            repo.export(frame(), context=c)
        if damage == "identity":
            path = c.raw_folder / "recording.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["identity"]["serial"] = "DIFFERENT"
            atomic_json(path, data)
        else:
            path = c.raw_folder / "samples.npz"
            with np.load(path, allow_pickle=False) as arrays:
                payload = dict(arrays)
            np.savez_compressed(path, **{**payload, "values_0": np.array([999.99])})
    else:
        sample = Measurement("waveform", "V", [1.0, 2.0], axis=[0.0, 0.1], axis_unit="s")
        c = capture(tmp_path / "source", [frame(measurements=[sample])], adapter="rs.rtm3004")
        with closing(sqlite3.connect(c.raw_folder / "segment-00001.sqlite3")) as db, db:
            if damage == "axis":
                db.execute("UPDATE samples SET axis=NULL")
            else:
                data = np.array([np.nan if damage == "nan" else 999.99, 2.0])
                db.execute("UPDATE samples SET data=?", (data.tobytes(),))
    for operation in (lambda: processed(c), lambda: export_analysis(c.folder, tmp_path / "rebuilt")):
        with pytest.raises(ValueError, match="设备身份|载荷|无效测量值"):
            operation()


@pytest.mark.parametrize("mismatch", [False, True])
def test_batch_member_loss_is_visible_in_catalog_and_job(tmp_path, mismatch, qapp):
    batch = BatchSaveContext(tmp_path / "source")
    capture(batch.root, batch=batch)
    second = capture(batch.root, batch=batch)
    if mismatch:
        path = second.raw_folder / "recording.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        atomic_json(path, {**data, "run_id": "incorrect"})
    else:
        second.folder.rename(tmp_path / "isolated")
    (entry,) = scan_recordings((batch.root,))
    assert len(entry.devices) == 2 and sum(bool(device.error) for device in entry.devices) == 1
    with closing(Repository(tmp_path / "repo")) as repo, closing(ProcessingService(repo)) as service:
        results = service.process(entry).result(20)
        assert len(results) == 2 and sum(bool(r["error"]) for r in results) == 1
        job = service.snapshot()[entry.key]
        assert job["expected"] == 2 and job["succeeded"] == 1
        assert job["failed"] == int(mismatch) and job["missing"] == int(not mismatch)


@pytest.mark.parametrize("damage", ["lost_channel", "short_csv", "same_size_csv"])
def test_damaged_outputs_are_rebuilt_without_overwriting_old_results(tmp_path, damage):
    both = [Measurement("power", "dBm", [-2], 1), Measurement("power", "dBm", [-3], 2)]
    source = capture(tmp_path, [frame(i, measurements=both) for i in range(3)])
    old = processed(source)
    csv_path = old / "数据_00001.csv"
    original = csv_path.read_bytes()
    if damage == "lost_channel":
        with closing(sqlite3.connect(old / "data.sqlite3")) as db:
            db.execute("DELETE FROM samples WHERE seq=1 AND idx=1")
            db.commit()
    else:
        csv_path.write_bytes(original[:8] if damage == "short_csv" else original.replace(b"-2", b"-9", 1))
        assert csv_path.read_bytes() != original
    rebuilt = processed(source)
    assert rebuilt != old and old.is_dir()
    assert len(ResultReader(rebuilt).frame(1)["measurements"]) == 2
    assert (rebuilt / csv_path.name).read_bytes() == original
    assert processed(source) == rebuilt


def test_raw_config_checksum_rejected_on_read_export_and_processing(tmp_path):
    context = capture(tmp_path)
    path = sorted(context.raw_folder.glob("segment-*.sqlite3"))[1]
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE configs SET document=replace(document, ?, ?)", ('"range":1', '"range":9'))
        db.commit()
    with pytest.raises(ValueError, match="配置校验"):
        list(read_frames(path))
    with pytest.raises(ValueError, match="配置校验"):
        processed(context)
    with pytest.raises(ValueError, match="配置校验"):
        export_analysis(context.folder, tmp_path / "offline")


def test_history_and_export_share_gap_and_overload_evidence(tmp_path):
    gap = {"id": "gap-1", "started_at": frame(1).timestamp, "resumed_at": frame(2).timestamp}
    overloaded = Measurement(
        "power", "dBm", [], 2, quality=Quality.OVERLOAD, metadata={"display_value": "OVER"}
    )
    source = capture(
        tmp_path,
        [
            frame(),
            frame(
                2, measurements=[*frame().measurements, overloaded], configuration={"_acquisition_gap": gap}
            ),
        ],
    )
    (source.raw_folder / "acquisition-events.jsonl").write_text(
        "".join(
            json.dumps({"event": event, **gap}) + "\n"
            for event in ("acquisition_interrupted", "acquisition_resumed")
        ),
        encoding="utf-8",
    )
    (entry,) = scan_recordings((source.root,))
    assert "1 次采集缺口" in entry.devices[0].warning
    saved = processing.read_json(processed(source) / "result.json")
    assert saved["state"] == "complete" and not saved["complete"]
    assert saved["capture_integrity"]["gap_count"] == 1
    assert saved["capture_integrity"]["overload_counts"] == {"2": 1}
    assert "1 次采集缺口" in saved["warning"] and "过载" in saved["warning"]
    target = export_analysis(source.folder, tmp_path / "offline")
    assert saved["warning"] in (target / "记录说明.txt").read_text(encoding="utf-8-sig")


def test_unfinished_csv_tail_is_reported_and_reexported_into_new_folder(service, tmp_path):
    source = capture(tmp_path / "raw")
    (source.raw_folder / "summary.json").unlink()
    assert convert_csv(source.folder)["converted"] == 3
    csv_path = source.folder / "数据_00001.csv"
    original = b"".join(csv_path.read_bytes().splitlines(keepends=True)[:-1])
    csv_path.write_bytes(original)
    (entry,) = scan_recordings((source.root,))
    assert "缺少采集摘要" in entry.devices[0].warning
    saved = processing.read_json(processed(source) / "result.json")
    assert "原 CSV 有 2 行" in saved["warning"] and not saved["complete"]
    with pytest.raises(ValueError, match="目录外"):
        service.export_csv(entry, 0, source.folder)
    result = service.export_csv(entry, 0, tmp_path).result(10)
    target = Path(result["exported"])
    assert saved["warning"] == result["warning"]
    assert len((target / csv_path.name).read_bytes().splitlines()) == 4
    assert csv_path.read_bytes() == original and not (source.raw_folder / "summary.json").exists()


def test_empty_processing_succeeds_but_capture_is_incomplete(tmp_path):
    source = capture(tmp_path, [])
    saved = processing.read_json(processed(source) / "result.json")
    assert saved["state"] == "complete" and not saved["complete"]
    assert "无有效帧" in saved["warning"]
    target = export_analysis(source.folder, tmp_path / "offline")
    assert "无有效帧" in (target / "记录说明.txt").read_text(encoding="utf-8-sig")


@pytest.fixture
def service(tmp_path, qapp):
    repo = Repository(tmp_path / "runtime")
    value = ProcessingService(repo)
    yield value
    value.close()
    repo.close()


def test_qualified_model_processing_profiles_are_registered():
    profiles = {
        key: definition.offline_processing.kind
        for key, definition in DEVICE_DEFINITIONS.items()
        if definition.offline_processing
    }
    assert profiles == {
        "ni.9230": "scalar",
        "duoheyi.dh8318": "scalar",
        "joinwit.jw8105": "scalar",
        "rigol.m300": "scalar",
        "pangu.kt616r": "scalar",
        "kplusk.fxe": "scalar",
        "ceyear.6362d": "frames",
        "ceyear.4959e": "frames",
        "rs.fspn26": "frames",
        "keysight.n9030a": "frames",
        "rs.fph": "frames",
        "rigol.dho924": "frames",
        "rs.rtm3004": "frames",
        "liquid.moku_pro": "frames",
        "pico.6404e": "frames",
        "rs.rto64": "frames",
        "rigol.dsa815": "frames",
        "keysight.e36313a": "scalar",
        "custom.optical_comb_pump": "scalar",
        "gwinstek.gpd4303s": "scalar",
        "itech.it6322": "scalar",
        "keithley.2231a": "scalar",
        "keithley.2701": "scalar",
        "keysight.3458a": "scalar",
        "keysight.53220a": "scalar",
        "lecroy.9254": "frames",
        "lecroy.8254m": "frames",
        "lecroy.9404m": "frames",
        "microchip.53100a": "frames",
        "rigol.dg5504pro": "scalar",
        "rigol.ds1202ze": "frames",
        "rs.sma100b": "scalar",
        "rs.znb3004": "frames",
        "siglent.sdg2082x": "scalar",
        "siglent.sdg6032x": "scalar",
        "siglent.sdg6032xe": "scalar",
        "siglent.spd4306x": "scalar",
        "siglent.sps5000x": "scalar",
        "tek.afg31252": "scalar",
        "thorlabs.pm100d": "scalar",
        "thorlabs.pm100d2": "scalar",
    }


def test_catalog_batch_overlap_order_and_renamed_directory(tmp_path):
    single = capture(tmp_path)
    batch = BatchSaveContext(tmp_path, started_at=START)
    capture(tmp_path, batch=batch)
    capture(tmp_path, batch=batch, adapter="rigol.m300")
    renamed = single.folder.with_name("renamed")
    single.folder.rename(renamed)
    entries = scan_recordings((tmp_path, batch.folder, renamed))
    assert sorted((e.scope, len(e.devices)) for e in entries) == [("batch", 2), ("single_device", 1)]
    assert all(e.started == START.isoformat() for e in entries)
    assert {e.folder for e in entries} == {renamed, batch.folder}


@pytest.mark.parametrize("layout", [1, 2])
def test_exact_scalar_precision_units_timing_and_reuse(tmp_path, layout):
    context = capture(tmp_path, layout_version=layout)
    original = processing.fingerprints(read_device(context.folder), threading.Event())
    output = processed(context)
    reader = ResultReader(output)
    info = reader.info()
    assert (info["kind"], info["frames"], info["points"], info["range"]) == ("scalar", 3, 3, (0, 0.25))
    assert info["series"][0]["unit"] == "dBm"
    for i in range(1, 4):
        actual = reader.frame(i)
        np.testing.assert_array_equal(
            actual["measurements"][0]["values"], frame(i - 1).measurements[0].values
        )
        assert actual["settings_timestamps"] == {"read": str(i - 1)}
        assert actual["elapsed"] == (i - 1) * 0.125
    x, y = reader.scalar((info["series"][0]["id"],))[info["series"][0]["id"]]
    np.testing.assert_array_equal(x, [0, 0.125, 0.25])  # Readback timestamps do not create gaps.
    assert y[0] == frame().measurements[0].values[0]
    with (output / "数据_00001.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert float(rows[1][2]) == y[0] and len(rows) == 4
    assert processed(context) == output
    assert processing.fingerprints(read_device(context.folder), threading.Event()) == original
    assert not Path(info["source"]).is_absolute()


def test_legacy_scalar_index_is_readable_but_rebuilt_for_new_continuity_rules(tmp_path):
    context = capture(tmp_path)
    old = processed(context)
    metadata = processing.read_json(old / "result.json")
    atomic_json(old / "result.json", {**metadata, "version": 1})
    assert ResultReader(old).info()["frames"] == 3
    rebuilt = processed(context)
    assert rebuilt != old and old.exists()
    assert ResultReader(rebuilt).info()["version"] == processing.PROCESSING_VERSION


@pytest.mark.parametrize(
    "adapter,quantity,unit,axis_unit",
    [
        ("ceyear.6362d", "spectrum", "dBm", "nm"),
        ("rigol.dho924", "waveform", "V", "s"),
        ("rs.rtm3004", "voltage", "V", "s"),
        ("pico.6404e", "waveform", "V", "s"),
        ("rs.rto64", "waveform", "V", "s"),
        ("rigol.ds1202ze", "waveform", "V", "s"),
        ("lecroy.9254", "waveform", "V", "s"),
        ("lecroy.9404m", "waveform", "V", "s"),
    ],
)
def test_random_frames_across_segments_and_channels(tmp_path, adapter, quantity, unit, axis_unit):
    samples = [
        Measurement(quantity, unit, np.arange(37, dtype=np.float32), 1, np.linspace(1, 2, 37), axis_unit),
        Measurement(quantity, unit, np.arange(19, dtype=np.float64), 2, np.linspace(1, 2, 19), axis_unit),
    ]
    context = capture(tmp_path, [frame(i, measurements=samples) for i in range(5)], adapter=adapter)
    reader = ResultReader(processed(context))
    assert reader.info()["kind"] == "frames"
    for i in (5, 1, 3):
        for expected, actual in zip(samples, reader.frame(i)["measurements"], strict=True):
            assert actual["values"].dtype == expected.values.dtype
            np.testing.assert_array_equal(actual["values"], expected.values)
            np.testing.assert_array_equal(actual["axis"], expected.axis)
    assert reader.info()["points"] == 5 * 56


@pytest.mark.parametrize(
    "adapter,maker,model,quantity,unit,axis_unit,axis,levels",
    [
        (
            "rs.fspn26",
            "Rohde&Schwarz",
            "FSPN-26",
            "phase_noise",
            "dBc/Hz",
            "Hz",
            [10.0, 42.0, 1000.0],
            [-103.1, -115.3, -128.5],
        ),
        (
            "ceyear.4959e",
            "Ceyear Technologies",
            "4959E",
            "spectrum",
            "dBm",
            "Hz",
            [1.0e8, 1.001e8, 1.002e8],
            [-80.25, -17.125, -79.75],
        ),
        (
            "ceyear.4959e",
            "Ceyear Technologies",
            "4959E",
            "spectrum",
            "dBm",
            "s",
            [0.0, 0.05, 0.1],
            [-42.5, -23.75, -41.75],
        ),
    ],
)
def test_analyzer_trace_replays_original_single_channel_frame(
    tmp_path, adapter, maker, model, quantity, unit, axis_unit, axis, levels
):
    identity = DeviceIdentity(maker, model, "OFFLINE-FIXTURE")
    measurement = Measurement(quantity, unit, np.array(levels), 1, np.array(axis), axis_unit)
    batch = MeasurementBatch(identity, (measurement,), {})
    context = capture(tmp_path, [batch], adapter=adapter, identity=identity)
    reader = ResultReader(processed(context))
    info = reader.info()
    assert (info["kind"], info["frames"], info["points"]) == ("frames", 1, len(levels))
    (actual,) = reader.frame(1)["measurements"]
    assert (actual["channel"], actual["quantity"], actual["unit"], actual["axis_unit"]) == (
        1,
        quantity,
        unit,
        axis_unit,
    )
    np.testing.assert_array_equal(actual["values"], levels)
    np.testing.assert_array_equal(actual["axis"], axis)


@pytest.mark.parametrize("layout,npz_only", [(1, False), (2, False), (1, True)])
def test_single_snapshot_actual_shape_and_legacy_npz(tmp_path, layout, npz_only):
    repo = Repository(tmp_path / "repo")
    context = SaveContext(
        tmp_path / "captures",
        "general",
        "single_frame",
        identity=IDENTITY,
        adapter_id="joinwit.jw8105",
        layout_version=layout,
    )
    try:
        repo.export(frame(), context=context)
        if npz_only:
            (context.raw_folder / "recording.json").unlink()
            (context.raw_folder / "snapshot.json").unlink()
        entries = scan_recordings((context.root,))
        assert len(entries) == 1
        reader = ResultReader(processed(context))
        assert reader.info()["kind"] == "scalar" and reader.info()["frames"] == 1
    finally:
        repo.close()


def test_missing_channel_and_configuration_changes_are_gaps(tmp_path):
    both = [Measurement("power", "dBm", [-2], 1), Measurement("power", "dBm", [-3], 2)]
    context = capture(
        tmp_path,
        [
            frame(0, measurements=both),
            frame(1),
            frame(2, measurements=both),
            frame(3, measurements=both, configuration={"range": 2}),
        ],
    )
    reader = ResultReader(processed(context))
    series = {s["channel"]: s["id"] for s in reader.info()["series"]}
    data = reader.scalar(tuple(series.values()))
    assert np.isnan(data[series[1]][0]).sum() == 1
    assert np.isnan(data[series[2]][0]).sum() == 2


def test_envelope_stays_bounded_with_frequent_configuration_changes(tmp_path):
    context = capture(tmp_path, [frame(i, configuration={"range": i}) for i in range(500)], size=10**9)
    reader = ResultReader(processed(context))
    key = reader.info()["series"][0]["id"]
    x, y = reader.scalar((key,), points=80)[key]
    assert len(x) <= 88 and np.isfinite(y).sum() > 1
    assert x[0] == 0 and x[-1] == 499 * 0.125
    assert np.isnan(x).any()


@pytest.mark.parametrize(
    "damage", ["missing_segment", "bad_sqlite", "missing_config", "wrong_count", "missing_snapshot"]
)
def test_corruption_keeps_prior_complete_result(tmp_path, damage):
    context = capture(tmp_path)
    previous = processed(context)
    device = read_device(context.folder)
    segments = sorted(context.raw_folder.glob("segment-*.sqlite3"))
    if damage == "missing_segment":
        segments[1].unlink()
    elif damage == "bad_sqlite":
        segments[1].write_text("broken")
    elif damage == "missing_config":
        import sqlite3

        with sqlite3.connect(segments[1]) as db:
            db.execute("DELETE FROM configs")
        db.close()
    elif damage == "wrong_count":
        atomic_json(context.raw_folder / "summary.json", {"committed": 9})
    else:
        for segment in segments:
            segment.unlink()
    with pytest.raises(Exception):
        processed(context)
    assert current_result(result_home(context.folder, device)) == previous
    assert not list(previous.parent.glob(".processing-*"))


def test_empty_unknown_bad_manifest_and_cancelled_rebuild(tmp_path, monkeypatch):
    empty = capture(tmp_path, [])
    assert ResultReader(processed(empty)).info()["frames"] == 0
    unknown = capture(tmp_path, adapter="unknown")
    with pytest.raises(ValueError, match="不支持"):
        processed(unknown)
    context = capture(tmp_path)
    old = processed(context)
    cancel = threading.Event()
    monkeypatch.setattr(processing, "PROCESSING_VERSION", processing.PROCESSING_VERSION + 1)
    original = processing.ProcessedWriter.append

    def interrupted(self, frame):
        original(self, frame)
        cancel.set()

    monkeypatch.setattr(processing.ProcessedWriter, "append", interrupted)
    with pytest.raises(ProcessingCancelled):
        process_device(read_device(context.folder), context.folder, cancel)
    assert current_result(old.parent) == old
    (context.raw_folder / "recording.json").write_text("not json")
    entries = scan_recordings((context.root,))
    assert any(d.error for e in entries for d in e.devices)


def test_batch_failure_does_not_stop_next_device(service, tmp_path):
    batch = BatchSaveContext(tmp_path / "data", started_at=START)
    capture(batch.root, batch=batch, adapter="unknown")
    capture(batch.root, batch=batch)
    entry = scan_recordings((batch.root,))[0]
    outcomes = service.process(entry).result(10)
    assert len(outcomes) == 2 and sum(bool(result["result"]) for result in outcomes) == 1


def test_corrupt_summary_fails_only_its_device_in_batch(service, tmp_path):
    batch = BatchSaveContext(tmp_path / "data", started_at=START)
    broken = capture(batch.root, batch=batch)
    capture(batch.root, batch=batch)
    (broken.raw_folder / "summary.json").write_text("broken")
    (entry,) = scan_recordings((batch.root,))
    outcomes = service.process(entry).result(10)
    assert sum(bool(result["error"]) for result in outcomes) == 1
    assert sum(bool(result["result"]) for result in outcomes) == 1


def test_move_rename_restart_and_result_relative_paths(service, tmp_path):
    context = capture(tmp_path / "source")
    old_result = processed(context)
    service.catalog.add_root(context.root)
    entry = service.catalog.scan()[0]
    moved = service.rename(entry, "new name").result(10)
    assert not entry.folder.exists()
    entry = service.catalog.scan()[0]
    assert entry.folder == Path(moved["destination"]) and entry.started == START.isoformat()
    parent = tmp_path / "destination"
    parent.mkdir()
    service.move(entry, parent).result(10)
    service.close()
    restarted = ProcessingService(service.repository)
    try:
        entry = restarted.catalog.scan()[0]
        assert entry.folder == parent / "new name"
        result = current_result(result_home(entry.folder, entry.devices[0]))
        assert result.name == old_result.name
        assert ResultReader(result).info()["frames"] == 3
        source = (result.parent / ResultReader(result).metadata["source"]).resolve()
        assert source == entry.folder
    finally:
        restarted.close()


@pytest.mark.parametrize("state", [{"binary_done": False}, {"analysis_state": "generating"}])
def test_active_record_guards(service, tmp_path, state):
    context = capture(tmp_path)
    entry = scan_recordings((context.root,))[0]
    atomic_json(context.raw_folder / "summary.json", state)
    with pytest.raises(ValueError, match="收尾"):
        service.rename(entry, "no")


def test_recheck_active_before_execution_collision_and_trash_failure(service, tmp_path, monkeypatch):
    from PySide6.QtCore import QFile

    context = capture(tmp_path)
    entry = scan_recordings((context.root,))[0]
    (entry.folder.parent / "taken").mkdir()
    with pytest.raises(ValueError, match="目标已存在"):
        service.rename(entry, "taken").result(10)
    monkeypatch.setattr(QFile, "moveToTrash", lambda _path: (False, ""))
    with pytest.raises(OSError, match="回收站"):
        service.trash(entry).result(10)
    assert entry.folder.exists()
    release = threading.Event()
    service.worker.submit(lambda: release.wait(5))
    future = service.rename(entry, "queued")
    service.active = lambda _path: True
    release.set()
    with pytest.raises(ValueError, match="采集"):
        future.result(10)
    assert entry.folder.exists()


@pytest.mark.parametrize("failure", ["none", "copy", "verify", "remove"])
def test_cross_volume_move_checks_copy_and_recovers_failures(service, tmp_path, monkeypatch, failure):
    import shutil

    context = capture(tmp_path / "source")
    processed(context)
    service.catalog.add_root(context.root)
    entry = service.catalog.scan()[0]
    parent = tmp_path / "target"
    parent.mkdir()
    before = service._signature(entry.folder)
    monkeypatch.setattr(service, "_same_volume", lambda *_: False)
    if failure == "copy":
        monkeypatch.setattr(shutil, "copytree", lambda *_: (_ for _ in ()).throw(OSError("copy failed")))
    if failure == "verify":
        original_signature = service._signature
        monkeypatch.setattr(
            service,
            "_signature",
            lambda folder: {} if folder.name.startswith(".processing-move-") else original_signature(folder),
        )
    if failure == "remove":
        original_remove = shutil.rmtree

        def fail_remove(path, *args, **kwargs):
            if Path(path) == entry.folder:
                raise OSError("source removal failed")
            return original_remove(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", fail_remove)
    future = service.move(entry, parent)
    if failure == "none":
        future.result(10)
        assert not entry.folder.exists()
        assert service._signature(parent / entry.name) == before
    else:
        with pytest.raises(OSError):
            future.result(10)
        assert service._signature(entry.folder) == before
        assert (parent / entry.name).exists() == (failure == "remove")
    if failure in {"none", "remove"}:
        service.repository.save_workspace("processing/roots", [])
        # Restart discovery also consults journals; no deletion is replayed.
        assert parent / entry.name in {e.folder for e in service.catalog.scan()}
    assert not list(parent.glob(".processing-move-*"))


def test_finalized_wal_is_read_on_copy_without_modifying_sources(tmp_path):
    context = capture(tmp_path, [frame(0)])
    segment = next(context.raw_folder.glob("*.sqlite3"))
    # Keep a writer alive only to create a realistic committed WAL fixture;
    # processing is pointed at its isolated frozen copy with a completed summary.
    live = SegmentWriter(tmp_path / "live")
    live.append(1, frame(7))
    try:
        source = Path(live.paths[0])
        shutil.copyfile(source, segment)
        shutil.copyfile(Path(str(source) + "-wal"), Path(str(segment) + "-wal"))
        before = processing.fingerprints(read_device(context.folder), threading.Event())
        result = processed(context)
        assert ResultReader(result).frame(1)["elapsed"] == 0.875
        assert processing.fingerprints(read_device(context.folder), threading.Event()) == before
        assert not Path(str(segment) + "-shm").exists()
    finally:
        live.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing modes protect unfinished WAL recovery")
def test_unfinished_wal_copy_recovers_last_frame_and_never_modifies_original(tmp_path, service):
    context = capture(tmp_path / "offline", [frame(0)])
    (context.raw_folder / "summary.json").unlink()
    assert convert_csv(context.folder)["converted"] == 1
    live = SegmentWriter(tmp_path / "live")
    try:
        live.append(1, frame(0))
        live.append(2, frame(1))
        segment = Path(live.paths[0])
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(segment) + suffix)
            shutil.copyfile(path, context.raw_folder / path.name)
    finally:
        live.close()

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in context.folder.rglob("*") if p.is_file()}

    before = snapshot()
    (entry,) = scan_recordings((context.root,))
    with pytest.raises(ValueError, match="未正常收尾"):
        service.check_idle(entry)
    result = service.export_csv(entry, 0, tmp_path).result(10)
    assert "原始 2 帧" in result["warning"] and "原 CSV 有 1 行" in result["warning"]
    assert len((Path(result["exported"]) / "数据_00001.csv").read_bytes().splitlines()) == 3
    assert snapshot() == before
    saved = processing.read_json(processed(context) / "result.json")
    assert saved["frames"] == 2 and not saved["complete"]
    assert all((p.stat().st_mtime_ns, p.read_bytes()) == value for p, value in before.items())


def test_active_unsummarized_writer_is_never_treated_as_offline(tmp_path, service):
    context = capture(tmp_path / "active", [])
    (context.raw_folder / "summary.json").unlink()
    live = SegmentWriter(context.raw_folder)
    try:
        live.append(1, frame())
        target = tmp_path / "blocked"
        with pytest.raises(ValueError, match="活动写入"):
            export_analysis(context.folder, target)
        assert not target.exists()
        (entry,) = scan_recordings((context.root,))
        with pytest.raises(ValueError, match="活动写入"):
            service.export_csv(entry, 0, tmp_path)
        with pytest.raises(ValueError, match="活动写入"):
            processed(context)
        live.append(2, frame(1))
    finally:
        live.close()
    assert len(list(read_frames(Path(live.paths[0])))) == 2


def test_orphan_shm_never_creates_source_wal(tmp_path):
    context = capture(tmp_path, [frame()])
    (context.raw_folder / "summary.json").unlink()
    segment = next(context.raw_folder.glob("*.sqlite3"))
    shm = Path(str(segment) + "-shm")
    data = b"\x00" * 32768
    shm.write_bytes(data)
    export_analysis(context.folder, tmp_path / "export")
    assert shm.read_bytes() == data and not Path(str(segment) + "-wal").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing modes protect unfinished WAL recovery")
def test_unfinished_wal_recovery_rejects_changes_before_publication(tmp_path):
    context = capture(tmp_path / "changed", [])
    (context.raw_folder / "summary.json").unlink()
    live = SegmentWriter(context.raw_folder)
    try:
        live.append(1, frame())
        live.append(2, frame(1))
        copy = tmp_path / "copy"
        shutil.copytree(context.folder, copy)
    finally:
        live.close()
    frames = processing.iter_source_frames(read_device(copy))
    assert next(frames)["sequence"] == 1
    (copy / "_raw" / "acquisition-events.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="发生变化"):
        list(frames)


def test_corrupt_batch_member_and_child_root_stay_in_whole_batch(tmp_path):
    batch = BatchSaveContext(tmp_path, started_at=START)
    first = capture(tmp_path, batch=batch)
    second = capture(tmp_path, batch=batch)
    (second.raw_folder / "recording.json").write_text("broken")
    (entry,) = scan_recordings((first.folder,))
    assert entry.scope == "batch" and entry.folder == batch.folder and len(entry.devices) == 2
    assert sum(bool(d.error) for d in entry.devices) == 1


def test_source_change_during_processing_does_not_publish(tmp_path, monkeypatch):
    context = capture(tmp_path)
    original = processing.ProcessedWriter.append

    def change_source(self, frame):
        original(self, frame)
        with (context.raw_folder / "acquisition-events.jsonl").open("a") as stream:
            stream.write("{}\n")

    monkeypatch.setattr(processing.ProcessedWriter, "append", change_source)
    with pytest.raises(ValueError, match="数据变化"):
        processed(context)
    assert current_result(result_home(context.folder, read_device(context.folder))) is None


@pytest.mark.parametrize("damage", ["cache", "csv", "pointer"])
def test_reprocessing_repairs_broken_outputs_without_changing_sources(tmp_path, damage):
    context = capture(tmp_path)
    previous = processed(context)
    source = processing.fingerprints(read_device(context.folder), threading.Event())
    if damage == "cache":
        (previous / "data.sqlite3").write_bytes(b"broken")
    elif damage == "csv":
        next(previous.glob("数据_*.csv")).unlink()
    else:
        (previous.parent / "current.json").write_text("[]")
    rebuilt = processed(context)
    assert previous != rebuilt and previous.exists()
    assert ResultReader(rebuilt).info()["frames"] == 3
    assert processing.fingerprints(read_device(context.folder), threading.Event()) == source


@pytest.mark.parametrize("tuple_result", [False, True])
def test_recycle_success_delegates_whole_directory_without_delete_fallback(
    service, tmp_path, monkeypatch, tuple_result
):
    from PySide6.QtCore import QFile

    context = capture(tmp_path)
    processed(context)
    (entry,) = scan_recordings((context.root,))
    recycle = tmp_path / "isolated-trash"

    def trash(path):
        assert Path(path) == entry.folder
        Path(path).rename(recycle)
        return (True, str(recycle)) if tuple_result else True

    monkeypatch.setattr(QFile, "moveToTrash", trash)
    assert service.trash(entry).result(10)["trash"] == (str(recycle) if tuple_result else "")
    assert (recycle / ".processing-cache").is_dir() and (recycle / "_raw").is_dir()


def test_network_frame_preserves_iq_and_plots_both_components(tmp_path, qapp):
    from lab_control.application.processing_figures import generate_pngs
    from lab_control.storage.processing_results import plot_series

    axis = np.array([1e6, 3e6, 8e6])
    iq = np.array([3 + 4j, -1j, 1 + 0j], dtype=np.complex64)
    sample = Measurement("selected_s_parameter", "ratio", iq, 1, axis, "Hz")
    folder = processed(capture(tmp_path, [frame(measurements=[sample])], adapter="rs.znb3004"))
    reader = ResultReader(folder)
    (stored,) = reader.frame(1)["measurements"]
    np.testing.assert_array_equal(stored["values"], iq)
    assert stored["values"].dtype == iq.dtype
    amplitude, phase = plot_series([stored])
    np.testing.assert_array_equal(amplitude["axis"], axis)
    np.testing.assert_allclose(amplitude["values"], [5, 1, 1])
    np.testing.assert_allclose(phase["values"], [53.1301, -90, 0], rtol=1e-5)
    assert (amplitude["unit"], phase["unit"]) == ("ratio", "°")
    generate_pngs(folder, threading.Event(), lambda *_: None)
    pngs = list((folder / "图片").rglob("*.png"))
    assert len(pngs) == 2 and all(p.stat().st_size > 1000 for p in pngs)


def test_all_overview_sources_can_be_processed_offline():
    from lab_control.application.catalog import surface_applicable
    from lab_control.application.controls import data_sources
    from lab_control.domain.connections import ConnectionConfig

    for key, definition in DEVICE_DEFINITIONS.items():
        if surface_applicable({"adapterId": key}, "monitoring") and data_sources(
            ConnectionConfig("mock://source", key, "mock")
        ):
            assert definition.offline_processing is not None, key
