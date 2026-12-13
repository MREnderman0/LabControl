import json
import runpy
import shutil
from pathlib import Path

import pytest

from lab_control.application.config import ConnectionConfig
from lab_control.application.runtime import ApplicationRuntime
from lab_control.cli.main import main
from lab_control.domain.instruments import Unsupported
from lab_control.instruments import registry
from lab_control.ui.real_window import RealWindow, category_for


def test_desktop_and_cli_cold_import_without_optional_panels(tmp_path):
    """Dropping registry entries alone leaves existing modules in sys.modules."""
    root = Path(__file__).resolve().parents[2]
    removed = ("microchip.53100a", "rs.fspn26", "pico.6404e")
    packages = [registry.DEVICE_DEFINITIONS[key].root.name for key in removed]
    isolated = tmp_path / "lab_control"
    shutil.copytree(
        root / "src/lab_control",
        isolated,
        ignore=shutil.ignore_patterns("__pycache__", *packages),
    )
    catalog = isolated / "instruments/devices/catalog.py"
    source = catalog.read_text(encoding="utf-8")
    for package in packages:
        assert not (catalog.parent / package).exists()
        source = source.replace(f'    "lab_control.instruments.devices.{package}",\n', "")
    catalog.write_text(source, encoding="utf-8")
    smoke = runpy.run_path(str(root / "scripts/check_device_wheel.py"))["smoke"]
    result = smoke(tmp_path, removed[0])
    assert set(result["modules"]) == set(registry.DEVICE_DEFINITIONS) - set(removed)


@pytest.mark.parametrize("removed", tuple(registry.DEVICE_DEFINITIONS))
def test_removed_package_keeps_old_inventory_cli_scan_and_ui_usable(
    qtbot, tmp_path, monkeypatch, capsys, removed
):
    monkeypatch.delitem(registry.DEVICE_DEFINITIONS, removed)
    monkeypatch.delitem(registry.PROFILES, removed, raising=False)
    monkeypatch.delitem(registry.SDK_ADAPTERS, removed, raising=False)
    assert main(["models"]) == 0
    catalog = json.loads(capsys.readouterr().out)
    models = set(catalog["models"]) | set(catalog["sdk"])
    remaining = next(key for key in registry.DEVICE_DEFINITIONS if key != removed)
    assert removed not in models and remaining in models
    configs = (
        ConnectionConfig("mock://removed", removed, "mock"),
        ConnectionConfig("mock://remaining", remaining, "mock"),
    )
    runtime = ApplicationRuntime(configs, root=tmp_path, hardware=False)
    window = None
    try:
        old, other = [runtime.add(config) for config in configs]
        with pytest.raises(Unsupported):
            runtime.connect(old).result()
        runtime.connect(other).result()
        scan = runtime.discovery.scan().result()
        assert scan["state"] == "complete"
        records = {record["id"]: record for record in runtime.inventory.all()}
        assert old in records and category_for(records[old]) == "unknown"
        category = registry.describe(configs[1]).category
        # The approved cards group several instrument categories into shared pools.
        card_category = {
            "accelerometer": "measurement_analyzers",
            "optical_spectrometer": "optical_power_meter",
            "multimeter": "measurement_analyzers",
            "frequency_counter": "measurement_analyzers",
            "network_analyzer": "measurement_analyzers",
            "phase_noise_analyzer": "measurement_analyzers",
            "electronic_load": "load_drivers",
            "pump_driver": "load_drivers",
            "output_switch": "load_drivers",
        }.get(category, category)
        assert category_for(records[other]) == card_category
        window = RealWindow(runtime)
        qtbot.addWidget(window)
        window.show()
        window.navigate("设备管理", category, other)
        qtbot.waitUntil(lambda: not window.controller.jobs)
        assert other in window.controller.records and old in window.controller.records
    finally:
        if window:
            window.timer.stop()
            window.controller.close()
            window.closing = True
            window.bridge.worker.shutdown()
        runtime.close()
