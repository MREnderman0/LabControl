"""Exercise the Qt startup sequence with inert device services and an injected inspector."""

import threading
from concurrent.futures import Future
from types import SimpleNamespace as NS

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from lab_control.ui.pages import component_preparation
from lab_control.ui.pages.environment_repair import EnvironmentRepairPanel
from lab_control.ui.workspace.actions import WorkspaceActions


@pytest.fixture
def desktop(qtbot, tmp_path):
    calls = []
    window = QWidget()
    qtbot.addWidget(window)
    window.closing = window._shutdown_started = False
    window.states = {}
    window.message = QLabel(window)
    window.scan = lambda: calls.append("scan")
    window.runtime = NS(
        hardware=True,
        closed=False,
        repository=NS(root=tmp_path, data_root=tmp_path / "records"),
        inventory=NS(all=lambda: []),
        configurations=(),
        lan_settings=NS(enabled=False),
        sessions=NS(maintenance_active=False),
        discovery=NS(future=None, connection_batch_active=False),
        device_changes=NS(start=lambda: calls.append("listen")),
        serial_autoconnect=NS(start=lambda: calls.append("serial")),
    )

    def inspect(root, configs, *, scope, data_root, **kwargs):
        calls.append((scope, root, data_root))
        return {"scope": scope, "state": "complete", "items": []}

    panel = EnvironmentRepairPanel(window.runtime, window, inspector=inspect)
    window.environment_panel = panel
    yield NS(window=window, actions=WorkspaceActions(window), panel=panel, rt=window.runtime, calls=calls)
    window._shutdown_started = True
    panel.shutdown()


@pytest.mark.parametrize("failure", ["marker", "dialog"])
def test_first_run_failure_preserves_startup_order(desktop, failure, tmp_path, monkeypatch):
    if failure == "marker":
        # Real first-run dialog and marker writer, with a conflicting regular file.
        (tmp_path / "maintenance").write_text("keep", encoding="utf-8")
        QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
        expected = "下次启动将重试"
    else:

        def broken(*args, **kwargs):
            raise ValueError("inventory damaged")

        monkeypatch.setattr(component_preparation, "show_preparation", broken)
        expected = "inventory damaged"

    desktop.actions.prepare_first_run()
    assert desktop.calls == ["listen", "scan", "serial"]
    assert desktop.panel.idle.isActive()
    assert expected in desktop.window.message.text()
    assert expected in desktop.panel.warning.text()
    if failure == "marker":
        assert (tmp_path / "maintenance").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("closing", [False, True])
def test_startup_waits_for_maintenance_and_respects_shutdown(desktop, qtbot, monkeypatch, closing):
    monkeypatch.setattr(component_preparation, "show_preparation", lambda *args, **kwargs: None)
    desktop.rt.sessions.maintenance_active = True
    desktop.actions.prepare_first_run()
    assert not desktop.calls and not desktop.panel.idle.isActive()
    desktop.window._shutdown_started = closing
    desktop.rt.sessions.maintenance_active = False
    if closing:
        qtbot.wait(300)
        assert not desktop.calls and not desktop.panel.idle.isActive()
    else:
        qtbot.waitUntil(desktop.panel.idle.isActive)
        assert desktop.calls == ["listen", "scan", "serial"]


@pytest.mark.parametrize("activity", ["scan", "batch", "connecting", "maintenance"])
def test_automatic_quick_check_yields_to_device_activity(desktop, qtbot, activity):
    rt, panel = desktop.rt, desktop.panel
    if activity == "scan":
        rt.discovery.future = Future()
    elif activity == "batch":
        rt.discovery.connection_batch_active = True
    elif activity == "connecting":
        desktop.window.states["fixture"] = {"connectionState": "connecting"}
    else:
        rt.sessions.maintenance_active = True

    # Wait for the actual timer rather than sleeping for the usual startup delay.
    with qtbot.waitSignal(panel.idle.timeout):
        panel.schedule_quick(1)
    assert panel.idle.isActive() and panel.future is None and not desktop.calls
    if rt.discovery.future:
        rt.discovery.future.set_result(None)
    rt.discovery.connection_batch_active = rt.sessions.maintenance_active = False
    desktop.window.states.clear()
    with qtbot.waitSignal(panel.report_changed):
        panel.schedule_quick(1)
    assert desktop.calls == [("quick", rt.repository.root, rt.repository.data_root)]
    assert not panel.idle.isActive()


def test_slow_inspection_shutdown_returns_before_worker_and_discards_late_results(desktop, qtbot):
    entered, finish = threading.Event(), threading.Event()
    reports, cancelled = [], []
    panel = desktop.panel

    def slow(*args, cancel, progress, **kwargs):
        entered.set()
        finish.wait(3)
        cancelled.append(cancel.is_set())
        report = {"scope": "quick", "state": "complete", "items": []}
        progress(report)
        return report

    panel.inspector = slow
    panel.report_changed.connect(reports.append)
    panel.schedule_quick(1)
    try:
        qtbot.waitUntil(entered.is_set)
        snapshot = panel.report.copy()
        panel.shutdown()
        # The release event is still closed. A blocking shutdown would instead wait for the timeout.
        assert panel.cancel_event.is_set() and not panel.future.done()
    finally:
        finish.set()
    qtbot.waitUntil(panel.future.done)
    QApplication.processEvents()
    assert cancelled == [True] and not reports and panel.report == snapshot
