"""Offline coverage for the component-to-endpoint evidence used by environment checks."""

import hashlib
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from lab_control.application import environment as sdk
from lab_control.application import network_setup
from lab_control.application.config import ConnectionConfig
from lab_control.deployment import environment, materials, windows
from lab_control.deployment.catalog import load_manifest, required_components
from lab_control.deployment.file_components import inspect_files_usb
from lab_control.instruments.common import windows_usb


def forbidden(*_args, **_kwargs):
    pytest.fail("Unexpected system query, SDK load or material preparation")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(windows, "powershell", forbidden)
    monkeypatch.setattr(windows, "driver_packages", forbidden)
    monkeypatch.setattr(windows, "inspect_vc_runtime", forbidden)
    monkeypatch.setattr(sdk, "VendorLibrary", forbidden)
    monkeypatch.setattr(sdk, "sdk_candidates", forbidden)
    monkeypatch.setattr(windows_usb, "enumerate_usb", forbidden)
    monkeypatch.setattr(network_setup, "inspect_network", forbidden)
    monkeypatch.setattr(materials, "prepare_components", forbidden)
    monkeypatch.setattr(environment, "payload_status", forbidden)


def items(report):
    return {row["id"]: row for row in report["items"]}


def test_vc_recheck_has_no_other_probes(tmp_path, monkeypatch):
    monkeypatch.setattr(windows, "inspect_windows", forbidden)
    monkeypatch.setattr(environment, "_storage", forbidden)
    monkeypatch.setattr(environment, "_inspect_python", forbidden)
    monkeypatch.setattr(windows, "inspect_vc_runtime", lambda: {"vc_runtime": {"Installed": 0}})
    configs = (ConnectionConfig("USB", "thorlabs.pm100d", "tlpmx"),)
    report = environment.inspect_environment(
        tmp_path, configs, scope="selected", selected_components=("msvc-runtime",)
    )
    assert report["inspection_complete"] and report["state"] == "complete"
    assert list(items(report)) == ["msvc-runtime"]
    assert items(report)["msvc-runtime"]["state"] == "missing"


def test_older_vc_gives_maintenance_guidance_without_installing(tmp_path, monkeypatch):
    monkeypatch.setattr(windows, "inspect_windows", forbidden)
    monkeypatch.setattr(
        windows, "inspect_vc_runtime", lambda: {"vc_runtime": {"Installed": 1, "Version": "v14.50.35719.00"}}
    )
    report = environment.inspect_environment(
        tmp_path, scope="selected", selected_components=("msvc-runtime",)
    )
    row = items(report)["msvc-runtime"]
    assert row["state"] == "incompatible"
    assert "维护" in row["action"] and "自动连接" in row["action"]
    assert "勾选" not in row["action"] and not report["settings_changed"]


def test_quick_reports_actual_data_destination_without_loading_drivers(tmp_path, monkeypatch):
    monkeypatch.setattr(windows, "inspect_windows", forbidden)
    monkeypatch.setattr(environment, "_inspect_python", forbidden)
    monkeypatch.setattr(
        windows, "inspect_vc_runtime", lambda: {"vc_runtime": {"Installed": 1, "Version": "15.0"}}
    )
    configs = (ConnectionConfig("USB", "thorlabs.pm100d", "tlpmx"),)
    path = tmp_path / "unmounted"
    report = environment.inspect_environment(tmp_path, configs, data_root=path, lan=True, scope="quick")
    by_id = items(report)
    assert by_id["storage"]["state"] == "missing" and str(path) in by_id["storage"]["reason"]
    assert by_id["inventory-storage"]["state"] == "ok"
    assert by_id["thorlabs-opm"]["deferred"] and by_id["network"]["deferred"] and by_id["rs-visa"]["deferred"]
    assert not path.exists() and "pico-sdk" not in by_id
    assert {row["id"] for row in report["repair_plan"]["actions"]} == {"storage"}
    default = tmp_path / "data"
    fresh = environment.inspect_environment(tmp_path, data_root=default, scope="quick")
    assert items(fresh)["storage"]["state"] == "ok" and not default.exists()
    assert "首次记录" in items(fresh)["storage"]["reason"]


