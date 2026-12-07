from lab_control.app import load_stylesheet
from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.ui.pages.monitoring.optical_power import OpticalPowerMonitoringPage
from lab_control.ui.real_window import RealWindow

from ..adapter import PowerMeterAdapter
from .peer import Peer


def test_gui_and_mcp_share_device_parameters_and_recording_lock(qapp, qtbot, tmp_path):
    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    peer = Peer()
    runtime.sessions.factory = lambda c: PowerMeterAdapter(c, peer)
    key = runtime.add(ConnectionConfig("mock://pm100d2", "thorlabs.pm100d2", "mock"))
    runtime.connect(key).result(5)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    window.navigate("仪器测控", "optical_power_meter", key)
    page = window.stack.currentWidget()
    assert isinstance(page, OpticalPowerMonitoringPage)
    try:
        runtime.monitoring.settings_sync.foreground_interval = 0.1
        group = page.parameter_group
        qtbot.waitUntil(lambda: group.editors["wavelength"].current_value == {"value": 1550}, timeout=8000)
        assert group.editors["unit"].current_value == {"value": "W"}
        field = group.editors["wavelength"].editors["value"]
        field.input.setFocus()
        field.input.selectAll()
        qtbot.keyClicks(field.input, "2000")
        field.input.clearFocus()
        qtbot.wait(50)
        group.apply_button.click()
        assert field.input.text() == "2000" and not peer.writes
        field.input.setFocus()
        field.input.selectAll()
        qtbot.keyClicks(field.input, "1551")
        qtbot.waitUntil(group.apply_button.isEnabled, timeout=3000)
        assert not peer.writes
        group.apply_button.click()
        qtbot.waitUntil(lambda: peer.wavelength == 1551 and not group.running, timeout=5000)
        service, client = runtime.agent, INTERNAL_CLIENT
        grant = service.policy.create_grant(
            client,
            [key],
            ["view", "read_parameters", "apply", "record", "monitor", "stop", "results"],
            channels=[1],
            operations=["unit", "wavelength"],
            limits={},
            asset_confirmed=True,
        )
        preview = service.preview_change(client, grant, key, "unit", {"value": "DBM"})
        task = service.apply_change(client, grant, key, preview["id"], "unit-once")
        qtbot.waitUntil(
            lambda: service.get_task_status(client, grant, task["id"])["state"] == "completed", timeout=5000
        )
        assert service.apply_change(client, grant, key, preview["id"], "unit-once")["id"] == task["id"]
        assert peer.unit == 1
        recording = service.start_recording(
            client, grant, key, {"kind": "scalar", "quantity": "power", "points": 1}, "record", 0.05
        )
        qtbot.waitUntil(lambda: runtime.monitoring.latest(key, "scalar", "power") is not None, timeout=5000)
        group.refresh()
        assert not group.apply_button.isEnabled()
        writes = len(peer.writes)
        page.toggle_display_unit()
        assert len(peer.writes) == writes
        stop = service.stop_task(client, grant, recording["id"], "stop-record")
        qtbot.waitUntil(
            lambda: service.get_task_status(client, grant, stop["id"])["state"] == "completed", timeout=8000
        )
        qtbot.waitUntil(
            lambda: service.get_task_status(client, grant, recording["id"])["state"] == "completed",
            timeout=8000,
        )
        artifacts = service.list_artifacts(client, grant, recording["id"])
        assert any(a["name"].endswith(".csv") for a in artifacts)
        from lab_control.storage.recording import read_frames

        frames = [frame for path in tmp_path.rglob("segment-*.sqlite3") for frame in read_frames(path)]
        assert frames
        assert all(f["measurements"][0]["unit"] == "W" for f in frames)
        assert all(f["measurements"][0]["metadata"]["raw_unit"] == "DBM" for f in frames)
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()


def test_hardware_recording_entry_checks_desktop_and_mcp_replay(qapp, tmp_path):
    from types import SimpleNamespace

    from ..hardware.recording_check import exercise

    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        peer = Peer()
        runtime.sessions.factory = lambda c: PowerMeterAdapter(c, peer)
        key = runtime.add(ConnectionConfig("mock://record-entry", "thorlabs.pm100d2", "mock"))
        runtime.connect(key).result(5)
        stages = {}
        batch = SimpleNamespace(
            runtime=runtime, key=key, phase="", mark=lambda name, **evidence: stages.update({name: evidence})
        )
        exercise(batch, seconds=0.7)
        assert set(stages) == {"desktop_recording", "mcp_recording"}
        assert all(s["evidence"]["replayed_frames"] >= 1 for s in stages.values())
        assert not peer.writes


def test_single_channel_meter_has_no_participation_switch_and_always_starts(qapp, qtbot, tmp_path):
    from lab_control.ui.kit.controls import Switch
    from lab_control.ui.pages.monitoring.optical_power_readout import PowerMeterHeroReadout

    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    peer = Peer()
    runtime.sessions.factory = lambda c: PowerMeterAdapter(c, peer)
    key = runtime.add(ConnectionConfig("mock://pm100d2", "thorlabs.pm100d2", "mock"))
    # A choice saved by the old switch must not leave the lone channel unmonitored.
    runtime.repository.save_workspace("monitoring_channels/optical_power_meter", {f"device:{key}": []})
    runtime.connect(key).result(5)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    window.navigate("仪器测控", "optical_power_meter", key)
    page = window.stack.currentWidget()
    assert isinstance(page, OpticalPowerMonitoringPage)
    try:
        hero = page.cards[1]
        assert isinstance(hero, PowerMeterHeroReadout)
        assert not hero.findChildren(Switch) and not hero.check.isVisible()
        assert page.channels() == (1,)
        page.refresh()
        assert page.start_button.isEnabled()
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()
