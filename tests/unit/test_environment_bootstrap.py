"""Smoke the two diagnostic entry points without a working scientific/GUI stack."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("name", ["numpy", "PySide6"])
@pytest.mark.parametrize("entry", ["--cli", "--deployment-check", "desktop"])
def test_missing_runtime_can_report_before_device_imports(tmp_path, name, entry):
    report = tmp_path / ("maintenance/startup-error.json" if entry == "desktop" else "诊断.json")
    args = {
        "--cli": ["--cli", "--home", str(tmp_path), "environment", "--report", str(report)],
        "--deployment-check": ["--deployment-check", str(report)],
        "desktop": [],
    }[entry]
    code = """
import sys
import runpy
missing = sys.argv.pop(1)
class Block:
    def find_spec(self, fullname, path, target=None):
        if fullname.split('.')[0] == missing:
            raise ModuleNotFoundError('fixture missing ' + missing, name=missing)
sys.meta_path.insert(0, Block())
try:
    runpy.run_module('lab_control', run_name='__main__')
finally:
    assert 'lab_control.application.runtime' not in sys.modules
"""
    env = {
        **os.environ,
        "LAB_CONTROL_HOME": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path),
        "QT_QPA_PLATFORM": "offscreen",
        "LABCONTROL_UPDATE_CHECK": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONUTF8": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, name, *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == (1 if entry == "--deployment-check" else 2), proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert not data["passed"] and not data["hardware_accessed"] and not data["settings_changed"]
    assert data["state"] == "error" and not data["repair_plan"]["inspection_complete"]
    item = next(row for row in data["items"] if row["id"] == "python:" + name)
    assert item["version"] and "fixture missing " + name in item["error"]
    assert "setup-dev.ps1" in item["action"]
    if entry == "--cli":
        assert json.loads(proc.stdout.decode("utf-8")) == data


def test_environment_uses_read_only_gui_scope_and_recording_path(tmp_path, monkeypatch, capsys):
    from lab_control.application.config import load_config
    from lab_control.cli.main import main
    from lab_control.deployment import environment
    from lab_control.deployment.inspection_scope import runtime_configurations

    config = tmp_path / "config/devices.toml"
    config.parent.mkdir()
    config.write_text(
        '[[devices]]\nresource="fixture1"\nadapter="pico.6404e"\ntransport="pico"', encoding="utf-8"
    )
    config.with_name("lan-discovery.toml").write_text("enabled=false", encoding="utf-8")
    data_dir = tmp_path / "记录"
    records = [
        dict(
            id="first", config=dict(resource="fixture1", adapter="pico.6404e", transport="pico", options=[])
        ),
        dict(id="second", config=dict(resource="fixture2", adapter="ni.9230", transport="nidaqmx")),
    ]
    database = tmp_path / "inventory.sqlite3"
    db = sqlite3.connect(database)
    try:
        db.execute("CREATE TABLE inventory(id TEXT PRIMARY KEY, document TEXT)")
        db.execute("CREATE TABLE workspace(id TEXT PRIMARY KEY, document TEXT)")
        for record in records:
            db.execute("INSERT INTO inventory VALUES (?,?)", (record["id"], json.dumps(record)))
        db.execute("INSERT INTO workspace VALUES ('data_storage/root',?)", (json.dumps(str(data_dir)),))
        db.commit()
    finally:
        db.close()
    before = database.read_bytes()
    seen = []

    def inspect(root, configs, **options):
        seen.append((root, configs, options))
        return {"state": "complete" if len(seen) == 1 else "cancelled", "items": []}

    monkeypatch.setattr(environment, "inspect_environment", inspect)
    args = ["--home", str(tmp_path), "environment"]
    assert main(args) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["sources"]["inventory_added"] == 1 and value["sources"]["configured"] == 1
    assert value["sources"]["data_root_source"] == "workspace"
    runtime = SimpleNamespace(
        configurations=load_config(config), inventory=SimpleNamespace(all=lambda: records)
    )
    assert seen == [
        (tmp_path, runtime_configurations(runtime), dict(lan=False, data_root=data_dir, scope="full"))
    ]
    assert len(seen[0][1]) == 2
    other = tmp_path / "不保存"
    assert main([*args, "--config-only", "--data-root", str(other), "--repair-plan"]) == 2
    assert not json.loads(capsys.readouterr().out)["inspection_complete"]
    assert seen[1][1] == load_config(config) and seen[1][2]["data_root"] == other
    assert database.read_bytes() == before and not other.exists()
    assert not list(tmp_path.rglob("hardware.lock"))


def test_invalid_inventory_db_still_writes_inspection_failure(tmp_path, capsys):
    from lab_control.cli.main import main

    (tmp_path / "inventory.sqlite3").write_bytes(b"fixture damaged database")
    report = tmp_path / "error.json"
    assert main(["--home", str(tmp_path), "environment", "--report", str(report)]) == 2
    value = json.loads(capsys.readouterr().out)
    assert value["state"] == "error" and "DatabaseError" in value["error"]
    assert json.loads(report.read_text(encoding="utf-8")) == value
