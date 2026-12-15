"""Shared environment results, focused navigation and scan notice priority."""

import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt

from lab_control.ui.pages.component_preparation import ComponentPreparationPanel
from lab_control.ui.pages.environment_repair import EnvironmentRepairPanel
from lab_control.ui.workspace.status import StatusMessage, scan_notices


@pytest.fixture
def panel(qtbot, tmp_path):
    runtime = SimpleNamespace(
        hardware=False,
        configurations=(),
        inventory=SimpleNamespace(all=lambda: ()),
        repository=SimpleNamespace(root=tmp_path, data_root=tmp_path / "records"),
    )
    widget = EnvironmentRepairPanel(runtime)
    qtbot.addWidget(widget)
    yield widget
    widget.shutdown()


def row(key, state="ok", **fields):
    return dict(
        id=key,
        state=state,
        reason="当前状态",
        action="核对版本",
        title=key,
        affected=[],
        checked_at="2026-12-14T03:00:00+00:00",
        **fields,
    )


def report(*items, **kwargs):
    return dict(
        {
            "scope": "full",
            "items": list(items),
            "state": "complete",
            "timestamp": "2026-12-14T03:00:00+00:00",
            "inspection_complete": True,
        },
        **kwargs,
    )


def test_shared_runtime_card_does_not_blame_an_instrument(panel):
    from PySide6.QtWidgets import QLabel

    vc = row("msvc-runtime", "incompatible", registered_models=["pangu.kt616r"], scope="common")
    panel.show_report(report(vc))
    card = panel.cards.itemAt(0).widget()
    labels = [label.text() for label in card.findChildren(QLabel)]
    assert "Microsoft Visual C++ x64 运行库" in labels
    assert not any("KT616R" in text for text in labels)
    card.action.click()
    assert "KT616R" in panel.details.toPlainText()


def test_component_dialog_updates_settings_and_export_without_touching_other_rows(panel, qtbot, tmp_path):
    panel.show_report(
        report(
            row("storage"), row("msvc-runtime", "missing"), row("rs-visa", "missing"), data_root="original"
        )
    )
    original = panel._last_rows["storage"]
    assert panel.table.currentItem() is panel._last_rows["msvc-runtime"]
    new = row("msvc-runtime")
    new["checked_at"] = "2026-12-14T04:00:00+00:00"

    def inspect(*args, **kwargs):
        return report(
            new,
            scope="selected",
            selected_components=["msvc-runtime"],
            data_root="elsewhere",
            timestamp=new["checked_at"],
        )

    child = ComponentPreparationPanel(panel.runtime, inspector=inspect, on_report=panel.reconcile)
    qtbot.addWidget(child)
    try:
        child._add(["msvc-runtime"], replace=True)
        with qtbot.waitSignal(panel.report_changed):
            child.recheck()
        qtbot.waitUntil(lambda: not child.busy())
        assert not child.install_button.isEnabled()
        path = tmp_path / "复查.json"
        panel.save_report(path)
        result = json.loads(path.read_text(encoding="utf-8"))
        assert [i["id"] for i in result["repair_plan"]["actions"]] == ["rs-visa"]
        assert result["data_root"] == "original" and result["scope"] == "full"
        assert result["items"][0]["checked_at"] == result["base_timestamp"]
        assert result["items"][1]["checked_at"] == new["checked_at"]
        assert original is panel._last_rows["storage"]
    finally:
        child.shutdown()


def test_failed_recheck_invalidates_green_until_target_is_rechecked(panel):
    panel.show_report(report(row("msvc-runtime")))
    selected = dict(scope="selected", selected_components=["msvc-runtime"])
    panel.reconcile(report(**selected, state="error", inspection_complete=False, error="timeout"))
    assert panel.report["items"][0]["state"] == "error"
    assert not panel.report["repair_plan"]["inspection_complete"]
    panel.reconcile(report(row("msvc-runtime"), **selected))
    assert panel.report["repair_plan"]["inspection_complete"]
    assert not panel.report["repair_plan"]["actions"] and "error" not in panel.report


def test_partial_success_cannot_clear_interrupted_full_check(panel):
    panel.show_report(report(row("storage"), state="cancelled", inspection_complete=False))
    panel.reconcile(report(row("msvc-runtime"), scope="selected", selected_components=["msvc-runtime"]))
    assert panel.report["state"] == "cancelled"
    assert not panel.report["repair_plan"]["inspection_complete"]


def test_optional_items_are_collapsed_and_healthy_rows_do_not_offer_repairs(panel):
    panel.show_report(report(row("storage"), *[row(str(i), "missing", required=False) for i in range(17)]))
    assert panel.inspection.isHidden() and panel.cards.count() == 1
    assert not panel.report["repair_plan"]["actions"]
    assert "无需修复" in panel.status.text() and "17" in panel.foot.text()
    assert "处理建议" not in panel.details.toPlainText()
    panel._locate("12")
    assert not panel.inspection.isHidden() and "处理建议" in panel.details.toPlainText()
    assert panel.table.topLevelItemCount() == 18


def test_first_run_does_not_presume_a_visa_instrument(panel, qtbot):
    child = ComponentPreparationPanel(panel.runtime, first_run=True)
    qtbot.addWidget(child)
    try:
        assert set(child.selected()) == {"msvc-runtime"}
        assert not child.rows["rs-visa"].isHidden()
        assert "进入工作台" in child.status.text() and child.future is None
    finally:
        child.shutdown()


def test_rechecking_one_driver_keeps_other_bindings_and_collapses_repeated_actions(panel):
    from lab_control.deployment.windows import summarize_interface
    from lab_control.ui.pages.environment_summary import attention, model_text

    def binding(key, adapter, state):
        return dict(
            component=key,
            adapter=adapter,
            resource="COM3",
            usb_instance_id=key,
            reason=key,
            required=True,
            state=state,
        )

    def group(*entries, partial=False):
        result = row("serial-interface", partial_group=partial)
        result.update(summarize_interface(list(entries)))
        return result

    one = binding("silabs-cp210x", "itech.it6322", "missing")
    two = binding("wch-ch34x", "joinwit.jw8105", "unknown")
    panel.show_report(
        report(row(one["component"], "missing"), row(two["component"], "unknown"), group(one, two))
    )
    assert len(attention(panel.report["items"])) == 2
    panel.reconcile(
        report(
            row(one["component"]),
            group(dict(one, state="ok"), partial=True),
            scope="selected",
            selected_components=[one["component"]],
        )
    )
    combined = panel._index["serial-interface"]
    assert combined["includes_previous"] and combined["state"] == "unknown"
    assert len(combined["observations"]) == 2 and "JW8105" in model_text(combined)
    assert "IT6322" not in model_text(combined)
    assert [i["id"] for i in attention(panel.report["items"])] == ["wch-ch34x"]


def test_scan_keeps_optional_sdk_details_keyboard_accessible(qtbot):
    scan = {
        "providers": {
            "sdk:" + kind + ":id": dict(state="error", errorCode="driver_missing", error=kind)
            for kind in ("pico", "kinesis")
        }
    }
    notices, details = scan_notices(scan, routes=set())
    label = StatusMessage()
    qtbot.addWidget(label)
    label.present(notices, details, identified=3)
    assert "已识别 3 台" in label.text() and "其他设备支持 2 项" in label.text()
    assert not label.property("kind") and "scan-notices" in label.text()
    assert label.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard
    assert all(kind in label.raw_detail for kind in ("pico", "kinesis"))
    required, _ = scan_notices(scan, routes={"pico"})
    assert not required[0].optional and "PICO" in required[0].text and required[1].optional
