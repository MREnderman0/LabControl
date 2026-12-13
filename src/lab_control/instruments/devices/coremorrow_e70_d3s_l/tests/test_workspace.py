from dataclasses import replace

import pytest
from PySide6.QtWidgets import QMessageBox, QPushButton

from lab_control.app import load_stylesheet
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError
from lab_control.instruments.devices.coremorrow_e70_d3s_l import E70Adapter
from lab_control.instruments.devices.coremorrow_e70_d3s_l.profile import profile
from lab_control.ui.pages.device_control.power_supply import PowerSupplyPage
from lab_control.ui.real_window import RealWindow

from .peer import Peer


@pytest.fixture
def workspace(qapp, qtbot, tmp_path):
    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    peer = Peer()
    runtime.sessions.factory = lambda c: E70Adapter(peer, profile(), c)
    key = runtime.add(ConnectionConfig("mock://e70", "coremorrow.e70_d3s_l", "mock"))
    runtime.connect(key).result(10)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    window.navigate("仪器测控", "power_supply", key)
    page = window.stack.currentWidget()
    assert type(page) is PowerSupplyPage
    with runtime.monitoring.lock:
        runtime.monitoring.settings_sync.foreground_interval = 0.1
    qtbot.waitUntil(lambda: len(page.panels) == 3 and page.panels[1].mode == "CLOSED", timeout=10000)
    try:
        yield window, page, runtime, key, peer
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()


def test_two_controllers_never_retarget_a_cached_page(workspace, qtbot):
    window, first_page, runtime, first, first_peer = workspace
    second_peer = Peer()
    runtime.sessions.factory = lambda c: E70Adapter(second_peer, profile(), c)
    second = runtime.add(ConnectionConfig("mock://second-e70", "coremorrow.e70_d3s_l", "mock"))
    runtime.connect(second).result(5)
    window.controller.poll()
    qtbot.waitUntil(lambda: first_page.selector.combo.findData(second) >= 0)
    first_page.selector.select(second)
    second_page = window.stack.currentWidget()
    assert second_page is not first_page
    assert second_page.device_id == second_page.selector.device_id == second
    assert first_page.device_id == first_page.selector.device_id == first
    qtbot.waitUntil(lambda: second_page.panels[1].ready)
    other = second_page.panels[1]
    other.field.input.setText("4.3")
    window.navigate("首页")
    window.navigate("仪器测控", "power_supply", first)
    assert window.stack.currentWidget() is first_page
    assert first_page.selector.combo.currentData() == first
    assert all(p.device_id == first for p in first_page.panels.values())
    other.submit_target()  # Delayed click on an inactive page must be ignored.
    target = first_page.panels[1]
    qtbot.waitUntil(lambda: target.ready)
    target.field.input.setText("4.219")
    qtbot.waitUntil(target.send.isEnabled)
    target.send.click()
    qtbot.waitUntil(lambda: len(first_peer.writes) == 1 and not target.busy)
    assert not second_peer.writes


def test_mode_confirmation_is_invalid_when_the_page_is_left(workspace, qtbot, monkeypatch):
    window, page, _, _, peer = workspace
    panel = page.panels[1]
    qtbot.waitUntil(lambda: panel.ready)

    def leave_page(*args, **kwargs):
        window.navigate("首页")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", leave_page)
    panel.mode_select.button(1).click()
    assert window.stack.currentWidget() is not page
    assert not panel.busy and not peer.writes


def test_ui_blank_target_channel_isolation_and_public_validation(workspace, qtbot):
    window, page, runtime, key, peer = workspace
    p = page.panels[1]
    assert p.field.input.text() == ""
    assert p.field.spec.unit == "mrad"
    assert page.panels[3].field is None and page.panels[3].send.isHidden()
    assert not any("步" in b.text() for b in page.findChildren(QPushButton))
    p.field.input.setText("10.01")
    p.validate_draft()
    assert not p.send.isEnabled()
    assert p.bar._target == 10.01
    with pytest.raises(DeviceError):
        runtime.monitoring.apply(key, DeviceCommand("angle", {"value": 10.01}, 1, True)).result(5)
    assert not peer.writes
    p.field.input.setText("4.219")
    p.validate_draft()
    assert p.send.isEnabled()
    p.send.click()
    qtbot.waitUntil(lambda: len(peer.writes) == 1 and not p.busy, timeout=10000)
    assert peer.writes[0][5] == 0
    qtbot.waitUntil(lambda: "4.219" in p.actual.full_text, timeout=5000)
    assert page.panels[2].field.input.text() == ""


