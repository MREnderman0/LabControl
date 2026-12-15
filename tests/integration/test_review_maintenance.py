"""Regression tests for per-site upgrades, history inspection and log handling."""

import json
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from lab_control.application.recording_policy import install_policies, release_policies
from lab_control.deployment.catalog import load_manifest
from lab_control.instruments.registry import DEVICE_DEFINITIONS
from lab_control.storage.history_check import check_recording
from lab_control.storage.recording_source import _read_only_wal
from lab_control.storage.repository import Repository
from lab_control.ui.pages.operation_log import LogEntry, local_entries


def test_damage_isolated_without_overwriting_original(tmp_path):
    repo = Repository(tmp_path)
    try:
        bad = ["{", '{"candidates":{}}', '{"id":"2","candidates":{"a":"bad"}}']
        with repo.db:
            repo.db.executemany("INSERT INTO inventory VALUES (?, ?)", enumerate(bad))
        repo.save({"id": "ok", "candidates": {}})
        assert [d["id"] for d in repo.records()] == ["ok"]
        assert set(repo.invalid_inventory) == {"0", "1", "2"}
        with pytest.raises(ValueError):
            repo.save({"id": "0", "candidates": {}})
        assert repo.db.execute("SELECT document FROM inventory WHERE id='0'").fetchone()[0] == "{"
    finally:
        repo.close()


