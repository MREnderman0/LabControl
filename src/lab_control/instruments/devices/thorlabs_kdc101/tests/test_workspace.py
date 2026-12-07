import pytest

from lab_control.app import load_stylesheet
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.ui.pages.device_control.motion import MotionControlPage
from lab_control.ui.real_window import RealWindow

from ..adapter import MotionAdapter
from .peer import STAGE, Peer


@pytest.fixture
def workspace(qapp, qtbot, tmp_path):
    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    peer = Peer()
    runtime.sessions.factory = lambda c: MotionAdapter(c, peer, stage=STAGE)
    key = runtime.add(ConnectionConfig("KINESIS::27000001", "thorlabs.kdc101", "mock", timeout=0.1))
    runtime.connect(key).result(5)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    window.navigate("仪器测控", "motion_controller", key)
    page = window.stack.currentWidget()
    assert isinstance(page, MotionControlPage)
    runtime.monitoring.settings_sync.foreground_interval = 0.1
    qtbot.waitUntil(lambda: page.readout.value.full_text != "—", timeout=10000)
    try:
        yield window, page, runtime, key, peer
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()


def test_blank_target_explicit_send_and_stop_during_motion(workspace, qtbot):
    window, page, runtime, key, peer = workspace
    assert page.target_input.text() == ""
    page.target_input.setText("361")
    page.refresh()
    assert not page.move_button.isEnabled()
    page.target_input.setText("30")
    page.refresh()
    assert not peer.writes
    qtbot.waitUntil(page.move_button.isEnabled, timeout=5000)
    page.move_button.click()
    qtbot.waitUntil(lambda: len(peer.writes) == 1 and not page.busy, timeout=5000)
    assert not page.move_button.isEnabled() and page.stop_button.isEnabled()
    assert "受理" in page.feedback.text()
    page.stop_button.click()
    qtbot.waitUntil(lambda: len(peer.writes) == 2, timeout=5000)
    assert peer.writes[-1][0] == "CC_StopImmediate"


@pytest.mark.parametrize("size", [(1280, 760), (1440, 900)])
def test_layout_contains_controls_and_serial(workspace, qtbot, size):
    window, page, runtime, key, peer = workspace
    window.resize(*size)
    qtbot.wait(50)
    assert peer.serial in page.serial.text()
    assert page.move_button.isVisible() and page.home_button.isVisible() and page.stop_button.isVisible()
    assert page.target.geometry().width() > 150
    assert page.scroll_area.horizontalScrollBar().maximum() == 0
