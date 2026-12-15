"""Display policy and per-component reconciliation for the environment panel."""

from __future__ import annotations

import copy
from datetime import datetime

from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout

from lab_control.deployment.environment import plan_repair
from lab_control.ui.kit import Card, Pill, button, label

LABELS = {
    "ok": "正常",
    "missing": "缺失",
    "incompatible": "不兼容",
    "unknown": "待核实",
    "not_required": "未使用",
    "error": "检查失败",
}
MATERIALS = {
    "verified": "已校验 SHA256",
    "missing": "没有缓存",
    "invalid": "校验失败",
    "unknown": "待核实",
    "not_applicable": "—",
    "not_checked": "未检查",
}
SCOPE = {"quick": "快速检查", "full": "完整诊断", "selected": "局部复查"}


def local_time(item):
    stamp = item.get("checked_at") or item.get("timestamp")
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return ""


def needs_action(item):
    return (
        item.get("required", True)
        and item["state"] not in {"ok", "not_required"}
        and not item.get("deferred")
    )


def attention(items):
    active = {i["id"] for i in items if needs_action(i)}
    # Keep the group in the report. Only collapse a repeat when every interface
    # problem already has its own visible driver action.
    return sorted(
        (
            i
            for i in items
            if i["id"] in active and not (i.get("covered_by") and active.issuperset(i["covered_by"]))
        ),
        key=lambda i: (
            i["id"] not in ("manifest", "storage", "inventory-storage"),
            i["state"] == "unknown",
        ),
    )


def merge_inspections(before: dict, update: dict) -> dict:
    """Keep individual observation times. A partial check cannot clear an unrelated failure."""
    result = copy.deepcopy(update)
    result.setdefault("items", [])
    result.setdefault("scope", "selected")
    for item in result["items"]:
        item.setdefault("checked_at", result.get("timestamp"))
    if result["scope"] == "selected" and before.get("items"):
        rows = {i["id"]: copy.deepcopy(i) for i in before["items"]}
        reasons = set(result.get("selected_components", ()))
        seen = {row["id"] for row in result["items"]}
        for item in result["items"]:
            old = rows.get(item["id"], {})
            if item.get("partial_group") and old.get("observations"):
                from lab_control.deployment.windows import summarize_interface

                previous = [
                    {"checked_at": old.get("checked_at"), **record}
                    for record in old["observations"]
                    if record["component"] and record["component"] not in seen
                ]
                if previous:
                    item.update(summarize_interface([*item["observations"], *previous]))
                    item.update(includes_previous=True, deferred=False)
            if old.get("required") and item["id"] not in reasons:
                item["required"] = True
            rows[item["id"]] = item
        # A missing selected row must not inherit a previously green result.
        for key in (reasons - seen) & rows.keys():
            rows[key].update(state="error", reason="未取得本次复查结果，旧结论已失效", stale=True)
        scope = before.get("scope", "full")
        # Keep an interrupted full check incomplete. A failed local recheck can be
        # repaired by retrying that same scope without running another full check.
        baseline = before.get("base_state", before.get("state", "complete"))
        if scope == "selected":
            baseline = "complete"
        partial = result.get("state") != "complete" or bool(reasons - seen)
        source = dict(before)
        source.pop("error", None)
        source.pop("observations", None)
        source.update(
            result,
            items=list(rows.values()),
            scope=scope,
            last_scope="selected",
            base_state=baseline,
            base_timestamp=before.get("base_timestamp", before.get("timestamp")),
        )
        if "data_root" in before and "storage" in rows:
            source["data_root"] = before["data_root"]
        failed = any(i["state"] == "error" and i.get("required", True) for i in rows.values())
        if partial or failed or baseline != "complete":
            source["inspection_complete"] = False
            if not partial:
                source["state"] = baseline if baseline != "complete" else "error"
            elif source.get("state") != "cancelled":
                source["state"] = "error"
            source.setdefault("error", before.get("error") or "检查未覆盖全部项目，请重新检查")
        else:
            source["inspection_complete"] = True
        result = source
    result["repair_plan"] = plan_repair(result)
    return result


def model_text(item):
    from lab_control.instruments.registry import DEVICE_DEFINITIONS

    models = item.get("registered_models", ())
    if needs_action(item):
        models = item.get("problem_models", models)
    return "、".join(
        dict.fromkeys(
            DEVICE_DEFINITIONS[key].documentation.title if key in DEVICE_DEFINITIONS else key
            for key in models
        )
    )


def description(item):
    models = model_text(item)
    if item["id"] == "storage" and item["state"] in {"missing", "error"}:
        return "采集保存位置不可用，请恢复目录或更换保存位置。库存和日志单独检查。"
    if item["id"] == "msvc-runtime" and item["state"] == "incompatible":
        return str(item["reason"]) + "。不阻塞扫描和自动连接，请在维护时更新。"
    if item["id"] == "manifest":
        return "组件清单不可用，暂时无法判断驱动状态。请检查程序文件后重试。"
    reason = " ".join(str(item["reason"]).split())
    if item.get("observations") and item["id"] in {"serial-interface", "gpib-interface"}:
        problems = [r for r in item["observations"] if r["state"] not in {"not_required", "ok"}]
        pending = [r["resource"] for r in problems if not r["component"]]
        if pending:
            return (
                "、".join(pending[:3])
                + (" 等接口" if len(pending) > 3 else "")
                + " 尚未确认控制器与驱动的绑定。请按实际接口核对。"
            )
    if models:
        name = {"serial-interface": "串口转接器", "gpib-interface": "GPIB 控制器"}.get(
            item["id"], item["title"]
        )
        reason = f"{name} · {reason}"
    return reason if len(reason) <= 115 else reason[:114] + "…"


class ResultCard(Card):
    """One work item or a group of verified conditions, with an explicit next step."""

    def __init__(self, name, detail, state, kind, action="", *, primary=False):
        super().__init__(padding=(12, 10, 12, 10))
        line = QHBoxLayout()
        line.setSpacing(12)
        line.addWidget(Pill(state, kind, dot=True))
        content = QVBoxLayout()
        content.setSpacing(3)
        for text, role in ((name, "heading"), (detail, "muted")):
            if text:
                part = label(text, role)
                part.setWordWrap(True)
                part.setMinimumWidth(0)
                content.addWidget(part)
        line.addLayout(content, 1)
        self.action = button(action, "primary" if primary else "")
        if action:
            line.addWidget(self.action)
        else:
            self.action.hide()
        self.body.addLayout(line)
