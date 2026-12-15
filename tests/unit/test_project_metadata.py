"""Check the distribution separately from source fallback and generated egg-info."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lab_control.deployment import preflight, selftest


def _metadata(path, name, version, *, egg=False):
    path.mkdir(parents=True)
    (path / ("PKG-INFO" if egg else "METADATA")).write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "frozen,registered,egg,expected",
    [
        (False, (), False, "missing"),
        (False, (), True, "missing"),
        (False, ("0.3.0",), False, "incompatible"),
        (False, ("0.3.3", "0.3.0"), False, "incompatible"),
        (False, ("0.3.3",), True, "ok"),
        (True, (), False, "missing"),
        (True, ("0.3.0",), False, "incompatible"),
        (True, ("0.3.3",), False, "ok"),
    ],
)
def test_bootstrap_display_never_substitutes_for_registration(tmp_path, frozen, registered, egg, expected):
    # -I -S keeps both the developer venv and user packages out of this fixture.
    location = tmp_path / ("_internal" if frozen else "src")
    package = location / "lab_control"
    deployment = package / "deployment"
    deployment.mkdir(parents=True)
    shutil.copy2(Path(preflight.__file__).parents[1] / "__init__.py", package)
    shutil.copy2(preflight.__file__, deployment)
    if frozen:
        (deployment / "release-manifest.json").write_text('{"software_version":"0.3.3"}', encoding="utf-8")
    else:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname="labcontrol"\nversion="0.3.3"\n', encoding="utf-8"
        )
        _metadata(location / "tf_labcontrol_shell-0.3.0.dist-info", "tf-labcontrol-shell", "0.3.0")
    if egg:
        _metadata(location / "labcontrol.egg-info", "labcontrol", "0.3.3", egg=True)
    for version in registered:
        _metadata(location / f"labcontrol-{version}.dist-info", "labcontrol", version)
    program = """
import json, sys
sys.frozen = sys.argv[2] == 'True'
sys.path.insert(0, sys.argv[1])
import lab_control
from lab_control.deployment.preflight import project_metadata
assert 'PySide6' not in sys.modules and 'numpy' not in sys.modules
print(json.dumps([lab_control.__version__, project_metadata()]))
"""
    output = subprocess.check_output(
        [sys.executable, "-B", "-I", "-S", "-c", program, str(location), str(frozen)],
        cwd=tmp_path,
        timeout=20,
    )
    displayed, result = json.loads(output)
    assert result["key"] == "python:labcontrol"
    assert result["state"] == expected
    assert result["expected_version"] == "0.3.3"
    if not registered:
        assert displayed == "0.3.3" and result["version"] is None
        if frozen:
            assert "恢复完整程序目录" in result["action"]
        else:
            assert "tf-labcontrol-shell 0.3.0" in result["reason"]
            assert "setup-dev.ps1" in result["action"]


def test_damaged_release_manifest_is_not_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(preflight, "__file__", str(tmp_path / "preflight.py"))
    (tmp_path / "release-manifest.json").write_text("{}", encoding="utf-8")
    result = preflight.project_metadata()
    assert result["state"] == "error"
    assert "software_version" in result["reason"]


def test_selftest_writes_actionable_project_failure_before_hardware_or_gui(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "check_core", lambda: [])
    monkeypatch.setattr(preflight.importlib.metadata, "distributions", lambda **kw: iter(()))
    path = tmp_path / "中文路径" / "诊断.json"
    assert selftest.run(path) == 1
    report = json.loads(path.read_text(encoding="utf-8"))
    assert not report["passed"] and not report["hardware_accessed"] and not report["settings_changed"]
    assert report["state"] == "error" and "labcontrol" in report["error"]
    assert not report["repair_plan"]["inspection_complete"]
    item = report["items"][0]
    assert item["id"] == "python:labcontrol" and item["state"] == "missing"
    assert "setup-dev.ps1" in item["action"]
    assert report["repair_plan"]["actions"][0]["action"] == item["action"]
