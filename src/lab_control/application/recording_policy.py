"""Versioned, asset-bound desktop recording plans. No executable workstation plugins."""

import json
from dataclasses import replace

from lab_control.instruments.registry import DEVICE_DEFINITIONS


def install_policies(runtime):
    """Bind only opted-in assets. Registration is scoped to the exclusive hardware runtime."""
    runtime.auto_record_policies = {}
    runtime.original_definitions = {}
    if not runtime.hardware:
        return
    path = runtime.repository.root / "config" / "recording-policies.json"
    if not path.is_file():
        return
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        plans = document["devices"]
        if document["version"] != 1 or not isinstance(plans, dict):
            raise ValueError("自动记录策略版本或格式无效")
        overrides = {}
        for key, fields in plans.items():
            adapter = runtime.record_on_connect.get(key)
            if not adapter:
                continue  # Removing an opt-in must not leave an automatic bridge route.
            record = runtime.inventory.records.get(key, {})
            definition = DEVICE_DEFINITIONS.get(adapter)
            if (
                not isinstance(fields, dict)
                or record.get("adapterId") != adapter
                or record.get("identityConflict")
                or not definition
                or not definition.auto_record_plan
                or not fields.get("plan")
            ):
                raise ValueError("资产、型号或自动记录策略不匹配")
            if "usb_instance_id" in fields:
                bridge = fields["usb_instance_id"]
                if (
                    not isinstance(bridge, str)
                    or not bridge
                    or adapter in overrides
                    or bridge.upper() != str(record["config"].get("usb_instance_id")).upper()
                ):
                    raise ValueError("自动记录的 USB 转接器与登记信息不符")
                overrides[adapter] = replace(
                    definition, serial_autoconnect="usb_bridge", bound_usb_instance=bridge
                )
            runtime.auto_record_policies[key] = fields
        for adapter, definition in overrides.items():
            runtime.original_definitions[adapter] = DEVICE_DEFINITIONS[adapter]
            DEVICE_DEFINITIONS[adapter] = definition
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        runtime.auto_record_policies.clear()
        runtime.record_on_connect = {}
        runtime.repository.audit_sink.try_record("record_on_connect_config_error", error=str(exc))


def release_policies(runtime):
    for adapter, definition in getattr(runtime, "original_definitions", {}).items():
        DEVICE_DEFINITIONS[adapter] = definition
    runtime.original_definitions = {}
