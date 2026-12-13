"""Check shipped device modules outside the source tree, without opening hardware."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

SMOKE = r"""
import importlib
import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

import ctypes
import pyvisa

os.environ["QT_QPA_PLATFORM"] = "offscreen"

def forbidden(*args, **kwargs):
    raise AssertionError("Metadata inspection attempted hardware access")

pyvisa.ResourceManager = forbidden
socket.create_connection = forbidden
# PyQtGraph imports Windows console bindings via ctypes. Prime only the
# third-party UI stack before blocking DLL loads and adding the isolated wheel.
import PySide6.QtWidgets
import pyqtgraph
ctypes.CDLL = forbidden
ctypes.WinDLL = forbidden
root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
import lab_control
from lab_control.application.config import ConnectionConfig
from lab_control.domain.instruments import Unsupported
from lab_control.instruments import registry
from lab_control.transport.base import MockTransport

assert Path(lab_control.__file__).resolve().is_relative_to(root)
registry.transport_for = forbidden
assert "lab_control.ui" not in sys.modules, "Registry import loaded the desktop UI"
# A physical uninstall must leave both entry points importable in a fresh process.
# Import classes only: no QApplication, runtime, connection, or discovery.
from lab_control.application.controls import data_sources
from lab_control.cli.main import main
from lab_control.ui.real_window import RealWindow
assert callable(main) and callable(RealWindow)
for definition in registry.DEVICE_DEFINITIONS.values():
    workspace = "lab_control.instruments.devices." + definition.root.name + ".workspace"
    assert workspace not in sys.modules, "Eagerly imported " + workspace
    if (definition.root / "workspace.py").is_file():
        importlib.import_module(workspace)
    config = ConnectionConfig("metadata://test", definition.adapter_id)
    assert registry.describe(config).operations
    data_sources(config)
    transport = MockTransport([])
    if definition.adapter_type is not None:
        assert type(registry.build_scpi_adapter(config, transport)) is definition.adapter_type
    assert not transport.history
    for file in ("README.md", "hardware/README.md", "hardware/records.py", "tests/fixtures/control.json", "tests/fixtures/capabilities-before.json"):
        assert (definition.root / file).is_file(), file
    hardware = "lab_control.instruments.devices." + definition.root.name + ".hardware"
    if importlib.util.find_spec(hardware + ".readonly") is not None:
        importlib.import_module(hardware + ".readonly")
    elif importlib.util.find_spec(hardware + ".preflight") is not None:
        assert callable(definition.readonly_probe), definition.adapter_id
        assert callable(importlib.import_module(hardware + ".preflight").preflight)
    else:
        # Some packages expose the registered read-only check from hardware.verify.
        assert callable(definition.readonly_check), definition.adapter_id
        assert callable(importlib.import_module(hardware + ".verify").verify_readonly)
    records = importlib.import_module("lab_control.instruments.devices." + definition.root.name + ".hardware.records")
    from lab_control.storage.hardware_records import validate
    summary = records.summarize({"stages": {"physical_output": "not_tested"}})
    assert summary["adapter_id"] == definition.adapter_id
    assert not summary["identity_verified"] and not validate(summary)
    if (definition.root / "hardware/validate_usb.py").exists():
        verification = importlib.import_module("lab_control.instruments.devices." + definition.root.name + ".hardware.validate_usb")
        evidence = verification.capture_sources(root / "evidence")
        assert evidence["source_sha256"]
        assert evidence["project_head"].startswith("Installed package")
removed = sys.argv[2]
if removed:
    assert removed not in registry.DEVICE_DEFINITIONS
    assert removed not in registry.PROFILES and removed not in registry.SDK_ADAPTERS
    try:
        registry.create_adapter(ConnectionConfig("USB::UNAVAILABLE", removed), None)
    except Unsupported:
        pass
    else:
        raise AssertionError("Removed adapter was accepted")
print(json.dumps({"modules": {key: d.root.name for key, d in registry.DEVICE_DEFINITIONS.items()}, "removed": removed, "isolated_import": True}))
"""


def smoke(root: Path, removed: str = "") -> dict:
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", SMOKE, str(root), removed],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if completed.returncode:
        raise RuntimeError(f"Isolated import failed (removed={removed!r}):\n{completed.stderr}")
    return json.loads(completed.stdout)


def check_contents(archive: zipfile.ZipFile, src: Path) -> None:
    """Catch removed modules, stale assets and incomplete source distributions before import."""
    contents = [
        name for name in archive.namelist() if name.startswith("lab_control/") and not name.endswith("/")
    ]
    if len(contents) != len(set(contents)):
        raise ValueError("Duplicate wheel paths")
    for name in contents:
        source = (src / name).resolve()
        if not source.is_relative_to((src / "lab_control").resolve()) or not source.is_file():
            raise ValueError(f"Unexpected wheel file: {name}")
        if archive.read(name) != source.read_bytes():
            raise ValueError(f"Wheel file differs from source: {name}")
    expected = {file.relative_to(src).as_posix() for file in (src / "lab_control").rglob("*.py")}
    if missing := expected.difference(contents):
        raise ValueError(f"Missing wheel modules: {sorted(missing)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    scratch = Path(__file__).resolve().parents[1] / ".temp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="device-wheel-", dir=scratch) as temporary:
        root = Path(temporary).resolve()
        with zipfile.ZipFile(args.wheel) as archive:
            check_contents(archive, Path(__file__).resolve().parents[1] / "src")
            for name in archive.namelist():
                if not (root / name).resolve().is_relative_to(root):
                    raise ValueError("Unsafe wheel member")
            archive.extractall(root)
        baseline = smoke(root)
        print(json.dumps(baseline))
        catalog = root / "lab_control/instruments/devices/catalog.py"
        source = catalog.read_text(encoding="utf-8")
        for adapter_id in baseline["modules"]:
            # The explicit catalog is the sole source for module paths.
            package_root = root / "lab_control/instruments/devices"
            match = package_root / baseline["modules"][adapter_id]
            module = "lab_control.instruments.devices." + match.name
            catalog.write_text(source.replace(f'    "{module}",\n', ""), encoding="utf-8")
            assert f'"{module}"' not in catalog.read_text(encoding="utf-8")
            parked = root / (match.name + "-unregistered")
            assert match.resolve().is_relative_to(root) and parked.resolve().is_relative_to(root)
            shutil.move(str(match), str(parked))
            try:
                result = smoke(root, adapter_id)
                assert len(result["modules"]) == len(baseline["modules"]) - 1
                print(json.dumps(result))
            finally:
                shutil.move(str(parked), str(match))
                catalog.write_text(source, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
