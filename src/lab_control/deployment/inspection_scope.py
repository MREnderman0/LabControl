"""Use the same device routes in desktop and command-line environment checks."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from lab_control.application.config import ConnectionConfig, load_config
from lab_control.application.static_addresses import STATIC_ADDRESSES_KEY, StaticAddressStore
from lab_control.discovery.serial_routes import empty_onboard_record
from lab_control.domain.instruments import ValidationError


def _include_record(record, automatic, sources):
    """Historical observations cannot turn a previously used interface into a requirement."""
    if empty_onboard_record(record):
        return False
    state = record.get("discoveryState")
    is_auto = record.get("id") in automatic
    if state == "conflict" or record.get("identityConflict"):
        sources["identity_conflicts"] += 1
        if is_auto:
            sources["auto_record_conflicts"] += 1
        return False
    if is_auto or record.get("primaryResourceExplicit") or record.get("serialBindingExplicit"):
        return True
    if state == "stale" or (
        state == "unknown" and not record.get("adapterId") and not record.get("config", {}).get("adapter")
    ):
        sources["history_excluded"] += 1
        return False
    return True


def merge_configurations(
    configs, records, *, static=(), automatic=(), sources=None
) -> tuple[ConnectionConfig, ...]:
    sources = {} if sources is None else sources
    sources.update(configured=len(configs), history_excluded=0, identity_conflicts=0, auto_record_conflicts=0)
    sources.setdefault("invalid_inventory_rows", 0)
    merged = list(configs)
    for entry in static:
        address = entry.config()
        if address not in merged:
            merged.append(address)
    sources["static_addresses"] = len(static)
    sources["static_added"] = len(merged) - len(configs)
    before = len(merged)
    for record in records:
        try:
            if not _include_record(record, automatic, sources):
                continue
            values = dict(record["config"])
            for key in ("aliases", "options"):
                values[key] = tuple(values.get(key, ()))
            config = ConnectionConfig(**values)
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            sources["invalid_inventory_rows"] += 1
            continue
        if config not in merged:
            merged.append(config)
    sources["inventory_added"] = len(merged) - before
    return tuple(merged)


def runtime_configurations(runtime, *, sources=None) -> tuple[ConnectionConfig, ...]:
    addresses = getattr(runtime, "static_addresses", None)
    return merge_configurations(
        runtime.configurations,
        runtime.inventory.all(),
        static=addresses.entries() if addresses is not None else (),
        automatic=getattr(runtime, "record_on_connect", {}) or {},
        sources=sources,
    )


def apply_scope(report, sources):
    """Surface exclusions without treating stale ports as missing hardware."""
    from lab_control.deployment.environment import plan_repair

    report["sources"] = sources
    issues = []
    if sources.get("invalid_inventory_rows"):
        issues.append(f"有 {sources['invalid_inventory_rows']} 条库存配置无法读取")
    if sources.get("auto_record_conflicts"):
        issues.append(
            f"有 {sources['auto_record_conflicts']} 台自动记录设备身份冲突，未将冲突地址作为连接依据"
        )
    if issues and report.get("state") == "complete":
        report.setdefault("items", []).append(
            dict(
                id="inventory-scope",
                title="设备登记与自动记录",
                state="unknown",
                required=True,
                reason="。".join(issues),
                action="请先核对设备登记、型号与序列号，再重新检查。",
                affected=[],
                checked_at=report.get("timestamp"),
            )
        )
        report["repair_plan"] = plan_repair(report)
    return report


def _workspace(home: Path, *, inventory: bool, storage: bool) -> tuple[list[dict], Path | None, int, tuple]:
    """Read a consistent snapshot. Opening a Repository would create tables and audit logs."""
    database = home / "inventory.sqlite3"
    if not database.is_file() or not (inventory or storage):
        return [], None, 0, ()
    records = []
    custom = None
    invalid = 0
    static: tuple = ()
    with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if inventory and "inventory" in tables:
            for key, raw in db.execute("SELECT id, document FROM inventory"):
                try:
                    record = json.loads(raw)
                    if not isinstance(record, dict) or not key or record.get("id") != key:
                        raise ValueError("库存编号不符")
                    if not isinstance(record.get("config"), dict):
                        raise ValueError("库存设备配置无效")
                    records.append(record)
                except (TypeError, ValueError, RecursionError):
                    invalid += 1
        if inventory and "workspace" in tables:
            row = db.execute("SELECT document FROM workspace WHERE id=?", (STATIC_ADDRESSES_KEY,)).fetchone()
            if row:
                static = StaticAddressStore.parse_entries(json.loads(row[0]))
        if storage and "workspace" in tables:
            row = db.execute("SELECT document FROM workspace WHERE id='data_storage/root'").fetchone()
            if row and (value := json.loads(row[0])):
                custom = Path(value)
    return records, custom, invalid, static


def cli_scope(
    home: Path, config: Path | None, *, config_only: bool, data_root: Path | None
) -> tuple[tuple[ConnectionConfig, ...], Path, dict]:
    path = config or home / "config/devices.toml"
    startup = load_config(path) if config or path.exists() else ()
    records, custom, invalid, static = _workspace(home, inventory=not config_only, storage=data_root is None)
    automatic = {}
    if not config_only:
        path_auto = home / "config/record-on-connect.json"
        try:
            automatic = json.loads(path_auto.read_text(encoding="utf-8-sig"))
            if not isinstance(automatic, dict):
                raise ValueError("自动记录配置格式无效")
        except FileNotFoundError:
            pass
    destination = (data_root or custom or home / "data").expanduser().absolute()
    sources = {
        "config": str(path) if startup else None,
        "configured": len(startup),
        "include_inventory": not config_only,
        "invalid_inventory_rows": invalid,
        "data_root": str(destination),
        "data_root_source": "argument" if data_root else "workspace" if custom else "default",
    }
    merged = merge_configurations(startup, records, static=static, automatic=automatic, sources=sources)
    return merged, destination, sources