def test_mode_change_clears_draft_and_stale_feedback_is_not_live(workspace, qtbot, monkeypatch):
    window, page, runtime, key, peer = workspace
    p = page.panels[1]
    p.field.input.setText("4.2")
    page.panels[2].field.input.setText("9.8")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    # The segmented control only requests a change; it keeps showing the read-back mode.
    p.mode_select.button(1).click()
    assert p.mode_select.current() == "CLOSED"
    qtbot.waitUntil(lambda: p.mode == "OPEN" and p.field.spec.unit == "V", timeout=10000)
    assert p.field.input.text() == ""
    qtbot.waitUntil(lambda: page.panels[2].mode == "CLOSED", timeout=5000)
    assert page.panels[2].field.input.text() == "9.8"
    assert len(peer.writes) == 1 and peer.writes[0][3] == 18
    runtime.monitoring.settings_sync.enabled = False
    session = runtime.sessions.sessions[key]
    for k, f in tuple(session.frames.items()):
        session.frames[k] = replace(f, received_at=f.received_at - 1000)
    p.refresh()
    assert p.mode is None and "—" in p.actual.full_text and not p.send.isEnabled()
    runtime.sessions.disconnect(key)
    window.controller.refresh_snapshot()
    p.refresh()
    assert not p.mode_select.isEnabled()
    # The offline schema must still identify immutable channels, including a
    # newly constructed page which has never seen a live capability snapshot.
    page.select_device("")
    page.select_device(key)
    assert page.panels[3].field is None and page.panels[3].send.isHidden()


def test_session_target_survives_recreated_cards_and_public_writes(workspace, qtbot):
    window, page, runtime, key, peer = workspace
    original_session = window.controller.states[key]["sessionId"]
    # The public application path is also used by MCP; the card need not own the callback.
    runtime.monitoring.apply(key, DeviceCommand("angle", {"value": 4.219}, 1, True)).result(5)
    qtbot.waitUntil(lambda: "4.219 mrad" in page.panels[1].last_sent.text(), timeout=5000)
    receipt = page.panels[1].last_sent.text()
    assert "时间未知" not in receipt
    page.select_device("")
    page.select_device(key)
    qtbot.waitUntil(lambda: page.panels[1].last_sent.text() == receipt, timeout=5000)
    assert window.controller.states[key]["sessionId"] == original_session
    assert page.panels[1].field.input.text() == ""
    assert len(peer.writes) == 1
    assert "暂无已核对目标" in page.panels[2].last_sent.text()

    # Switching modes cannot resurrect a formerly applicable target, even on reopening.
    for mode in ("OPEN", "CLOSED"):
        runtime.monitoring.apply(key, DeviceCommand("loop_mode", {"value": mode}, 1, True)).result(5)
        qtbot.waitUntil(lambda: page.panels[1].mode == mode, timeout=5000)
        assert "暂无已核对目标" in page.panels[1].last_sent.text()
    runtime.monitoring.apply(key, DeviceCommand("angle", {"value": 4.22}, 1, True)).result(5)
    qtbot.waitUntil(lambda: "4.22 mrad" in page.panels[1].last_sent.text(), timeout=5000)
    runtime.sessions.disconnect(key)
    peer.open()
    runtime.connect(key).result(5)
    window.controller.poll()
    page.select_device(key)
    qtbot.waitUntil(lambda: page.panels[1].mode == "CLOSED", timeout=5000)
    assert window.controller.states[key]["sessionId"] != original_session
    assert "暂无已核对目标" in page.panels[1].last_sent.text()


def test_target_marker_converts_units_without_allowing_invalid_writes(workspace, qtbot):
    _, page, runtime, key, peer = workspace
    runtime.monitoring.apply(key, DeviceCommand("loop_mode", {"value": "OPEN"}, 1, True)).result(5)
    qtbot.waitUntil(lambda: page.panels[1].mode == "OPEN", timeout=5000)
    p = page.panels[1]
    p.field.unit.setCurrentIndex(p.field.unit.findText("mV"))
    for draft, target in (("120010", 120.01), ("-10", -0.01), ("nan", None), ("inf", None), ("", None)):
        p.field.input.setText(draft)
        p.validate_draft()
        assert p.bar._target == target
        assert not p.send.isEnabled()
        p.submit_target()
    assert len(peer.writes) == 1  # Only the explicit mode change above.


def test_uncertain_write_removes_confirmed_receipt_for_only_its_channel(workspace, qtbot):
    _, page, runtime, key, peer = workspace
    for ch, value in ((1, 4.219), (2, 9.8)):
        runtime.monitoring.apply(key, DeviceCommand("angle", {"value": value}, ch, True)).result(5)
    receipt = runtime.sessions.last_applied(key, 1)
    assert receipt is not None
    receipt.requested["value"] = 0
    assert runtime.sessions.last_applied(key, 1).requested["value"] == 4.219
    peer.fail_write = True
    result = runtime.monitoring.apply(key, DeviceCommand("angle", {"value": 4.22}, 1, True)).result(5)
    assert result.outcome == "uncertain"
    assert 1 not in runtime.sessions.sessions[key].last_applied
    assert runtime.sessions.sessions[key].last_applied[2][1].requested["value"] == 9.8
    qtbot.waitUntil(lambda: "暂无已核对目标" in page.panels[1].last_sent.text(), timeout=5000)
