"""Read-only dependency diagnostics. Loading a DLL never opens an instrument."""

from __future__ import annotations

import importlib.metadata
import os
import struct
from pathlib import Path
from typing import Any

from lab_control.application.config import ConnectionConfig
from lab_control.transport.sdk import VendorLibrary

SDK_LIBRARIES = {
    "kinesis": ("Thorlabs.MotionControl.KCube.DCServo.dll", ("TLI_BuildDeviceList", "CC_Open", "CC_Close")),
    "pico": ("ps6000a.dll", ("ps6000aOpenUnit", "ps6000aCloseUnit", "ps6000aEnumerateUnits")),
    "tlpmx": ("TLPMX_64.dll", ("TLPMX_init", "TLPMX_close", "TLPMX_findRsrc")),
    "pm100d": ("PM100D_64.dll", ("PM100D_init", "PM100D_close")),
}


def sdk_candidates(kind: str) -> tuple[Path, ...]:
    filename = SDK_LIBRARIES[kind][0]
    roots = [
        Path(os.environ.get(key, default))
        for key, default in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        )
    ]
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / filename
    result = [system] if system.is_file() else []
    folders = (
        ("Thorlabs/Kinesis",)
        if kind == "kinesis"
        else ("Pico Technology/SDK",)
        if kind == "pico"
        else (
            "Thorlabs/PowerMeters",
            "Thorlabs/Optical Power Monitor",
            "IVI Foundation/VISA/Win64",
            "IVI Foundation/IVI/Bin",
        )
    )
    for root in roots:
        for folder in folders:
            if (root / folder).is_dir():
                result.extend((root / folder).rglob(filename))
    return tuple(sorted(set(result)))


def pe_bits(path: Path) -> int:
    with path.open("rb") as file:
        if file.read(2) != b"MZ":
            raise ValueError("Not a Windows PE library")
        file.seek(0x3C)
        offset = struct.unpack("<I", file.read(4))[0]
        file.seek(offset)
        if file.read(4) != b"PE\0\0":
            raise ValueError("Invalid PE header")
        machine = struct.unpack("<H", file.read(2))[0]
    return {0x8664: 64, 0x14C: 32}.get(machine, 0)


def find_sdk(kind: str) -> str:
    for path in sdk_candidates(kind):
        try:
            if pe_bits(path) == struct.calcsize("P") * 8:
                return str(path)
        except (ValueError, OSError, struct.error):
            continue
    return ""


def dependency_diagnostics(
    configs: tuple[ConnectionConfig, ...], *, sdk_kinds: tuple[str, ...] | None = None
) -> dict[str, Any]:
    packages = {}
    for name in () if sdk_kinds is not None else ("PySide6", "PyVISA", "pyserial", "numpy", "pyqtgraph"):
        try:
            packages[name] = {"state": "installed", "version": importlib.metadata.version(name)}
        except importlib.metadata.PackageNotFoundError:
            packages[name] = {"state": "missing"}
    libraries: dict[str, Any] = {}
    for kind, (_, symbols) in SDK_LIBRARIES.items():
        if sdk_kinds is not None and kind not in sdk_kinds:
            continue
        routes = [config for config in configs if config.transport == kind]
        automatic = not routes or any(not config.sdk_path for config in routes)
        default = find_sdk(kind) if automatic else ""
        explicit = {c.sdk_path for c in routes if c.sdk_path}
        paths = explicit.copy()
        if default:
            paths.add(default)
        elif automatic:
            # Keep diagnostics for wrong-bitness or corrupt default candidates,
            # without allowing a sibling's explicit path to become the default.
            paths.update(str(path) for path in sdk_candidates(kind))
        checks = []
        for value in sorted(paths):
            check: dict[str, Any] = {"path": value, "state": "missing", "hardware_accepted": False}
            library = None
            try:
                check["bits"] = pe_bits(Path(value))
                if check["bits"] != struct.calcsize("P") * 8:
                    raise ValueError("DLL bitness does not match Python")
                library = VendorLibrary(value)
                for symbol in symbols:
                    if not hasattr(library.library, symbol):
                        raise ValueError("Missing SDK symbol: " + symbol)
                check.update(state="loadable", symbols=list(symbols))
            except Exception as exc:
                check.update(state="error" if Path(value).exists() else "missing", error=str(exc))
            finally:
                if library:
                    library.close()
            checks.append(check)
        by_path = {entry["path"]: entry for entry in checks}
        route_results = []
        for config in routes or (None,):
            path = (config.sdk_path if config else "") or default
            if path:
                entry = by_path[path]
            else:
                entry = next(
                    (e for e in checks if e["path"] not in explicit),
                    {"state": "missing", "error": "未找到自动查找的 x64 DLL"},
                )
            route_results.append(
                {
                    "resource": config.resource if config else "",
                    "automatic": not (config and config.sdk_path),
                    **entry,
                }
            )
        states = {r["state"] for r in route_results}
        libraries[kind] = {
            "state": "error" if "error" in states else "missing" if "missing" in states else "loadable",
            "libraries": checks,
            "routes": route_results,
        }
    return {
        "packages": packages,
        "sdk": libraries,
        "note": "Dependency availability only; no instrument was opened or accepted.",
    }
