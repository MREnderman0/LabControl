"""Bind a release-only installer to the exact checked local bundle and offline evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from check_deployment import check

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("_internal/lab_control/deployment/release-manifest.json")


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def bundle_digest(bundle: Path) -> str:
    """Cover all shipped files, including DLLs, maintenance scripts and configuration."""
    digest = hashlib.sha256()
    for path in sorted(bundle.rglob("*")):
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Linked entry in release bundle: {path}")
        if path.is_file():
            digest.update(path.relative_to(bundle).as_posix().encode("utf-8") + b"\0")
            digest.update(bytes.fromhex(sha256(path)))
    return digest.hexdigest()


def release_evidence(bundle: Path, smoke_report: Path, version: str) -> dict:
    from lab_control.storage.provenance import source_sha256

    manifest = json.loads((bundle / MANIFEST).read_text("utf-8"))
    distribution = manifest.get("distribution")
    if (
        manifest.get("kind") != "release_manifest"
        or manifest.get("release_ready") is not True
        or manifest.get("software_version") != version
        or manifest.get("target") != "windows-x64"
        or distribution not in ("online", "offline")
    ):
        raise ValueError("Expected a matching Windows release bundle built with --release")
    if manifest.get("source_sha256") != source_sha256(ROOT / "src/lab_control"):
        raise ValueError("Release sources changed since the build")
    for field, source in (
        ("uv_lock_sha256", "uv.lock"),
        ("components_sha256", "deployment/components.json"),
        ("offline_packages_manifest_sha256", "deployment/packages/manifest.json"),
    ):
        if manifest.get(field) != sha256(ROOT / source):
            raise ValueError(f"Release inventory changed: {source}")
    if sha256(bundle / MANIFEST.parent / "components.json") != manifest["components_sha256"]:
        raise ValueError("Frozen component inventory differs from the checked inventory")
    if sha256(bundle / "maintenance/components.json") != manifest["components_sha256"]:
        raise ValueError("Maintenance component inventory differs from the checked inventory")
    selected = manifest.get("selected_components") if distribution == "offline" else []
    if distribution == "offline" and (not isinstance(selected, list) or not selected):
        raise ValueError("Offline release has no selected components")
    strict = check(
        ROOT,
        release=True,
        distribution=distribution,
        selected=selected,
        caches=(bundle / "maintenance/packages",),
    )
    if strict["passed"] is not True or manifest.get("deployment_check") != strict:
        raise ValueError("Strict deployment check failed or changed since the build")
    smoke = json.loads(smoke_report.read_text("utf-8"))
    fingerprint = bundle_digest(bundle)
    if (
        smoke.get("software_version") != version
        or smoke.get("hardware_accessed") is not False
        or any(
            smoke.get(flag) is not True
            for flag in (
                "passed",
                "frozen",
                "isolated_bundle",
                "path_sanitized",
                "runtime_imports",
                "connector_without_arguments_requires_connection",
                "corrupt_worker_preserved_input",
            )
        )
        or smoke.get("exe_sha256") != sha256(bundle / "LabControl.exe")
        or smoke.get("bundle_sha256") != fingerprint
    ):
        raise ValueError("Frozen smoke report does not match this complete bundle")
    return {
        "schema_version": 1,
        "channel": "release",
        "software_version": version,
        "bundle_sha256": fingerprint,
        "release_manifest_sha256": sha256(bundle / MANIFEST),
        "smoke_sha256": sha256(smoke_report),
    }


def verify_installer(installer: Path, bundle: Path, smoke_report: Path, version: str) -> str:
    expected = release_evidence(bundle, smoke_report, version)
    digest = sha256(installer)
    evidence = json.loads(installer.with_suffix(".release.json").read_text("utf-8"))
    if evidence != {**expected, "installer_sha256": digest}:
        raise ValueError("Installer does not match the release build evidence")
    return digest
