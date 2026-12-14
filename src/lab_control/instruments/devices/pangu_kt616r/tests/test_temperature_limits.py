import struct
from dataclasses import replace

import pytest

from lab_control.domain.instruments import AcquisitionRequest, DeviceError

from ..adapter import UNCONFIRMED_FLOAT
from .test_recorder import CONFIG, ORDERS, Banks, RecorderAdapter


@pytest.mark.parametrize("unit,zero", [("K", 0.0), ("°F", -459.67), ("°C", -273.15)])
@pytest.mark.parametrize("order", list(ORDERS))
def test_absolute_zero_is_inclusive_and_bad_second_channel_rejects_entire_frame(unit, zero, order):
    def encoded(value):
        return bytes(struct.pack(">f", value)[i] for i in ORDERS[order])

    config = replace(CONFIG, options=(f"unit={unit}", f"float_order={order}"))
    wire = Banks(floats=encoded(zero) + bytes(60))
    device = RecorderAdapter(config, wire)
    device.identify()
    request = AcquisitionRequest(channels=(1, 2))
    assert device.acquire(request).measurements[0].values[0] == pytest.approx(zero)
    for value in (zero - 0.001, UNCONFIRMED_FLOAT, float("nan")):
        wire.blocks[100] = encoded(zero) + encoded(value) + bytes(56)
        with pytest.raises(DeviceError, match="CH2"):
            device.acquire(request)
