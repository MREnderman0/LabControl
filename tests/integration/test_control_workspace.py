import json
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QMessageBox, QWidget

from lab_control.application.config import ConnectionConfig
from lab_control.application.controls import CATEGORY_LABELS, MEASUREMENT_CATEGORIES, OPERATION_LABELS
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.demo.workspace import DEMO_MODELS, create_demo_runtime
from lab_control.domain.instruments import (
    AcquisitionRequest,
    ApplyResult,
    DeviceCommand,
    DeviceError,
    Parameter,
    ParameterReading,
)
from lab_control.instruments.registry import PROFILES, SDK_ADAPTERS, describe
from lab_control.ui.controller import WorkspaceController
from lab_control.ui.pages.device_control.editors import ArrayEditor, ParameterEditor
from lab_control.ui.pages.device_control.form import ControlForm, OperationEditor
from lab_control.ui.pages.monitoring.dashboard import ResponsiveGrid
from lab_control.ui.pages.monitoring.frequency_counter import FrequencyCounterMonitoringPage
from lab_control.ui.pages.monitoring.optical_power import OpticalPowerMonitoringPage
from lab_control.ui.pages.monitoring.page import MonitoringPage
from lab_control.ui.real_window import RealWindow


def shutdown(window):
    window.timer.stop()
    window.controller.close()
    window.runtime.close()
    window.closing = True
    window.bridge.worker.shutdown()


def test_every_registered_capability_has_ui_label_and_placement():
    for adapter in (*PROFILES, *SDK_ADAPTERS):
        caps = describe(ConnectionConfig("mock://metadata", adapter, "mock"))
        assert caps.category in CATEGORY_LABELS
        for cap in caps.operations:
            assert cap.name in OPERATION_LABELS, (adapter, cap.name)


def test_mock_pico_time_axis_global_power_outputs_and_optical_spectrum():
    pico = SimulatedInstrument(ConnectionConfig("mock://pico", "pico.6404e", "mock"))
    request = AcquisitionRequest("waveform", points=32, initiate=True, confirmed=True)
    first = pico.acquire(request).measurements[0]
    assert first.axis[-1] > first.axis[0]
    pico.apply(DeviceCommand("timebase", {"value": 11}))
    assert pico.acquire(request).measurements[0].axis[-1] > first.axis[-1]
    power = SimulatedInstrument(ConnectionConfig("mock://power", "keithley.2231a", "mock"))
    power.apply(DeviceCommand("all_outputs", {"value": True}, confirmed=True))
    assert all(m.values[0] > 0 for m in power.acquire(AcquisitionRequest()).measurements)
    optical = SimulatedInstrument(ConnectionConfig("mock://optical", "sim.optical_spectrometer", "mock"))
    measurement = optical.acquire(AcquisitionRequest("spectrum", points=32)).measurements[0]
    assert measurement.axis_unit == "nm" and measurement.axis[0] == 1400 and measurement.axis[-1] == 1600


def test_units_boolean_readback_and_utf8_array_import(qtbot, tmp_path):
    editor = ParameterEditor(Parameter(unit="Hz", minimum=0, maximum=1e9))
    qtbot.addWidget(editor)
    editor.input.setText("2.5e1")
    editor.unit.setCurrentIndex(editor.unit.findText("MHz"))
    assert editor.value() == 25e6
    boolean = ParameterEditor(Parameter("boolean"))
    qtbot.addWidget(boolean)
    boolean.set_value("OFF")
    assert boolean.value() is False
    boolean.set_value("ON")
    assert boolean.value() is True
    table = ArrayEditor({"samples": Parameter("array", minimum=-1, maximum=1)})
    qtbot.addWidget(table)
    path = tmp_path / "波形样点.csv"
    path.write_text("归一化样点\n-1\n0\n0.5\n1\n", encoding="utf-8-sig")
    table.load_file(path)
    assert table.values() == {"samples": [-1, 0, 0.5, 1]}
    assert table.preview.listDataItems()
    path.write_text("1\nnan\n", encoding="utf-8")
    with pytest.raises(DeviceError):
        table.load_file(path)
    assert len(table.model.rows) == 4  # A rejected import does not lose existing draft data.


