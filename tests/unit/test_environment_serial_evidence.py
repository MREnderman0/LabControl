"""Inspect installed serial drivers without treating a port number as a persistent identity."""

from dataclasses import replace

import pytest

from lab_control.deployment import windows
from lab_control.deployment.catalog import load_manifest, serial_drivers
from lab_control.domain.connections import ConnectionConfig

GT = r"VID_067B&PID_23A3\fixture-gt"
TA = r"VID_067B&PID_2303\fixture-ta"


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(windows, "driver_packages", lambda _names: {})
    monkeypatch.setattr(windows, "powershell", lambda *_a, **_kw: pytest.fail("unexpected Windows query"))
    return {c["id"]: c for c in load_manifest()["components"]}


def driver(instance=TA, port="COM11", version="3.8.31.0", **updates):
    row = dict(
        DeviceID="USB\\" + instance,
        PortName=port,
        DriverVersion=version,
        IsSigned=True,
        ConfigManagerErrorCode=0,
    )
    return {**row, **updates}


@pytest.mark.parametrize("pid", ["23", "23A", "23A30", "23A4", "23XX"])
def test_only_exact_chip_ids_select_a_driver(catalog, pid):
    cfg = ConnectionConfig("COM10", "joinwit.jw8105", "serial", usb_instance_id=GT.replace("23A3", pid))
    assert not serial_drivers(cfg, catalog)
    assert not windows.serial_driver_for(cfg, {"drivers": [driver(GT, "COM10", "5.2.12.0")]}, catalog)


@pytest.mark.parametrize("port", ["COM11", "ASRL11::INSTR"])
def test_current_port_driver_and_register_are_distinct(catalog, port):
    cfg = ConnectionConfig(port, "duoheyi.dh8318", "serial")
    gt = ConnectionConfig("COM10", "joinwit.jw8105", "serial", usb_instance_id=GT)
    evidence = {"drivers": [driver(), driver(GT, "COM10", "5.2.12.0")]}
    assert serial_drivers(gt, catalog) == ["keithley-usb"]
    assert not serial_drivers(cfg, catalog)
    assert windows.serial_driver_for(cfg, evidence, catalog) == "keithley-usb"
    details = {}
    component = catalog["keithley-usb"]
    state, reason = windows.inspect_serial(component, evidence, [cfg, gt], details=details)
    assert state == "ok" and "3.8.31.0" in reason and "5.2.12.0" in reason
    members = {
        "keithley-usb": dict(title=component["name"], state=state, reason=reason, required=True, **details)
    }
    group = {}
    state, reason = windows.inspect_interface_group(
        catalog["serial-interface"], members, evidence, [cfg, gt], catalog, details=group
    )
    assert state == "ok" and "仅核对端口" in reason
    assert group["observations"][0]["usb_instance_id"] == cfg.usb_instance_id == ""
    assert group["observations"][1]["usb_instance_id"] == GT


@pytest.mark.parametrize(
    "row",
    [
        driver(IsSigned=False),
        driver(ConfigManagerErrorCode=39),
        driver(ConfigManagerErrorCode=None),
        driver(version="3.8.31.1"),
        driver(instance=GT),
        driver(instance=r"VID_10C4&PID_EA60\other"),
        driver(port="COM12"),
    ],
)
def test_unverified_binding_is_not_accepted(catalog, row):
    config = ConnectionConfig("COM11", "duoheyi.dh8318", "serial")
    status, _ = windows.inspect_serial(catalog["keithley-usb"], {"drivers": [row]}, [config])
    assert status == "unknown"


def test_ambiguous_ports_and_reassigned_instances_cannot_mask_failures(catalog):
    config = ConnectionConfig("COM11", "duoheyi.dh8318", "serial")
    rows = {"drivers": [driver(), driver(GT, "COM11", "5.2.12.0")]}
    assert not windows.serial_driver_for(config, rows, catalog)
    component = catalog["keithley-usb"]
    explicit = replace(config, usb_instance_id=TA)
    for c in [config, explicit]:
        assert windows.inspect_serial(component, rows, [c])[0] == "unknown"
    rows = {"drivers": [driver(port="COM7"), driver(GT, "COM11", "5.2.12.0")]}
    assert windows.inspect_serial(component, rows, [explicit])[0] == "unknown"
    # Neither order may overwrite the old port's failure with another port's success.
    current = replace(explicit, resource="COM7")
    for order in [(current, explicit), (explicit, current)]:
        assert windows.inspect_serial(component, rows, order)[0] == "unknown"


def test_serial_family_recheck_uses_only_the_assigned_controller(catalog, monkeypatch, tmp_path):
    from lab_control.deployment.environment import inspect_environment

    calls = []

    def inspect(cancel, sections):
        calls.append(sections)
        return {"drivers": [driver()]}

    monkeypatch.setattr(windows, "inspect_windows", inspect)
    config = ConnectionConfig("COM11", "duoheyi.dh8318", "serial")
    result = inspect_environment(
        tmp_path, (config,), scope="selected", selected_components=("serial-interface",)
    )
    assert calls == [{"drivers"}]
    assert {r["id"]: r["state"] for r in result["items"]} == {"keithley-usb": "ok", "serial-interface": "ok"}
    assert not result["repair_plan"]["actions"]
