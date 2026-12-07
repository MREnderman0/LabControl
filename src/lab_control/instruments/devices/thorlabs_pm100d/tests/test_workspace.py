from lab_control.app import load_stylesheet
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.ui.pages.monitoring.optical_power import OpticalPowerMonitoringPage
from lab_control.ui.pages.monitoring.optical_power_readout import PowerMeterHeroReadout
from lab_control.ui.real_window import RealWindow

from ..adapter import PowerMeterAdapter
from .test_sdk import FakeLibrary


def workspace_peer():
    state = {"wavelength": 1550.0, "power": 0.0000018, "writes": []}

    def identity(handle, manufacturer, model, serial, firmware):
        for buffer, value in zip(
            (manufacturer, model, serial, firmware), (b"Thorlabs", b"PM100D", b"PM-DEMO", b"1.0")
        ):
            buffer.value = value
        return 0

    def sensor(handle, name, serial, message, kind, subtype, flags):
        name.value, serial.value = b"S154C", b"SENSOR-DEMO"
        return 0

    def wavelength(handle, attribute, result):
        result._obj.value = {0: state["wavelength"], 1: 800.0, 2: 1700.0}[attribute]
        return 0

    def set_wavelength(handle, value):
        state["writes"].append(value)
        state["wavelength"] = value
        return 0

    def power(handle, result):
        result._obj.value = state["power"]
        return 0

    def unit(handle, result):
        result._obj.value = 0
        return 0

    return state, FakeLibrary(
        {
            "PM100D_init": lambda *args: 0,
            "PM100D_identificationQuery": identity,
            "PM100D_getSensorInfo": sensor,
            "PM100D_getWavelength": wavelength,
            "PM100D_setWavelength": set_wavelength,
            "PM100D_measPower": power,
            "PM100D_getPowerUnit": unit,
            "PM100D_close": lambda *args: 0,
        }
    )


def test_wavelength_only_meter_uses_shared_parameter_card_and_recording_lock(qapp, qtbot, tmp_path):
    qapp.setStyleSheet(load_stylesheet())
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    state, peer = workspace_peer()
    runtime.sessions.factory = lambda config: PowerMeterAdapter(config, peer)
    key = runtime.add(ConnectionConfig("mock://pm100d", "thorlabs.pm100d", "mock"))
    runtime.connect(key).result(5)
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    window.show()
    try:
        window.navigate("仪器测控", "optical_power_meter", key)
        page = window.stack.currentWidget()
        assert isinstance(page, OpticalPowerMonitoringPage)
        assert isinstance(page.cards[1], PowerMeterHeroReadout)
        group = page.parameter_group
        assert group is not None and page.parameter_card.isVisible()
        assert set(group.editors) == {"wavelength"}
        assert page.side.isVisible() and not page.readout_panel.isVisible()
        runtime.monitoring.settings_sync.foreground_interval = 0.1
        qtbot.waitUntil(lambda: group.editors["wavelength"].current_value == {"value": 1550.0})
        field = group.editors["wavelength"].editors["value"]
        field.input.setFocus()
        field.input.selectAll()
        qtbot.keyClicks(field.input, "1551")
        qtbot.waitUntil(group.apply_button.isEnabled)
        assert state["writes"] == []
        group.apply_button.click()
        qtbot.waitUntil(lambda: state["wavelength"] == 1551 and not group.running)
        qtbot.waitUntil(lambda: group.editors["wavelength"].current_value == {"value": 1551.0})
        assert state["writes"] == [1551]
        page.start_button.click()
        qtbot.waitUntil(lambda: runtime.monitoring.latest(key, "scalar", "power") is not None)
        page.record_button.click()
        qtbot.waitUntil(lambda: runtime.monitoring.tasks[key].recording)
        page.refresh()
        assert not group.apply_button.isEnabled()
        page.cards[1].value.click()
        assert page.display_unit == "dBm" and state["writes"] == [1551]
        assert "原始" in page.cards[1].value.toolTip()
        page.start_button.click()
        qtbot.waitUntil(lambda: not runtime.monitoring.tasks[key].running)
    finally:
        window.timer.stop()
        window.controller.close()
        runtime.close()
        window.closing = True
        window.bridge.worker.shutdown()