def test_readonly_settings_are_status_without_inputs_and_regain_controls_when_writable(
    qtbot, tmp_path, monkeypatch
):
    config = ConnectionConfig("mock://control", "rigol.dg5504pro", "mock")
    with ApplicationRuntime((config,), root=tmp_path, hardware=False) as runtime:
        device = runtime.add(config)
        runtime.connect(device).result()
        parent = QWidget()
        qtbot.addWidget(parent)
        controller = WorkspaceController(runtime, parent)
        schema = controller.capabilities(device)
        frequency = schema.get("frequency")
        current = replace(schema, operations=(frequency,))
        monkeypatch.setattr(controller, "capabilities", lambda *_args: current)
        form = ControlForm(controller)
        qtbot.addWidget(form)
        form.set_device(device)
        writable = form.editors["frequency"]
        writable.editors["value"].input.setText("2050")
        writable.save_draft()
        saved = runtime.repository.load_workspace(writable.key)
        assert saved and writable.dirty

        current = replace(schema, operations=(replace(frequency, writable=False),))
        form.refresh_access()
        status = form.editors["frequency"]
        assert not status.editors and status.array_editor is None and not status.dirty
        assert status.read_button.isEnabled() and status.apply_button.isHidden()
        assert form.groups == [[], [], ["frequency"]]
        assert form.tabs.currentIndex() == 2
        status.show_reading(ParameterReading("frequency", 1, 3000000, "instrument"))
        assert "3 MHz" in status.readback.text()
        monkeypatch.setattr(controller, "apply", lambda *_args, **_kwargs: pytest.fail("read-only write"))
        status.apply()
        assert runtime.repository.load_workspace(status.key) == saved

        current = replace(schema, operations=(frequency,))
        form.refresh_access()
        restored = form.editors["frequency"]
        assert not form.groups[2] and not form.tabs.isTabVisible(2)
        assert restored.dirty and restored.parameters()["value"] == 2050


def test_draft_is_not_overwritten_and_cancel_sends_nothing(qtbot, tmp_path, monkeypatch):
    config = ConnectionConfig("mock://control", "rigol.dg5504pro", "mock")
    with ApplicationRuntime((config,), root=tmp_path, hardware=False) as runtime:
        device = runtime.add(config)
        runtime.connect(device).result()
        parent = QWidget()
        qtbot.addWidget(parent)
        controller = WorkspaceController(runtime, parent)
        editor = OperationEditor(controller, device, controller.capabilities(device).get("frequency"), 1)
        qtbot.addWidget(editor)
        qtbot.keyClicks(editor.editors["value"].input, "2e3")
        assert editor.dirty  # Protect a field while the user is still typing.
        editor.show_reading(ParameterReading("frequency", 1, 1000, "instrument"))
        assert editor.parameters() == {"value": 2000}
        assert "1000" in editor.readback.text()
        editor.applied(ApplyResult("partial", "frequency", {"value": 2000}, error="second step failed"))
        assert editor.dirty and "1000" in editor.readback.text()
        restored = OperationEditor(controller, device, editor.cap, 1)
        qtbot.addWidget(restored)
        assert restored.parameters() == {"value": 2000} and restored.dirty
        output = OperationEditor(controller, device, controller.capabilities(device).get("output"), 1)
        qtbot.addWidget(output)
        output.editors["value"].input.setChecked(True)
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        output.apply()
        assert runtime.sessions.sessions[device].configuration_version == 0
        assert not runtime.sessions.sessions[device].adapter._value(1, "output")
        controller.close()


