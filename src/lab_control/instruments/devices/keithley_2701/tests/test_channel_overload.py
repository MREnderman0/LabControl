"""A scanner overload is a channel status from acquisition through the saved recording."""

import csv
import math
from dataclasses import replace

import pytest

from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import Quality
from lab_control.instruments.registry import build_scpi_adapter
from lab_control.storage.recording import read_frames
from lab_control.ui.pages.monitoring.scan import ScanReadoutCard, ScanTrendPlot

from .test_acquisition import REQUEST
from .test_pt100 import Thermometer


@pytest.mark.parametrize("reply", [b"+9.9E37,104INTCHAN", b"-9.9E37 C,104INTCHAN"])
def test_overload_during_continuous_recording_then_recovery(tmp_path, qtbot, reply):
    meter = Thermometer()
    meter.close = lambda: None
    meter.reply_channel = 104
    meter.state["scan_list"] = "(@104:105)"
    meter.reply = reply
    config = ConnectionConfig("mock://channel-overload", "keithley.2701", "mock", expected_serial="TEST")
    request = replace(REQUEST, channels=(104, 105))
    plot, card = ScanTrendPlot(), ScanReadoutCard(104)
    qtbot.addWidget(plot)
    qtbot.addWidget(card)
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = lambda cfg: build_scpi_adapter(cfg, meter)
        device = app.add(config)
        app.repository.save_workspace(
            f"device-control-state/{device}",
            {"pt100": {"serial": "TEST", "channels": [104, 105], "cards": {"1": meter.serial}}},
        )
        app.connections.request(device, configure=False).result(5)
        app.monitoring.start(device, (request,), interval=0.05, recording=True, record_interval=None)

        def latest():
            return app.monitoring.latest(device, "scalar")

        qtbot.waitUntil(lambda: bool(latest() and latest().sequence >= 2), timeout=5000)
        failed = latest()
        bad, good = failed.batch.measurements
        assert (bad.channel, bad.unit, bad.quality, bad.values.size) == (104, "°C", Quality.OVERLOAD, 0)
        assert bad.metadata["sense_channel"] == 124
        assert good.channel == 105 and good.values.tolist() == [61.8626328]
        assert plot.show_frame(failed, request.channels)
        assert math.isnan(plot.history[104][-1][1]) and plot.history[105][-1][1] == 61.8626328
        card.update_measurement(bad, failed.batch.timestamp)
        assert card.value.text() == "过载"
        assert {s.channel for s in app.monitoring.temperature_window(device) if s.count} == {105}

        meter.reply = None
        qtbot.waitUntil(lambda: latest().batch.measurements[0].quality == Quality.GOOD, timeout=5000)
        recovered = latest()
        assert recovered.session_id == failed.session_id
        assert plot.show_frame(recovered, request.channels) and math.isfinite(plot.history[104][-1][1])
        card.update_measurement(recovered.batch.measurements[0], recovered.batch.timestamp)
        assert "过载" not in card.value.text()
        app.monitoring.stop(device).result(15)
        (segment,) = app.repository.data_root.rglob("segment-*.sqlite3")
        frames = list(read_frames(segment))
        assert len(frames) >= 3
        first, last = frames[0]["measurements"], frames[-1]["measurements"]
        assert [(m["quality"], m["values"].tolist()) for m in first] == [
            ("overload", []),
            ("good", [61.8626328]),
        ]
        assert last[0]["quality"] == "good" and last[0]["values"].tolist() == [61.8626328]
        (csv_file,) = segment.parent.parent.rglob("数据_*.csv")
        with csv_file.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == len(frames)
        ch104 = next(key for key in rows[0] if "104" in key)
        ch105 = next(key for key in rows[0] if "105" in key)
        assert rows[0][ch104] == "" and float(rows[0][ch105]) == 61.8626328
        assert "CH104" in rows[0]["状态"] and "过载" in rows[0]["状态"]
        assert float(rows[-1][ch104]) == 61.8626328