def test_failure_and_cancellation_keep_partial_results(tmp_path, monkeypatch):
    cancel = threading.Event()
    report = environment.inspect_environment(
        tmp_path, scope="quick", cancel=cancel, progress=lambda _: cancel.set()
    )
    assert report["state"] == "cancelled" and not report["inspection_complete"]
    assert report["items"][0]["id"] == "platform"
    monkeypatch.setattr(
        environment, "load_manifest", lambda: (_ for _ in ()).throw(ValueError("bad fixture"))
    )
    failed = environment.inspect_environment(
        tmp_path, scope="selected", selected_components=("msvc-runtime",)
    )
    assert failed["state"] == "error" and not failed["repair_plan"]["inspection_complete"]
    assert items(failed)["manifest"]["state"] == "error" and "bad fixture" in failed["error"]


@pytest.mark.parametrize("reverse", [True, False])
def test_sdk_automatic_route_never_borrows_explicit_path(tmp_path, monkeypatch, reverse):
    path = str(tmp_path / "local.dll")
    calls = []

    def vendor(value):
        calls.append(value)
        exports = dict.fromkeys(sdk.SDK_LIBRARIES["tlpmx"][1])
        return SimpleNamespace(library=SimpleNamespace(**exports), close=lambda: None)

    monkeypatch.setattr(sdk, "sdk_candidates", lambda _: ())
    monkeypatch.setattr(sdk, "pe_bits", lambda _: 64)
    monkeypatch.setattr(sdk, "VendorLibrary", vendor)
    configs = (
        ConnectionConfig("manual", "thorlabs.pm100d", "tlpmx", sdk_path=path),
        ConnectionConfig("automatic", "thorlabs.pm100d2", "tlpmx"),
    )
    result = environment.inspect_environment(
        tmp_path,
        configs[::-1] if reverse else configs,
        scope="selected",
        selected_components=("thorlabs-opm",),
    )
    row = items(result)["thorlabs-opm"]
    assert row["state"] == "missing" and "automatic" in row["reason"] and "manual" in row["reason"]
    assert row["registered_models"] == ["thorlabs.pm100d", "thorlabs.pm100d2"]
    assert row["problem_models"] == ["thorlabs.pm100d2"]
    assert calls == [path]


def test_usb_instances_and_explicit_paths_are_independent(tmp_path, monkeypatch):
    from lab_control.instruments.devices.microchip_53100a.server import find_server

    exe = tmp_path / "tserve64.exe"
    exe.write_bytes(b"test")
    detection = {
        "executables": [str(exe)],
        "files": [{"name": exe.name, "sha256": hashlib.sha256(b"test").hexdigest()}],
        "usb_vendor": "16D0",
        "usb_product": "05B8",
    }
    first = ConnectionConfig(
        "USBPNP::first", "microchip.53100a", "tserve", usb_instance_id="id1", server_path=str(exe)
    )
    second = replace(first, resource="USBPNP::second", usb_instance_id="id2")
    rows = [{"PNPDeviceID": "id1", "ConfigManagerErrorCode": 0}]
    monkeypatch.setattr(windows_usb, "enumerate_usb", lambda *_: rows)
    status, reason = inspect_files_usb(detection, (first, second), resolve_executable=find_server)
    assert status == "unknown" and "id2" in reason and "id1" in reason
    rows.append({"PNPDeviceID": "id2", "ConfigManagerErrorCode": 0})
    assert inspect_files_usb(detection, (first, second), resolve_executable=find_server)[0] == "ok"
    bad = replace(second, server_path=str(tmp_path / "absent" / "tserve64.exe"))
    assert inspect_files_usb(detection, (first, bad), resolve_executable=find_server)[0] != "ok"
    external = ConnectionConfig(
        "tcp://example.invalid:1299", "microchip.53100a", "tserve", identity_confirmed=True
    )
    assert "tserve" not in required_components((external,))
    assert "tserve" in required_components((external, first))
    assert inspect_files_usb(detection, (external,), resolve_executable=forbidden)[0] == "not_required"


