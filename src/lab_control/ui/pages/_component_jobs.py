"""Selected-component jobs. Workers receive immutable selections and never access Qt widgets."""

from __future__ import annotations

import inspect

from lab_control.deployment.materials import preparation_needed


def inspect_selected(inspector, root, data_root, configs, ids, cancel):
    options = dict(scope="selected", selected_components=ids, data_root=data_root, cancel=cancel)
    try:
        # Some injected inspectors predate scope and the separate recording directory.
        parameters = inspect.signature(inspector).parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            options = {k: v for k, v in options.items() if k in parameters}
        report = inspector(root, configs, **options)
        items = report.get("items", [])
        by_id = {item["id"]: item for item in items}
        incomplete = [key for key in ids if not by_id.get(key, {}).get("state")]
        failed = [item for item in items if item.get("state") == "error"]
        if cancel.is_set() or report.get("state") == "cancelled":
            return dict(report, state="cancelled", inspection_complete=False)
        if (
            incomplete
            or failed
            or not report.get("inspection_complete", True)
            or report.get("state", "complete") != "complete"
        ):
            reason = next((i.get("reason") for i in failed if i.get("reason")), "")
            reason = report.get("error") or reason or "没有取得全部所选组件的检查结果"
            return dict(report, state="error", inspection_complete=False, error=reason)
        return report
    except Exception as exc:
        return dict(
            scope="selected",
            selected_components=list(ids),
            items=[],
            state="error",
            inspection_complete=False,
            error=str(exc),
        )


def run_job(
    operation, ids, catalog, root, data_root, configs, inspector, preparer, verify, cancel, signals, offline
):
    """Never infer an absent driver from a failed inspection or a missing result row."""
    report = inspect_selected(inspector, root, data_root, configs, ids, cancel)
    signals.inspected.emit(report)
    if report.get("state") == "cancelled" or cancel.is_set():
        return {"state": "cancelled"}
    if report.get("state") == "error":
        return {"state": "error", "error": report["error"]}
    states = {i["id"]: i["state"] for i in report["items"]}
    if operation == "inspect":
        return {"state": "complete", "passed": True}
    if operation == "install":
        key = ids[0]
        if states[key] == "ok":
            return {"message": "已检测到兼容版本，已跳过安装。"}
        if states[key] != "missing":
            return {"message": "无法确认该组件缺失。已保留当前版本，请核对检查详情。"}
        try:
            return {"installer": verify(catalog[key], cancel)}
        except Exception as exc:
            return {"verification_error": str(exc)}

    okay = {key for key in ids if states[key] == "ok"}
    for key in ids:
        if key in okay:
            signals.progress.emit({"id": key, "state": "detected"})
    # VC++ has a minimum-version check, so a confirmed older runtime may stage the
    # pinned update. This never authorizes opening an installer for an installed driver.
    eligible = [
        key
        for key in ids
        if not catalog[key].get("installer_entry")
        or states[key] == "missing"
        or (key == "msvc-runtime" and states[key] == "incompatible")
    ]
    needed = preparation_needed(eligible, okay)
    if not needed:
        return {"state": "complete", "passed": True}
    if cancel.is_set():
        return {"state": "cancelled"}
    options = {"caches": (offline,), "download": False} if offline is not None else {}
    return preparer(
        needed, satisfied=okay.difference(needed), cancel=cancel, progress=signals.progress.emit, **options
    )