def test_stats_are_compact_and_separate(tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    monkeypatch.delenv("LAB_CONTROL_TRACE_FRAMES", raising=False)
    try:
        repo.audit("pipeline_statistics", frames=[dict(acquisition_seconds=i) for i in range(200)])
        repo.audit("acquisition_interrupted", recovery={"error": "timeout"})
        data = json.loads(next((tmp_path / "logs/performance").glob("*.jsonl")).read_text("utf-8"))
        assert (
            "frames" not in data and data["frame_count"] == 200 and data["acquisition_seconds"]["max"] == 199
        )
        assert "pipeline_statistics" not in next((tmp_path / "logs").glob("*.jsonl")).read_text("utf-8")
        entry = LogEntry("", "acquisition_interrupted", {"recovery": {"error": "timeout"}})
        assert entry.problem and entry.summary == "timeout"
    finally:
        repo.close()


def test_local_log_day_crosses_utc_boundary(tmp_path):
    from datetime import UTC, datetime, timedelta

    midnight = datetime(2026, 12, 14)
    paths = set()
    for index in range(-10, 35):
        stamp = (midnight + timedelta(hours=index)).astimezone(UTC)
        path = tmp_path / f"{stamp.date()}.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"timestamp": stamp.isoformat(), "event": str(index)}) + "\n")
        paths.add(path)
    rows = local_entries(sorted(paths, reverse=True), "2026-12-14")
    assert [row.event for row in rows] == [str(i) for i in reversed(range(24))]


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing flags")
def test_unicode_wal_remains_exclusive(tmp_path):
    path = tmp_path / "测温 📌" / "segment-00001.sqlite3"
    path.parent.mkdir()
    path.write_bytes(b"test")
    Path(str(path) + "-wal").write_bytes(b"journal")
    with _read_only_wal(path, finalized=True):
        with pytest.raises(PermissionError):
            path.open("r+b")
    with path.open("r+b"), pytest.raises(ValueError, match="活动写入"), _read_only_wal(path, finalized=True):
        pass


def test_history_check_counts_physical_csv_rows(tmp_path):
    raw = tmp_path / "_raw"
    raw.mkdir()
    (raw / "recording.json").write_text(
        json.dumps(dict(kind="continuous", adapter_id="pangu.kt616r")), "utf-8"
    )
    (raw / "summary.json").write_text(json.dumps(dict(committed=2, converted=1)), "utf-8")
    db = sqlite3.connect(raw / "segment-00001.sqlite3")
    try:
        db.execute("CREATE TABLE frames (seq INTEGER PRIMARY KEY, document TEXT)")
        db.executemany(
            "INSERT INTO frames VALUES (?,?)", [(n, json.dumps({"timestamp": str(n)})) for n in (1, 2)]
        )
        db.commit()
    finally:
        db.close()
    (tmp_path / "数据_001.csv").write_text("t,v\n1,1\n", encoding="utf-8-sig")
    result = check_recording(tmp_path, threading.Event())
    assert (result["frames"], result["csv"], result["first"], result["last"]) == (2, 1, "1", "2")
    assert result["warnings"]


def test_bound_auto_record_policies_are_scoped(tmp_path):
    adapter = "joinwit.jw8105"
    original = DEVICE_DEFINITIONS[adapter]
    repo = Repository(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/recording-policies.json").write_text(
        json.dumps({"version": 1, "devices": {"m": {"plan": "bound-power-v1", "usb_instance_id": "port"}}}),
        "utf-8",
    )
    records = {"m": dict(adapterId=adapter, config=dict(usb_instance_id="port"))}
    rt = NS(
        repository=repo,
        hardware=True,
        inventory=NS(records=records, lock=threading.Lock()),
        record_on_connect={"m": adapter},
    )
    try:
        install_policies(rt)
        current = DEVICE_DEFINITIONS[adapter]
        assert current.matches_manual_port({"usb_instance_id": "PORT"})
        assert not current.matches_manual_port({"usb_instance_id": "different"})
        repo.save_workspace("monitoring_channels/optical_power_meter", {"device:m": [2]})
        caps = NS(identity=NS(model="JW8105"), channels=(1, 2))
        session = NS(config=NS(usb_instance_id="port"))
        req = current.auto_record_plan(rt, "m", session, caps, rt.auto_record_policies["m"])
        assert req.channels == (2,) and not req.allow_setup
        session.config.usb_instance_id = "different"
        with pytest.raises(Exception, match="USB"):
            current.auto_record_plan(rt, "m", session, caps, rt.auto_record_policies["m"])
        release_policies(rt)
        records["m"]["config"]["usb_instance_id"] = "other"
        install_policies(rt)
        assert not rt.record_on_connect
    finally:
        release_policies(rt)
        repo.close()
    assert DEVICE_DEFINITIONS[adapter] is original


def test_pt100_policy_requires_verified_temperature():
    from lab_control.domain.instruments import DeviceError

    plan = DEVICE_DEFINITIONS["keithley.2701"].auto_record_plan
    info = {"acquisition_channels": [101, 102], "reading_quantity": "temperature", "reading_unit": "°C"}
    caps = NS(details=info)
    options = {"plan": "pt100-routing-v1"}
    assert plan(None, "m", None, caps, options).allow_setup
    info["reading_unit"] = "V"
    with pytest.raises(DeviceError):
        plan(None, "m", None, caps, options)


@pytest.mark.skipif(os.name != "nt", reason="Legacy Windows runtime")
def test_failed_preparation_does_not_split_workspace(monkeypatch, tmp_path):
    from lab_control.deployment.materials import prepare_component
    from lab_control.storage.runtime import default_home, hardware_lock_home

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    legacy = tmp_path / "TF-LabControl"
    legacy.mkdir()
    component = next(c for c in load_manifest()["components"] if c["id"] == "rs-visa")
    assert prepare_component(component, caches=(), download=False)["state"] == "blocked"
    assert default_home().samefile(legacy) and hardware_lock_home().samefile(legacy)
    assert not (tmp_path / "LabControl").exists()


@pytest.mark.parametrize(
    "version, key", [("5.2.12.0", "keithley-usb"), ("3.9.7.0", "keithley-usb"), ("4.0.2026.2", "wch-ch34x")]
)
def test_package_and_signed_binding_versions(monkeypatch, key, version):
    from lab_control.deployment import windows

    c = next(item for item in load_manifest()["components"] if item["id"] == key)
    monkeypatch.setattr(windows, "driver_packages", lambda infs: {infs[0]: [version]})
    driver = dict(DeviceID=c["detection"]["hardware_ids"][0], DriverVersion=version, IsSigned=True)
    state, reason = windows.inspect_serial(c, {"drivers": []})
    assert state == "unknown" and "驱动包已入库，尚未确认绑定" in reason
    assert version in reason
    assert windows.inspect_serial(c, {"drivers": [driver]})[0] == "ok"
    assert windows.inspect_serial(c, {"drivers": [dict(driver, IsSigned=False)]})[0] == "unknown"


@pytest.mark.parametrize("args", [[], ["--config", "work.toml"], ["--config=work.toml"]])
def test_update_keeps_config(monkeypatch, tmp_path, args):
    from lab_control.ui.pages import software_update as ui

    env = {}
    monkeypatch.setattr("sys.argv", ["lab_control", *args])
    monkeypatch.setattr(ui.updates, "verify_file", lambda *_: None)
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **kw: env.update(kw["env"]))
    ui.SoftwareUpdates.after_shutdown(NS(armed=True, package=tmp_path / "app", release=object()))
    assert env.get("LABCONTROL_RELAUNCH_CONFIG") == (str(Path("work.toml").resolve()) if args else None)


def test_repeated_preparation_cancel(qtbot, tmp_path):
    from lab_control.ui.pages.component_preparation import ComponentPreparationPanel

    runtime = NS(repository=NS(root=tmp_path), configurations=(), inventory=NS(all=lambda: []))
    seen = []

    def inspector(*args, cancel, **kw):
        seen.append(cancel)
        cancel.wait(2)
        return {"items": []}

    panel = ComponentPreparationPanel(
        runtime, inspector=inspector, preparer=lambda *a, **kw: pytest.fail("unexpected download")
    )
    qtbot.addWidget(panel)
    try:
        assert not {"ni-4882", "keysight-iolibs"}.intersection(panel.selected())
        for count in (1, 2):
            panel.prepare_button.click()
            qtbot.waitUntil(lambda: len(seen) == count)
            panel.cancel_button.click()
            assert seen[-1].is_set()
            qtbot.waitUntil(panel.prepare_button.isEnabled)
    finally:
        panel.shutdown()