def test_serial_requires_matching_chip_and_every_instance(tmp_path, monkeypatch):
    first = ConnectionConfig("COM3", "itech.it6322", "serial", usb_instance_id=r"VID_10C4&PID_EA60\first")
    second = replace(first, resource="COM4", usb_instance_id=r"VID_10C4&PID_EA60\second")
    drivers = []
    monkeypatch.setattr(windows, "inspect_windows", lambda cancel, sections: {"drivers": drivers})
    monkeypatch.setattr(
        windows,
        "driver_packages",
        lambda names: {"ch341ser.inf": ["4.0.2026.02"]} if "ch341ser.inf" in names else {},
    )

    def check():
        return environment.inspect_environment(
            tmp_path, (first, second), scope="selected", selected_components=("silabs-cp210x", "wch-ch34x")
        )

    report = check()
    assert items(report)["silabs-cp210x"]["state"] == items(report)["serial-interface"]["state"] == "missing"
    assert items(report)["wch-ch34x"]["state"] == "unknown"
    assert "serial-interface" in {row["id"] for row in report["repair_plan"]["actions"]}
    for config in (first, second):
        drivers.append(
            {"DeviceID": "USB\\" + config.usb_instance_id, "IsSigned": True, "DriverVersion": "11.5.0.417"}
        )
        assert items(check())["serial-interface"]["state"] == ("ok" if config is second else "unknown")
    drivers[-1]["ConfigManagerErrorCode"] = 39
    assert items(check())["serial-interface"]["state"] != "ok"


@pytest.mark.parametrize("family", ["serial-interface", "gpib-interface"])
def test_unresolved_family_requests_no_other_drivers(tmp_path, monkeypatch, family):
    monkeypatch.setattr(windows, "inspect_windows", forbidden)
    report = environment.inspect_environment(tmp_path, scope="selected", selected_components=(family,))
    assert list(items(report)) == [family]
    assert items(report)[family]["state"] == "unknown"
    assert [item["id"] for item in report["repair_plan"]["actions"]] == [family]


def test_family_resolves_only_registered_or_explicit_drivers(tmp_path, monkeypatch):
    configs = (
        ConnectionConfig("COM1", "itech.it6322", "serial", usb_instance_id=r"VID_10C4&PID_EA60\A"),
        ConnectionConfig("COM2", "itech.it6322", "serial", usb_instance_id=r"VID_1A86&PID_7523\B"),
    )
    monkeypatch.setattr(windows, "inspect_windows", lambda cancel, sections: {"drivers": []})
    monkeypatch.setattr(windows, "driver_packages", lambda names: {})

    def check(*choices):
        return items(
            environment.inspect_environment(tmp_path, configs, scope="selected", selected_components=choices)
        )

    inferred = check("serial-interface")
    assert set(inferred) == {"serial-interface", "silabs-cp210x", "wch-ch34x"}
    assert inferred["serial-interface"]["state"] == "missing"
    assert set(check("serial-interface", "wch-ch34x")) == {"serial-interface", "wch-ch34x"}
    assert set(check("silabs-cp210x")) == {"serial-interface", "silabs-cp210x"}


def test_mixed_serial_group_keeps_unidentified_controller_visible(tmp_path, monkeypatch):
    good = ConnectionConfig("COM3", "itech.it6322", "serial", usb_instance_id=r"VID_10C4&PID_EA60\A")
    failing = ConnectionConfig("COM4", "joinwit.jw8105", "serial", usb_instance_id=r"VID_1A86&PID_7523\B")
    unknown = ConnectionConfig("COM5", "duoheyi.dh8318", "serial")
    managed = ConnectionConfig("ASRL6::INSTR", "gwinstek.gpd4303s")
    ports = {
        "drivers": [
            {"DeviceID": "USB\\" + good.usb_instance_id, "IsSigned": True, "DriverVersion": "11.5.0.417"}
        ]
    }
    monkeypatch.setattr(windows, "inspect_windows", lambda cancel, sections: ports)
    monkeypatch.setattr(windows, "driver_packages", lambda names: {})

    def check(configs, selected="serial-interface"):
        return items(
            environment.inspect_environment(
                tmp_path, configs, scope="selected", selected_components=(selected,)
            )
        )

    result = check((good, failing, unknown, managed))
    assert set(result) == {"serial-interface", "silabs-cp210x", "wch-ch34x"}
    assert result["silabs-cp210x"]["registered_models"] == [good.adapter]
    assert result["wch-ch34x"]["registered_models"] == [failing.adapter]
    group = result["serial-interface"]
    assert group["problem_models"] == sorted([failing.adapter, unknown.adapter])
    assert not group["covered_by"]
    assert group["reason"].startswith("COM4") and "ASRL6" not in group["reason"]
    assert len(group["observations"]) == 3 and group["observations"][-1]["state"] == "ok"
    result = check((good, failing))
    assert result["serial-interface"]["covered_by"] == ["wch-ch34x"]
    part = check((good, failing), "silabs-cp210x")["serial-interface"]
    assert part["partial_group"] and part["state"] == "ok"
    assert part["observations"][0]["resource"] == "COM3"
    combined = windows.summarize_interface(
        part["observations"] + result["serial-interface"]["observations"][:1]
    )
    assert combined["problem_models"] == [failing.adapter]
    assert combined["covered_by"] == ["wch-ch34x"]
    unrelated = check((good,), "wch-ch34x")["serial-interface"]
    assert unrelated["partial_group"] and unrelated["state"] == "unknown" and unrelated["deferred"]