@pytest.mark.parametrize("read_fails", [False, True])
@pytest.mark.parametrize("write_fails", [False, True])
def test_pending_write_owns_its_completion(qtbot, tmp_path, monkeypatch, read_fails, write_fails):
    config = ConnectionConfig("mock://edit-order", "rs.fph", "mock")
    with ApplicationRuntime((config,), root=tmp_path, hardware=False) as runtime:
        key = runtime.add(config)
        runtime.connect(key).result()
        parent = QWidget()
        qtbot.addWidget(parent)
        controller = WorkspaceController(runtime, parent)
        editor = OperationEditor(controller, key, controller.capabilities(key).get("center_frequency"), 1)
        qtbot.addWidget(editor)
        reads, writes = [], []
        monkeypatch.setattr(controller, "watch", lambda future, done, fail: reads.append((done, fail)))
        monkeypatch.setattr(
            controller, "apply", lambda key, cmd, done, fail: writes.append((cmd, done, fail))
        )
        try:
            editor.read()
            editor.editors["value"].set_value(100e6)
            editor.save_draft()
            editor.apply()
            pending_status = editor.status.text()
            old = ParameterReading("center_frequency", 1, 1e6, "instrument")
            if read_fails:
                reads[0][1](DeviceError("old read failed"))
            else:
                reads[0][0]([old])
            editor.show_reading(old)  # A background refresh may also deliver a cached frame.
            assert editor.busy and editor.dirty and editor.status.text() == pending_status
            assert editor.current_value is None and not editor.apply_button.isEnabled()
            editor.apply_button.click()
            editor.apply()
            assert len(writes) == 1
            cmd, done, fail = writes[0]
            assert cmd.parameters == {"value": 100e6}

            editor.editors["value"].set_value(110e6)
            editor.save_draft()
            if write_fails:
                fail(DeviceError("mock write failed"))
                assert editor.status.text() == "mock write failed"
            else:
                done(ApplyResult("success", cmd.operation, cmd.parameters, 100e6))
                assert editor.current_value == 100e6
            assert not editor.busy and editor.dirty and editor.apply_button.isEnabled()
            assert editor.parameters() == {"value": 110e6}
            assert runtime.repository.load_workspace(editor.key)
        finally:
            controller.close()


def test_overview_scroll_reuses_stacked_category_rows(qtbot):
    grid = ResponsiveGrid()
    qtbot.addWidget(grid)
    cards = [QWidget() for _ in range(9)]
    for card in cards:
        card.setMinimumHeight(180)
    grid.set_items(cards)
    grid.show()
    for width in (320, 790, 1700, 1100, 450):
        grid.resize(width, 650)
        qtbot.waitUntil(lambda: all(card.width() == grid.viewport().width() for card in cards))
        assert grid.items == cards
        for index, card in enumerate(cards):
            assert card.y() == index * (180 + 16)
            assert card.geometry().right() <= grid.viewport().width()
        assert grid.horizontalScrollBar().maximum() == 0


