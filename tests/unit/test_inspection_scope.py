"""A previous observation cannot impose current driver or route requirements."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from lab_control.application.static_addresses import STATIC_ADDRESSES_KEY, StaticAddress
from lab_control.deployment import windows
from lab_control.deployment.environment import inspect_environment
from lab_control.deployment.inspection_scope import (
    apply_scope,
    cli_scope,
    merge_configurations,
    runtime_configurations,
)
from lab_control.domain.connections import ConnectionConfig


def serial(port, state="stale", **extra):
    return dict(
        id=port,
        adapterId="duoheyi.dh8318",
        discoveryState=state,
        config=dict(resource=port, adapter="duoheyi.dh8318", transport="serial"),
        **extra,
    )


def test_configured_static_pinned_and_automatic_routes_survive_historical_filter(tmp_path):
    records = [
        serial("COM8"),
        serial("COM9"),
        serial("COM10", "online"),
        serial("COM11"),
        serial("COM12", serialBindingExplicit=True),
        serial("COM13", primaryResourceExplicit=True),
        serial("COM14", "conflict"),
        serial("COM15", "online", identityConflict=True),
    ]
    extra = StaticAddress("test", "192.0.2.3")
    pinned = {"COM11": "duoheyi.dh8318", "COM14": "duoheyi.dh8318"}
    (tmp_path / "config").mkdir()
    (tmp_path / "config/record-on-connect.json").write_text(json.dumps(pinned), encoding="utf-8-sig")
    data = tmp_path / "data-test"
    database = tmp_path / "inventory.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE inventory(id TEXT PRIMARY KEY,document TEXT)")
        db.execute("CREATE TABLE workspace(id TEXT PRIMARY KEY,document TEXT)")
        db.executemany("INSERT INTO inventory VALUES(?,?)", [(r["id"], json.dumps(r)) for r in records])
        db.execute("INSERT INTO workspace VALUES(?,?)", (STATIC_ADDRESSES_KEY, json.dumps([extra.as_dict()])))
        db.execute("INSERT INTO workspace VALUES(?,?)", ("data_storage/root", json.dumps(str(data))))
        db.commit()
    before = database.read_bytes()
    runtime = SimpleNamespace(
        configurations=(),
        inventory=SimpleNamespace(all=lambda: records),
        static_addresses=SimpleNamespace(entries=lambda: (extra,)),
        record_on_connect=pinned,
    )
    configs, dest, sources = cli_scope(tmp_path, None, config_only=False, data_root=None)
    assert configs == runtime_configurations(runtime)
    assert dest == data
    assert [c.resource for c in configs] == [extra.resource, "COM10", "COM11", "COM12", "COM13"]
    assert sources["history_excluded"] == 2 and sources["identity_conflicts"] == 2
    assert sources["auto_record_conflicts"] == 1
    report = apply_scope({"state": "complete", "items": []}, sources)
    assert report["items"][0]["id"] == "inventory-scope" and report["items"][0]["state"] == "unknown"
    assert cli_scope(tmp_path, None, config_only=True, data_root=None)[:2] == ((), data)
    assert before == database.read_bytes()


def test_explicit_config_has_precedence_and_bad_inventory_is_reported():
    explicit = ConnectionConfig("COM8", "duoheyi.dh8318", "serial")
    sources = {}
    assert merge_configurations([explicit], [serial("COM8"), {"id": "bad"}], sources=sources) == (explicit,)
    assert sources["invalid_inventory_rows"] == 1
    assert apply_scope({"state": "cancelled", "items": []}, sources)["items"] == []


def test_single_recheck_can_resolve_driver_by_current_port_without_saving_identity(tmp_path, monkeypatch):
    queries = []

    def inspect(cancel, *, sections):
        queries.append(set(sections))
        return {
            "drivers": [
                dict(
                    PortName="COM11",
                    DeviceID=r"USB\VID_067B&PID_2303\fixture",
                    IsSigned=True,
                    DriverVersion="3.8.31.0",
                    ConfigManagerErrorCode=0,
                )
            ]
        }

    monkeypatch.setattr(windows, "inspect_windows", inspect)
    monkeypatch.setattr(windows, "driver_packages", lambda _names: {})
    cfg = ConnectionConfig("COM11", "duoheyi.dh8318", "serial")
    report = inspect_environment(
        tmp_path, (cfg,), scope="selected", selected_components=("serial-interface",)
    )
    assert queries == [{"drivers"}]
    assert {i["id"]: i["state"] for i in report["items"]} == {"serial-interface": "ok", "keithley-usb": "ok"}
    assert not report["hardware_accessed"] and not report["settings_changed"] and not cfg.usb_instance_id
