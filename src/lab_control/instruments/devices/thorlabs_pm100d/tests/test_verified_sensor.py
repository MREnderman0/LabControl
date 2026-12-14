import ctypes as ct

import pytest

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand, DeviceError

from .test_sdk import FakeLibrary, PowerMeterAdapter, pointer_write


@pytest.fixture
def meter():
    state = {"serial": b"SENSOR1", "unit": 0, "wavelength": 1550.0, "writes": []}

    def identity(handle, *buffers):
        for buffer, value in zip(buffers, (b"Thorlabs", b"PM100D", b"TEST", b"1"), strict=True):
            buffer.value = value
        return 0

    def sensor(handle, name, serial, *args):
        name.value, serial.value = b"S154C", state["serial"]
        return 0

    def wavelength(handle, attribute, out, channel):
        pointer_write(out, ct.c_double, {0: state["wavelength"], 1: 800, 2: 1700}[attribute])
        return 0

    def power(handle, out, channel):
        pointer_write(out, ct.c_double, 0.01)
        state.update(state.get("during", {}))
        return 0

    def unit(handle, out, channel):
        pointer_write(out, ct.c_int16, state["unit"])
        return 0

    fake = FakeLibrary(
        {
            "TLPMX_init": lambda *_: 0,
            "TLPMX_identificationQuery": identity,
            "TLPMX_getSensorInfo": sensor,
            "TLPMX_getWavelength": wavelength,
            "TLPMX_setWavelength": lambda h, value, ch: state["writes"].append(value) or 0,
            "TLPMX_getPowerUnit": unit,
            "TLPMX_measPower": power,
            "TLPMX_close": lambda *_: 0,
        }
    )
    device = PowerMeterAdapter(ConnectionConfig("USB::pm", "thorlabs.pm100d", "tlpmx"), fake)
    device.identify()
    device.refresh_capabilities()
    yield device, state
    device.close()


def test_verified_wavelength_not_requested_value_is_recorded(meter):
    device, state = meter
    result = device.apply(DeviceCommand("wavelength", {"value": 1551}))
    assert result.outcome == "partial" and result.readback == 1550
    assert state["writes"] == [1551]
    assert device.acquire(AcquisitionRequest()).configuration["wavelength"]["value"] == 1550
    state["wavelength"] = 1540
    assert device.acquire(AcquisitionRequest()).configuration["wavelength"]["value"] == 1540


@pytest.mark.parametrize(
    "change,code",
    [
        ({"serial": b"SENSOR2"}, "sensor_changed"),
        ({"unit": 7}, "unknown_unit"),
        ({"during": {"serial": b"SENSOR2"}}, "sensor_changed"),
        ({"during": {"wavelength": 1500}}, "configuration_changed"),
        ({"during": {"unit": 1}}, "configuration_changed"),
    ],
)
def test_probe_or_measurement_change_rejects_frame(meter, change, code):
    device, state = meter
    state.update(change)
    with pytest.raises(DeviceError) as exc:
        device.acquire(AcquisitionRequest())
    assert exc.value.code == code and not state["writes"]
