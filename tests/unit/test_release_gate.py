"""Release integrity checks use fake bundles only. No compiler, private key or physical devices."""

import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lab_control.storage.provenance import source_sha256

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import release_gate as gate

    monkeypatch.setattr(gate, "ROOT", tmp_path)
    bundle = tmp_path / "bundle"
    manifest = bundle / gate.MANIFEST
    manifest.parent.mkdir(parents=True)
    (bundle / "LabControl.exe").write_bytes(b"fake exe")
    (bundle / "maintenance").mkdir()
    (tmp_path / "deployment/packages").mkdir(parents=True)
    (tmp_path / "src/lab_control").mkdir(parents=True)
    (tmp_path / "src/lab_control/module.py").write_bytes(b"# fake module")
    inventory = tmp_path / "deployment/components.json"
    inventory.write_bytes(b"{}")
    (manifest.parent / "components.json").write_bytes(inventory.read_bytes())
    (bundle / "maintenance/components.json").write_bytes(inventory.read_bytes())
    (tmp_path / "deployment/packages/manifest.json").write_bytes(b"{}")
    (tmp_path / "uv.lock").write_bytes(b"lock")
    strict = {"passed": True, "mode": "release", "distribution": "online"}

    def check(root, *, release, distribution, selected, caches):
        assert root == tmp_path and release and distribution == "online" and not selected
        assert caches == (bundle / "maintenance/packages",)
        return strict

    monkeypatch.setattr(gate, "check", check)
    metadata = {
        "kind": "release_manifest",
        "release_ready": True,
        "software_version": "1.0.0",
        "target": "windows-x64",
        "distribution": "online",
        "deployment_check": strict,
        "source_sha256": source_sha256(tmp_path / "src/lab_control"),
        "components_sha256": gate.sha256(inventory),
        "offline_packages_manifest_sha256": gate.sha256(tmp_path / "deployment/packages/manifest.json"),
        "uv_lock_sha256": gate.sha256(tmp_path / "uv.lock"),
    }
    manifest.write_text(json.dumps(metadata), encoding="utf-8")
    report = tmp_path / "smoke.json"
    smoke = {
        "passed": True,
        "frozen": True,
        "isolated_bundle": True,
        "path_sanitized": True,
        "connector_without_arguments_requires_connection": True,
        "runtime_imports": True,
        "corrupt_worker_preserved_input": True,
        "hardware_accessed": False,
        "software_version": "1.0.0",
        "exe_sha256": gate.sha256(bundle / "LabControl.exe"),
        "bundle_sha256": gate.bundle_digest(bundle),
    }
    report.write_text(json.dumps(smoke), encoding="utf-8")
    return gate, bundle, report


def _refresh_bundle_report(gate, bundle, report, **manifest_changes):
    # Rescan the mutated fixture so a stale fingerprint cannot mask a missing policy check.
    manifest = bundle / gate.MANIFEST
    if manifest_changes:
        metadata = json.loads(manifest.read_text("utf-8"))
        metadata.update(manifest_changes)
        manifest.write_text(json.dumps(metadata), encoding="utf-8")
    smoke = json.loads(report.read_text("utf-8"))
    smoke["bundle_sha256"] = gate.bundle_digest(bundle)
    report.write_text(json.dumps(smoke), encoding="utf-8")


@pytest.fixture
def prerelease(release, tmp_path, monkeypatch):
    gate, bundle, report = release
    (tmp_path / "scripts").mkdir()
    for name in (
        "maintenance-common.ps1",
        "repair_53100a_driver.ps1",
        "ensure_vc_runtime.ps1",
        "launch-kplusk-config.ps1",
    ):
        contents = f"# {name}".encode()
        (tmp_path / "scripts" / name).write_bytes(contents)
        (bundle / "maintenance" / name).write_bytes(contents)
    strict = {
        "schema_version": 1,
        "mode": "release",
        "distribution": "online",
        "errors": [],
        "pending": {"example": ["validation not verified"]},
        "passed": False,
    }

    def check(root, *, release, distribution, selected, caches):
        assert root == tmp_path and release and distribution == "online" and not selected
        assert caches == (bundle / "maintenance/packages",)
        return strict

    monkeypatch.setattr(gate, "check", check)
    _refresh_bundle_report(
        gate,
        bundle,
        report,
        release_ready=False,
        prerelease=True,
        selected_components=[],
        deployment_check=strict,
    )
    return gate, bundle, report, strict


