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
    p.mode_select.setCurrentIndex(p.mode_select.findData("OPEN"))
    p.change_mode()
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