def test_gpib_software_must_match_selected_controller(tmp_path, monkeypatch):
    config = ConnectionConfig("GPIB0::22::INSTR", "keysight.3458a", usb_instance_id="selected")
    row = {"DeviceID": "unrelated", "DeviceName": "Keysight USB GPIB", "DriverVersion": "1", "IsSigned": True}
    evidence = {
        "products": [{"DisplayName": "Keysight IO Libraries Suite", "DisplayVersion": "21.4.204"}],
        "drivers": [row],
    }

    def inspect(cancel, sections):
        assert sections == {"products", "drivers"}
        return evidence

    monkeypatch.setattr(windows, "inspect_windows", inspect)

    def group():
        report = environment.inspect_environment(
            tmp_path, (config,), scope="selected", selected_components=("keysight-iolibs",)
        )
        return items(report)["gpib-interface"]["state"]

    assert group() == "unknown"
    row.update(DeviceID="selected", DeviceName="NI GPIB-USB")
    assert group() == "unknown"
    row.update(DeviceName="Keysight USB GPIB")
    assert group() == "ok"
    inferred = environment.inspect_environment(
        tmp_path, (config,), scope="selected", selected_components=("gpib-interface",)
    )
    assert set(items(inferred)) == {"gpib-interface", "keysight-iolibs"}
    assert items(inferred)["gpib-interface"]["state"] == "ok"
    evidence["drivers"].clear()
    assert group() == "unknown"


def test_static_network_and_optional_vendor_client(tmp_path, monkeypatch):
    configs = (
        ConnectionConfig("tcp://192.0.2.5:5025", "rs.sma100b", "tcp", source_address="192.0.2.3"),
        ConnectionConfig("moku://example.invalid", "liquid.moku_pro", "moku"),
    )
    assert required_components(configs) == {"msvc-runtime"}
    adapters = [
        {"up": True, "ethernet": True, "name": "office", "addresses": [{"ip": "198.51.100.2", "prefix": 24}]}
    ]
    routes = environment._network_routes(configs)
    assert environment._network_status({"adapters": adapters}, routes)[0] == "missing"
    adapters.append(
        {"up": True, "ethernet": True, "name": "lab", "addresses": [{"ip": "192.0.2.3", "prefix": 24}]}
    )
    state, reason = environment._network_status({"adapters": adapters}, routes)
    assert state == "unknown" and "lab" in reason and "未进行网络通信" in reason
    monkeypatch.setattr(windows, "inspect_vc_runtime", lambda: {})
    report = environment.inspect_environment(tmp_path, configs, lan=False, scope="quick")
    assert items(report)["network"]["deferred"] and "liquid-moku-desktop" not in items(report)


def test_cli_model_requires_controller_choice_before_preparation(monkeypatch):
    args = SimpleNamespace(
        component_action="prepare", model=["itech.it6322"], component=[], cache=None, offline=True
    )
    report = materials.components_cli(args)
    assert not report["passed"] and set(report["choose_driver"]) == {"gpib-interface", "serial-interface"}
    args.component = ["silabs-cp210x"]
    monkeypatch.setattr(
        materials, "prepare_components", lambda ids, **kw: {c["id"] for c in materials.component_closure(ids)}
    )
    assert materials.components_cli(args) == {"rs-visa", "silabs-cp210x"}


def test_newer_product_preserved(monkeypatch):
    from pyvisa.ctwrapper.highlevel import IVIVisaLibrary

    monkeypatch.setattr(IVIVisaLibrary, "get_library_paths", lambda: ())
    visa = next(c for c in load_manifest()["components"] if c["id"] == "rs-visa")
    status, reason = windows.inspect_product(
        visa, {"products": [{"DisplayName": "R&S VISA", "DisplayVersion": "8.0.0"}]}
    )
    assert status == "unknown" and "已装版本较新" in reason and "8.0.0" in reason and "7.2.6" in reason