def test_online_prerelease_requires_its_own_installer_evidence(prerelease, tmp_path):
    gate, bundle, report, strict = prerelease
    proof = gate.release_evidence(bundle, report, "1.0.0", prerelease=True)
    assert proof["channel"] == "prerelease" and strict["pending"] and not strict["passed"]
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"fake installer")
    digest = gate.sha256(installer)
    evidence = json.dumps(dict(proof, installer_sha256=digest))
    installer.with_suffix(".release.json").write_text(evidence, encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        gate.verify_installer(installer, bundle, report, "1.0.0", prerelease=True)
    installer.with_suffix(".prerelease.json").write_text(evidence, encoding="utf-8")
    assert gate.verify_installer(installer, bundle, report, "1.0.0", prerelease=True) == digest
    with pytest.raises(ValueError):
        gate.verify_installer(installer, bundle, report, "1.0.0")
    installer.write_bytes(b"other installer")
    with pytest.raises(ValueError):
        gate.verify_installer(installer, bundle, report, "1.0.0", prerelease=True)


@pytest.mark.parametrize("ready", [False, True])
def test_prerelease_rejects_ordinary_development_and_release_bundles(release, ready):
    gate, bundle, report = release
    _refresh_bundle_report(gate, bundle, report, release_ready=ready, selected_components=[])
    with pytest.raises(ValueError):
        gate.release_evidence(bundle, report, "1.0.0", prerelease=True)


@pytest.mark.parametrize(
    "changes",
    [
        {"prerelease": False},
        {"release_ready": True},
        {"distribution": "offline"},
        {"selected_components": ["example"]},
        {"deployment_check": {"passed": True}},
    ],
)
def test_prerelease_rejects_invalid_manifest(prerelease, changes):
    gate, bundle, report, _ = prerelease
    _refresh_bundle_report(gate, bundle, report, **changes)
    with pytest.raises(ValueError):
        gate.release_evidence(bundle, report, "1.0.0", prerelease=True)


@pytest.mark.parametrize("change", ["errors", "pending", "source", "smoke", "bundle"])
def test_prerelease_rechecks_sources_deployment_and_smoke(prerelease, tmp_path, change):
    gate, bundle, report, strict = prerelease
    if change == "errors":
        strict["errors"].append("invalid inventory")
        _refresh_bundle_report(gate, bundle, report, deployment_check=strict)
    elif change == "pending":
        strict["pending"]["example"].append("redistribution not verified")
    elif change == "source":
        (tmp_path / "src/lab_control/module.py").write_bytes(b"# changed")
    elif change == "smoke":
        smoke = json.loads(report.read_text("utf-8"))
        report.write_text(json.dumps(dict(smoke, passed=False)), encoding="utf-8")
    else:
        (bundle / "LabControl.exe").write_bytes(b"changed")
    with pytest.raises(ValueError):
        gate.release_evidence(bundle, report, "1.0.0", prerelease=True)


@pytest.mark.parametrize(
    "relative",
    [
        "maintenance/packages/setup.exe",
        "maintenance/extra.txt",
        "maintenance/ensure_vc_runtime.ps1",
        "_internal/driver/Setup.EXE",
        "_internal/driver/driver.inf",
        "_internal/driver/device.sys",
        "_internal/driver/installer.msi",
        "_internal/driver/runtime.zip",
        "_internal/base_library.zip",
        "_internal/inventory.sqlite3",
        "_internal/config/record-on-connect.json",
        "user-data.sqlite3",
    ],
)
def test_online_prerelease_rejects_unexpected_files_even_after_smoke(prerelease, relative):
    gate, bundle, report, _ = prerelease
    path = bundle / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"unapproved payload")
    _refresh_bundle_report(gate, bundle, report)
    with pytest.raises(ValueError):
        gate.release_evidence(bundle, report, "1.0.0", prerelease=True)


def test_only_exact_release_installer_can_be_signed(release, tmp_path):
    gate, bundle, report = release
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"fake installer")
    proof = gate.release_evidence(bundle, report, "1.0.0")
    with pytest.raises(FileNotFoundError):
        gate.verify_installer(installer, bundle, report, "1.0.0")
    digest = gate.sha256(installer)
    installer.with_suffix(".release.json").write_text(
        json.dumps(dict(proof, installer_sha256=digest)), encoding="utf-8"
    )
    assert gate.verify_installer(installer, bundle, report, "1.0.0") == digest
    installer.write_bytes(b"another installer")
    with pytest.raises(ValueError, match="Installer does not match"):
        gate.verify_installer(installer, bundle, report, "1.0.0")