def test_shared_demo_pages_layout_modes_and_live_tasks(qtbot, tmp_path):
    runtime = create_demo_runtime(tmp_path)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    try:
        assert len(runtime.inventory.all()) == sum(map(len, DEMO_MODELS.values()))
        assert not runtime.monitoring.snapshots()
        for category in DEMO_MODELS:
            window.navigate("设备管理", category)
            page = window.stack.currentWidget()
            assert page.selector.combo.count() >= 2
            if category == "optical_power_meter":
                assert window.current_module == "仪器测控"
                assert isinstance(page, OpticalPowerMonitoringPage)
                window.navigate("设备管理")
                assert not any(
                    window.submenu.tabData(index) == "optical_power_meter"
                    for index in range(window.submenu.count())
                )
                window.navigate("实时监测", category)
                page = window.stack.currentWidget()
            elif category not in MEASUREMENT_CATEGORIES:
                caps = window.controller.capabilities(page.selector.device_id)
                if category == "signal_generator":
                    names = {
                        name
                        for panel in [*page.panels.values(), *page.advanced_groups]
                        for name in panel.editors
                    } | {"output"}
                    common = {"output", "waveform", "frequency", "amplitude", "power", "offset", "phase"}
                    assert names == {c.name for c in caps.operations if c.name in common}
                    assert not page.advanced_groups and page.tabs.count() == 0
                    window.navigate("实时监测", category, page.selector.device_id)
                    assert window.stack.currentWidget() is page
                    continue
                elif category == "power_supply":
                    assert set(page.controls.panels) == set(caps.channels)
                    assert all(
                        set(panel.editors) == {"voltage", "current"}
                        for panel in page.controls.panels.values()
                    )
                elif category == "electronic_load":
                    assert set(page.fallback.editors) == {c.name for c in caps.operations}
                    window.navigate("实时监测", category)
                    assert window.current_module == "仪器测控" and window.stack.currentWidget() is page
                    continue
                else:
                    assert set(page.form.editors) == {c.name for c in caps.operations}
            window.navigate("实时监测", category)
            monitor = window.stack.currentWidget()
            from lab_control.ui.pages.monitoring.oscilloscope import OscilloscopeMonitoringPage
            from lab_control.ui.pages.monitoring.phase_noise import PhaseNoiseMonitoringPage
            from lab_control.ui.pages.monitoring.power import PowerMonitoringPage
            from lab_control.ui.pages.monitoring.spectrum import SpectrumMonitoringPage

            assert isinstance(
                monitor,
                (
                    MonitoringPage,
                    SpectrumMonitoringPage,
                    OscilloscopeMonitoringPage,
                    PowerMonitoringPage,
                    OpticalPowerMonitoringPage,
                    PhaseNoiseMonitoringPage,
                    FrequencyCounterMonitoringPage,
                ),
            )
            if category == "spectrum_analyzer":
                assert set(monitor.controls.editors) == {
                    "start_frequency",
                    "stop_frequency",
                    "center_frequency",
                    "span",
                    "reference_level",
                    "attenuation",
                    "attenuation_auto",
                    "rbw",
                    "vbw",
                    "rbw_auto",
                    "vbw_auto",
                }
            elif category == "oscilloscope":
                assert set(monitor.controls.checks) == set(
                    window.controller.capabilities(monitor.device_id).channels
                )
                assert not hasattr(monitor, "form")
            elif category == "phase_noise_analyzer":
                assert not hasattr(monitor, "form")
                assert window.current_module == "仪器测控"
                assert not hasattr(monitor, "duration")
                assert not runtime.monitoring.snapshots()
            elif category in MEASUREMENT_CATEGORIES:
                caps = window.controller.capabilities(monitor.selector.device_id)
                if category == "optical_power_meter":
                    assert set(monitor.channel_checks) == set(caps.channels)
                    assert all(check.isChecked() for check in monitor.channel_checks.values())
                    assert monitor.parameter_card.isVisible()
                    assert set(monitor.parameter_group.editors) == {"wavelength"}
                    assert runtime.monitoring.settings_sync.advanced == ((1, "wavelength"),)
                    assert not hasattr(monitor, "form")
                elif category == "accelerometer":
                    assert monitor.quantity == "acceleration"
                    assert set(monitor.channel_checks) == set(caps.channels)
                    assert not hasattr(monitor, "form")
                elif category == "frequency_counter":
                    assert isinstance(monitor, FrequencyCounterMonitoringPage)
                    assert set(monitor.channel_checks) == set(caps.channels)
                    assert all(check.isChecked() for check in monitor.channel_checks.values())
                    assert not hasattr(monitor, "form")
                elif category == "optical_spectrometer":
                    editable = {c.name for c in caps.operations if c.writable}
                    assert set(monitor.form.editors) == set(monitor.controls.editors) <= editable
                else:
                    assert set(monitor.form.editors) == {c.name for c in caps.operations}
        window.navigate("实时监测")
        dashboard = window.dashboard
        spec = next(s for s in dashboard.specs if s["source"] == "waveform")
        device = spec["device_id"]
        dashboard._open_device(device)
        focused = window.stack.currentWidget()
        assert focused.device_id == device and 2 in focused.controls.checks
        # Opening a scope card focuses it; it must not switch off other hardware channels.
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", (1, 2), 32),), interval=0.05)
        qtbot.waitUntil(lambda: runtime.monitoring.latest(device, "waveform") is not None)
        original = runtime.sessions.sessions[device].session_id
        window.navigate("实时监测")
        widgets = dict(dashboard.cards)
        for width in (1100, 1900, 760, 1450):
            window.resize(width, 900)
            window.toggle_sidebar()
            qtbot.wait(20)
            if width == 760:
                window.sidebar.setFixedWidth(196)
                qtbot.wait(20)
                assert window.width() == max(760, window.minimumWidth())
                assert all(
                    group.width() == dashboard.grid.viewport().width() for group in dashboard.grid.items
                )
        assert dashboard.cards == widgets
        dashboard._persist()
        saved = runtime.repository.load_workspace("monitor_overview/all")
        assert "columns" not in json.dumps(saved)
        window.controller.set_mode("optical")  # Legacy API is a no-op for UI layout.
        assert window.controller.mode == "general"
        assert runtime.monitoring.snapshots()[device]["running"]
        assert runtime.sessions.sessions[device].session_id == original
        assert dashboard.preferences == saved
        runtime.monitoring.set_recording(device, True)
        window.controller.set_mode("electronic")
        assert window.controller.mode == "general"
        assert runtime.monitoring.snapshots()[device]["recording"]
        runtime.monitoring.stop(device).result(timeout=3)
    finally:
        shutdown(window)
