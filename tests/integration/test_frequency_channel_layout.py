"""Channel labels remain usable when the frequency page changes width."""

from PySide6.QtGui import QFont

from lab_control.app import load_stylesheet, load_ui_font
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.ui.real_window import RealWindow


def test_frequency_channels_reflow_without_losing_numbers_or_selection(qapp, qtbot, tmp_path):
    qapp.setStyle("Fusion")
    qapp.setFont(QFont(load_ui_font(), 10))
    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    key = runtime.add(ConnectionConfig("mock://frequency-layout", "kplusk.fxe", "mock"))
    runtime.connect(key).result(5)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    window.navigate("实时监测", "frequency_counter", key)
    page = window.stack.currentWidget()
    try:
        assert len(page.channel_checks) == 24
        page.channel_checks[17].setChecked(False)
        for width, height in ((1024, 760), (1280, 760), (1440, 900), (1024, 760)):
            window.resize(width, height)

            def fitted():
                checks = list(page.channel_checks.values())
                for check in checks:
                    assert check.width() >= check.minimumSizeHint().width()
                    assert page.channel_frame.rect().contains(check.geometry())
                assert not any(
                    a.geometry().intersects(b.geometry())
                    for i, a in enumerate(checks)
                    for b in checks[i + 1 :]
                )

            qtbot.waitUntil(fitted, timeout=3000)
            assert not page.channel_checks[17].isChecked()
            assert page.channel_checks[18].isChecked()
        # Toggling after a reflow still updates the selected channels.
        page.channel_checks[17].click()
        assert 17 in page.channels()
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()