@pytest.mark.parametrize(
    "changed",
    ["source", "uv.lock", "catalog", "development", "version", "dll", "smoke", "deployment"],
)
def test_release_rejects_mismatched_or_unverified_inputs(release, tmp_path, monkeypatch, changed):
    gate, bundle, report = release
    if changed == "source":
        (tmp_path / "src/lab_control/module.py").write_bytes(b"changed")
    elif changed == "uv.lock":
        (tmp_path / "uv.lock").write_bytes(b"changed")
    elif changed == "catalog":
        (bundle / "maintenance/components.json").write_bytes(b"changed")
    elif changed == "development":
        manifest = bundle / gate.MANIFEST
        value = json.loads(manifest.read_text("utf-8"))
        manifest.write_text(json.dumps(dict(value, release_ready=False)), "utf-8")
    elif changed == "dll":
        (bundle / "extra.dll").write_bytes(b"unverified")
    elif changed == "smoke":
        value = json.loads(report.read_text("utf-8"))
        report.write_text(json.dumps(dict(value, passed=False)), "utf-8")
    elif changed == "deployment":
        monkeypatch.setattr(gate, "check", lambda *args, **kwargs: {"passed": False})
    with pytest.raises(ValueError):
        gate.release_evidence(bundle, report, "2.0.0" if changed == "version" else "1.0.0")


def test_development_bundle_is_rejected_before_compilation_or_key_access(release, tmp_path, monkeypatch):
    gate, bundle, report = release
    from lab_control.deployment.software_update import VERSION, Release

    manifest = bundle / gate.MANIFEST
    value = json.loads(manifest.read_text("utf-8"))
    manifest.write_text(json.dumps(dict(value, release_ready=False, software_version=VERSION)), "utf-8")
    sign = ROOT / "scripts/sign_software_update.py"
    build = ROOT / "scripts/build_installer.py"
    installer = tmp_path / Release(VERSION, "", 0, "").filename
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    for script, args in (
        (build, [bundle, tmp_path, "--release"]),
        (sign, ["--installer", installer, "--bundle", bundle, "--notes", tmp_path, "--output", tmp_path]),
    ):
        monkeypatch.setattr(sys, "argv", list(map(str, [script, *args, "--smoke-report", report])))
        with pytest.raises(SystemExit) as failure:
            runpy.run_path(str(script))["main"]()
        assert failure.value.code == 2


def test_entry_audit_does_not_execute_modules_or_accept_placeholders(tmp_path):
    audit = runpy.run_path(str(ROOT / "scripts/check_hardware_entries.py"))
    status = audit["entry_status"]
    hardware = tmp_path / "hardware"
    hardware.mkdir()
    definition = SimpleNamespace(root=tmp_path, readonly_check=None, readonly_probe=None)
    readonly, plan = hardware / "readonly.py", hardware / "README.md"
    plan.write_text("not_tested", "utf-8")
    readonly.write_text("raise RuntimeError('do not import')\ndef main():\n    raise Unsupported()", "utf-8")
    assert status(definition)["state"] == "reserved"
    plan.write_text("hardware.verify --config example --phase readonly", "utf-8")
    with pytest.raises(ValueError, match="No usable"):
        status(definition)
    (hardware / "verify.py").write_text("def main():\n    return 0", "utf-8")
    assert status(definition)["entry"] == "verify.main --phase readonly"
    report = audit["inventory"](["missing.adapter"])
    assert not report["passed"] and not report["hardware_tested"]
    assert set(report["errors"]) == {"missing.adapter"}


def test_review_defaults_are_unique_and_scoped_to_checkout():
    directory = runpy.run_path(str(ROOT / "scripts/review_paths.py"))["review_directory"]
    first, second = directory("spectrum"), directory("spectrum")
    assert first != second
    with pytest.raises(ValueError):
        directory("../design")
    assert first.is_relative_to(ROOT / ".temp/reviews") and second.is_relative_to(ROOT / ".temp/reviews")
    for script in (ROOT / "scripts").glob("review_*.py"):
        assert "design/reviews/" not in script.read_text("utf-8")
