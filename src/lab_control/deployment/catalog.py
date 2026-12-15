"""Declarative component inventory. Never executes installation instructions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def manifest_path() -> Path:
    for path in (
        Path(__file__).with_name("components.json"),
        Path(__file__).resolve().parents[3] / "deployment/components.json",
        Path(sys.prefix) / "lab_control_deployment/components.json",
    ):
        if path.is_file():
            return path
    raise FileNotFoundError("Deployment component inventory is missing")


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    value = json.loads((path or manifest_path()).read_text(encoding="utf-8-sig"))
    if value.get("schema_version") != 1 or not isinstance(value.get("components"), list):
        raise ValueError("Unsupported component inventory")
    errors = validate_manifest(value)
    if errors:
        raise ValueError("; ".join(errors))
    return value


def validate_manifest(value: dict) -> list[str]:
    errors = []
    seen = set()
    required = {
        "id",
        "name",
        "purpose",
        "transports",
        "adapters",
        "sdk",
        "vendor",
        "version",
        "architecture",
        "systems",
        "source_page",
        "url",
        "filename",
        "sha256",
        "signature",
        "redistribution",
        "detection",
        "installation",
        "recovery",
        "validation",
    }
    for item in value.get("components", []):
        key = item.get("id", "<missing>")
        if required - item.keys():
            errors.append(f"{key}: missing fields {sorted(required - item.keys())}")
        if not re.fullmatch(r"[a-z][a-z0-9-]+", key) or key in seen:
            errors.append(f"{key}: invalid or duplicate ID")
        seen.add(key)
        if item.get("scope") not in {"common", "model"}:
            errors.append(f"{key}: common/model scope required")
        filename = item.get("filename")
        if filename and (Path(filename).name != filename or re.search(r"[\\/:]", filename)):
            errors.append(f"{key}: filename must be a cache basename")
        cache_subdirectory = item.get("cache_subdirectory", "")
        if cache_subdirectory:
            relative = Path(cache_subdirectory)
            if relative.is_absolute() or ".." in relative.parts:
                errors.append(f"{key}: cache_subdirectory must stay inside the offline cache")
        digest = item.get("sha256")
        if digest and not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            errors.append(f"{key}: invalid SHA256")
        if item.get("architecture") != "x64":
            errors.append(f"{key}: target architecture must be x64")
        for field in ("signature", "redistribution", "detection", "installation", "validation"):
            if not isinstance(item.get(field), dict):
                errors.append(f"{key}: {field} must be an object")
        from lab_control.deployment.materials import safe_relative, sources

        try:
            for source in sources(item):
                if not str(source.get("url", "")).startswith("https://"):
                    errors.append(f"{key}: HTTPS download source required")
            paths = set()
            for member in item.get("archive_members", []):
                safe_relative(member["member"])
                safe_relative(member["path"])
                if (
                    member["path"].casefold() in paths
                    or not isinstance(member["size"], int)
                    or member["size"] < 0
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", member["sha256"])
                ):
                    errors.append(f"{key}: invalid archive mapping")
                paths.add(member["path"].casefold())
            entry = item.get("installer_entry")
            if entry:
                safe_relative(entry)
                if not entry.lower().endswith(".exe"):
                    errors.append(f"{key}: installer must be an EXE")
                if entry != filename and entry not in [m["path"] for m in item.get("archive_members", [])]:
                    errors.append(f"{key}: installer is not a verified payload member")
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"{key}: {exc}")
    scopes = {item["id"]: item.get("scope") for item in value.get("components", [])}
    for item in value.get("components", []):
        dependencies = [*item.get("dependencies", []), *item.get("members", [])]
        if item.get("scope") == "common" and any(scopes.get(dep) == "model" for dep in dependencies):
            errors.append(item["id"] + ": common selection includes a model component")
        if item.get("filename") and not (item.get("installer_entry") or item.get("manual_steps")):
            errors.append(item["id"] + ": verified installer or manual instructions required")
        if any(dep not in seen or dep == item["id"] for dep in dependencies):
            errors.append(item["id"] + ": invalid dependency")
    return errors


def cache_directories() -> tuple[Path, ...]:
    folders = [
        user_cache(),
        Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "TF-LabControl/maintenance/packages",
        Path(os.environ.get("PROGRAMDATA", Path.home())) / "LabControl/maintenance/packages",
        Path(os.environ.get("PROGRAMDATA", Path.home())) / "TF-LabControl/maintenance/packages",
    ]
    if not getattr(sys, "frozen", False):
        # Legacy caches remain readable after payloads leave version control.
        folders.append(Path(__file__).resolve().parents[3] / "deployment/packages")
        folders.append(Path(__file__).resolve().parents[3] / "deployment/packages/installers")
        folders.append(Path(__file__).resolve().parents[3] / ".tools/installers")
    else:
        frozen_packages = Path(sys.executable).parent / "maintenance/packages"
        folders.append(frozen_packages)
        folders.append(frozen_packages / "installers")
    return tuple(folders)


def user_cache() -> Path:
    # Maintenance must never create the second inventory root on legacy workstations.
    # Keep explicit data-root overrides independent of the per-user installation cache.
    if os.name == "nt" and "LOCALAPPDATA" in os.environ:
        from lab_control.storage.runtime import default_home

        return default_home() / "maintenance/packages"
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "LabControl/maintenance/packages"


def payload_status(component: dict, caches: tuple[Path, ...], cancel=None) -> dict:
    filename, digest = component["filename"], component["sha256"]
    if not filename or not digest:
        return {"state": "unknown", "reason": "安装材料尚未登记完整"}
    failures = []
    # Legacy project caches put installers one directory below the cache root.
    folders = tuple(dict.fromkeys(p for folder in caches for p in (folder, folder / "installers")))
    for folder in folders:
        relative_folder = component.get("cache_subdirectory", "")
        path = folder / relative_folder / filename if relative_folder else folder / filename
        if not path.is_file():
            continue
        try:
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                while block := stream.read(1024 * 1024):
                    if cancel and cancel.is_set():
                        return {"state": "cancelled", "reason": "检查已取消"}
                    sha.update(block)
            if sha.hexdigest().lower() == digest.lower():
                return {"state": "verified", "path": str(path), "sha256": sha.hexdigest()}
            failures.append(str(path))
        except OSError as exc:
            failures.append(str(exc))
    return {
        "state": "invalid" if failures else "missing",
        "reason": "; ".join(failures) or "未找到离线安装材料",
    }


def release_issues(component: dict, caches: tuple[Path, ...], *, distribution: str = "offline") -> list[str]:
    issues = []
    for field in ("version", "source_page", "url", "filename", "sha256"):
        if not component[field]:
            issues.append(f"{field} pending")
    for field in ("redistribution", "installation", "validation"):
        if component[field].get("state") != "verified" or not component[field].get("evidence"):
            issues.append(f"{field} not verified")
    install = component["installation"]
    if not isinstance(install.get("arguments"), list) or not install.get("success_codes"):
        issues.append("installation arguments/exit codes pending")
    if not isinstance(install.get("reboot_codes"), list):
        issues.append("reboot exit codes pending")
    if component["detection"].get("kind") == "pending":
        issues.append("installed-component detection pending")
    signature = component["signature"]
    if signature.get("policy") not in {"authenticode", "official-sha256"} or not signature.get("publisher"):
        issues.append("signature policy/publisher pending")
    if distribution == "online":
        if not component.get("size"):
            issues.append("download size pending")
        return issues
    payload = payload_status(component, caches)
    if payload["state"] != "verified":
        issues.append("offline payload " + payload["state"])
    else:
        from lab_control.deployment.materials import verify_component

        verified = verify_component(component, caches)
        if verified["state"] != "verified":
            issues.append(
                "payload/signature verification failed: " + verified.get("error", verified["state"])
            )
    return issues


def default_components(manifest: dict) -> list[str]:
    return [c["id"] for c in manifest["components"] if c["scope"] == "common" and not c.get("members")]


def recommended_components(manifest: dict, configs) -> tuple[set[str], set[str]]:
    """Suggest specific material, never every alternative in a driver group."""
    needed = required_components(configs, manifest=manifest)
    common = set(default_components(manifest))
    selected = {"msvc-runtime"}
    if not configs:
        selected.add("rs-visa")
    for component in manifest["components"]:
        key = component["id"]
        if key in needed and key in common and component.get("size") and component.get("sha256"):
            selected.add(key)
    return selected, needed


def model_components(models) -> list[str]:
    from lab_control.instruments.devices.catalog import load_definitions

    definitions = load_definitions()
    keys: list[str] = []
    for model in models:
        if model not in definitions:
            raise ValueError("未知型号：" + model)
        keys.extend(definitions[model].deployment_components)
    return list(dict.fromkeys(keys))


def serial_drivers(config, components: dict) -> list[str]:
    """Only a complete, unambiguous VID/PID can choose a specific serial driver."""
    return drivers_for_instance(config.usb_instance_id, components)


def drivers_for_instance(instance: str, components: dict) -> list[str]:
    hardware_id = serial_hardware_id(instance)
    if not hardware_id:
        return []
    return [
        key
        for key in components.get("serial-interface", {}).get("members", ())
        if hardware_id in components[key]["detection"].get("hardware_ids", ())
    ]


def serial_hardware_id(instance: str) -> str:
    """Do not infer a controller from a prefix or a VID/PID in the serial-number field."""
    identity = re.match(r"^(?:USB[\\/])?(VID_[0-9A-F]{4}&PID_[0-9A-F]{4})(?=[\\&/]|$)", instance.upper())
    return identity[1] if identity else ""


def required_components(
    configs, *, lan: bool = False, dhcp: bool = False, manifest=None, routes: dict | None = None
) -> set[str]:
    """Optionally retain each concrete dependency's active endpoints for inspection."""
    from lab_control.instruments.devices.catalog import load_definitions

    definitions = load_definitions()
    manifest = manifest or load_manifest()
    by_id = {c["id"]: c for c in manifest["components"]}
    required = {"msvc-runtime"}
    if lan:
        required.add("rs-visa")
    if dhcp:
        required.add("tftpd64")
    for config in configs:
        if config.transport == "mock":
            continue
        definition = definitions.get(config.adapter)
        declared = definition.deployment_components if definition else ()
        matched = set()
        for key, component in by_id.items():
            if component.get("members"):
                continue
            transports = component["transports"]
            if not (
                config.transport in transports
                or config.adapter in component["adapters"]
                or (key in declared and not transports)
            ):
                continue
            if (
                definition
                and definition.component_required
                and not definition.component_required(config, key)
            ):
                continue
            matched.add(key)
        if config.resource.upper().startswith("GPIB"):
            matched.add("gpib-interface")
        if (config.transport == "serial" or config.resource.upper().startswith("ASRL")) and not (
            definition is not None and definition.serial_driver_managed
        ):
            matched.add("serial-interface")
            matches = serial_drivers(config, by_id)
            if len(matches) == 1:
                matched.add(matches[0])
        required.update(matched)
        if routes is not None:
            for key in matched:
                routes.setdefault(key, []).append(config)
    return required
