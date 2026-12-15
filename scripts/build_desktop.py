"""Build online/offline desktop bundles with unchanged release gates; never install drivers."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verified_packages(lock: dict, roots, *, environment: dict[str, str] | None = None) -> list[dict]:
    """Check the applicable installed closure before recording any release versions.

    The build group supplies the version marker parser used by this check.
    """
    from packaging.markers import Marker, default_environment
    from packaging.utils import canonicalize_name

    target = {**default_environment(), **(environment or {}), "extra": ""}
    packages: dict[str, list[dict]] = {}
    for package in lock["package"]:
        packages.setdefault(canonicalize_name(package["name"]), []).append(package)
    verified: dict[str, dict] = {}

    def visit(reference: dict) -> None:
        if reference.get("marker") and not Marker(reference["marker"]).evaluate(target):
            return
        name = canonicalize_name(reference["name"])
        candidates = [
            package
            for package in packages.get(name, [])
            if (not reference.get("version") or package["version"] == reference["version"])
            and (not reference.get("source") or package.get("source") == reference["source"])
            and (
                not package.get("resolution-markers")
                or any(Marker(marker).evaluate(target) for marker in package["resolution-markers"])
            )
        ]
        if len(candidates) != 1:
            raise ValueError(f"Expected one applicable locked package for {name}, found {len(candidates)}")
        package = candidates[0]
        if name in verified:
            if verified[name]["version"] != package["version"]:
                raise ValueError(f"Conflicting locked versions for {name}")
            return
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ValueError(f"Locked dependency is not installed: {name}") from exc
        if installed != package["version"]:
            raise ValueError(f"{name} installed {installed}, lock requires {package['version']}")
        verified[name] = {"name": name, "version": installed}
        for dependency in package.get("dependencies", []):
            visit(dependency)

    for name in roots:
        visit({"name": name})
    return [verified[name] for name in sorted(verified)]


def build_environment() -> dict[str, str]:
    environment = dict(os.environ)
    windows = Path(environment.get("WINDIR", r"C:\Windows"))
    environment["PATH"] = os.pathsep.join(
        map(
            str,
            (
                Path(sys.executable).parent,
                Path(sys.base_prefix),
                windows / "System32",
                windows,
                windows / "System32/WindowsPowerShell/v1.0",
            ),
        )
    )
    for key in ("PYTHONPATH", "PYTHONHOME", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        environment.pop(key, None)
    return environment


def stage_offline_packages(target: Path, components, caches=None) -> dict:
    """Stage only the selected runtime materials, never development wheels."""
    from lab_control.deployment.materials import prepare_components

    report = prepare_components(
        components, cache=target / "maintenance/packages", caches=caches, download=False
    )
    if not report["passed"]:
        raise ValueError("Offline materials incomplete: " + json.dumps(report, ensure_ascii=False))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--release", action="store_true")
    channel.add_argument("--prerelease", action="store_true", help="Online application only, no drivers")
    parser.add_argument("--distribution", choices=("online", "offline"), default="online")
    parser.add_argument("--cache", type=Path, action="append")
    parser.add_argument("--component", action="append", default=[])
    parser.add_argument("--model", action="append", default=[])
    parser.add_argument("--output", type=Path, help="New output directory; existing builds are preserved")
    args = parser.parse_args()
    if args.prerelease and (args.distribution != "online" or args.cache or args.component or args.model):
        parser.error("Prereleases cannot include offline materials, caches or component selections")
    output = (args.output or ROOT / "dist" / args.distribution).resolve()
    if (output / "LabControl").exists():
        parser.error("Output already exists; use --output with a new directory to preserve this build")
    from check_deployment import check

    from lab_control.deployment.catalog import default_components, load_manifest, model_components
    from lab_control.storage.provenance import source_sha256

    manifest = load_manifest()
    explicit = list(dict.fromkeys([*args.component, *model_components(args.model)]))
    components = explicit or default_components(manifest)
    deployment_check = check(
        ROOT,
        release=args.release or args.prerelease,
        caches=args.cache,
        distribution=args.distribution,
        selected=components if args.distribution == "offline" else (),
    )
    print(json.dumps(deployment_check, ensure_ascii=False, indent=2))
    if deployment_check["errors"] or (not deployment_check["passed"] and not args.prerelease):
        return 1
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    if args.distribution == "offline":
        from lab_control.deployment.materials import component_closure, verify_component

        checks = [
            verify_component(c, tuple(args.cache) if args.cache else None)
            for c in component_closure(components)
        ]
        missing = [c for c in checks if c["state"] != "verified"]
        if missing:
            raise ValueError("Offline materials incomplete: " + json.dumps(missing, ensure_ascii=False))
    packages = verified_packages(lock, manifest["python_roots"])
    build_packages = verified_packages(
        lock, ("pyinstaller", "pyinstaller-hooks-contrib", "packaging", "pefile")
    )
    destination = ROOT / "build" / args.distribution / "deployment"
    destination.mkdir(parents=True, exist_ok=True)
    from lab_control.deployment.software_update import VERSION

    project_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    if VERSION != project_version:
        raise ValueError(f"Installed LabControl {VERSION} differs from the requested build {project_version}")
    report = {
        "schema_version": 1,
        "software_version": VERSION,
        "kind": "release_manifest",
        "source_sha256": source_sha256(ROOT / "src/lab_control"),
        "release_ready": args.release,
        "prerelease": args.prerelease,
        "deployment_check": deployment_check,
        "distribution": args.distribution,
        "selected_components": components if args.distribution == "offline" else explicit,
        "python": sys.version,
        "target": "windows-x64",
        "components": manifest["components"],
        "packages": packages,
        "build_packages": build_packages,
        "build_tools": {
            name: importlib.metadata.version(name) for name in ("pyinstaller", "pyinstaller-hooks-contrib")
        },
        "uv_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        "components_sha256": hashlib.sha256((ROOT / "deployment/components.json").read_bytes()).hexdigest(),
        "offline_packages_manifest_sha256": hashlib.sha256(
            (ROOT / "deployment/packages/manifest.json").read_bytes()
        ).hexdigest(),
    }
    (destination / "release-manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--clean",
            "--distpath",
            str(output),
            "--workpath",
            str(ROOT / "build" / args.distribution / "pyinstaller"),
            str(ROOT / "deployment/labcontrol.spec"),
        ],
        cwd=ROOT,
        env={
            **build_environment(),
            "PYTHONPATH": str(ROOT / "src"),
            "LABCONTROL_BUILD_MANIFEST": str(destination / "release-manifest.json"),
        },
        check=True,
    )
    target = output / "LabControl"
    if report["source_sha256"] != source_sha256(ROOT / "src/lab_control"):
        raise RuntimeError("Source files changed during packaging. Discard this build and run it again.")
    if args.distribution == "offline":
        stage_offline_packages(target, components, tuple(args.cache) if args.cache else None)
    maintenance = target / "maintenance"
    maintenance.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "deployment/components.json", maintenance / "components.json")
    for name in (
        "maintenance-common.ps1",
        "repair_53100a_driver.ps1",
        "ensure_vc_runtime.ps1",
        "launch-kplusk-config.ps1",
    ):
        shutil.copy2(ROOT / "scripts" / name, maintenance / name)
    print(
        json.dumps(
            {
                "bundle": str(target),
                "distribution": args.distribution,
                "bytes": sum(p.stat().st_size for p in target.rglob("*") if p.is_file()),
                "release_ready": args.release,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
