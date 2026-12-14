"""Checks and previews may open a transport, but must never change its mode."""

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from lab_control.application.runtime import ApplicationRuntime
from lab_control.cli.main import main
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.domain.instruments import Measurement, Quality


def run_cli(tmp_path, capsys, *args, adapter="rs.rtm3004"):
    code = main(
        ["--home", str(tmp_path), "--mock", "--resource", "mock://cli/test", "--adapter", adapter, *args]
    )
    value = json.loads(capsys.readouterr().out)
    report = json.loads(Path(value["report"]).read_text(encoding="utf-8")) if "report" in value else {}
    return code, value, report


@pytest.mark.parametrize(
    "action", ["identity", "status", "capabilities", "refresh-capabilities", "test", "set"]
)
def test_no_setup_auto_record_or_remote_release_on_inspection(action, tmp_path, monkeypatch, capsys):
    params = tmp_path / "input.json"
    params.write_text('{"value":0.002}', encoding="utf-8")
    extra = ["timebase", "--parameters", str(params)] if action == "set" else []
    calls = []
    for name in ("prepare_acquisition", "release_control", "apply"):
        monkeypatch.setattr(
            SimulatedInstrument, name, lambda *args, name=name: calls.append(name), raising=False
        )
    monkeypatch.setattr(ApplicationRuntime, "_record_after_connect", lambda *_: calls.append("auto_record"))
    code, response, report = run_cli(tmp_path, capsys, action, *extra)
    assert not calls
    if action == "set":
        assert code == 2 and response["code"] == "confirmation_required"
        assert report["preview"] == response["preview"]
    else:
        assert code == 0


@pytest.mark.parametrize("adapter", ["keithley.2231a", "itech.it6322"])
@pytest.mark.parametrize("action", ["test", "status"])
def test_channel_selector_is_not_a_readonly_operation(tmp_path, capsys, monkeypatch, adapter, action):
    monkeypatch.setattr(ApplicationRuntime, "connect", lambda *a, **kw: pytest.fail("must not connect"))
    code, response, _ = run_cli(tmp_path, capsys, action, adapter=adapter)
    assert code == 2 and response["code"] == "readonly_unavailable"


def test_readonly_refuses_identity_that_requires_panel_change(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ApplicationRuntime, "connect", lambda *a, **kw: pytest.fail("must not connect"))
    code, response, _ = run_cli(tmp_path, capsys, "identity", adapter="gwinstek.gpd4303s")
    assert code == 2 and response["code"] == "readonly_unavailable"


def test_authorized_stream_keeps_preparation_but_overload_is_incomplete(tmp_path, capsys, monkeypatch):
    calls = []
    original = SimulatedInstrument.acquire

    def overloaded(self, request):
        frame = original(self, request)
        sample = Measurement(
            "temperature", "°C", np.array([]), 101, quality=Quality.OVERLOAD, metadata={"display_value": "OL"}
        )
        return replace(frame, measurements=(sample,))

    monkeypatch.setattr(SimulatedInstrument, "acquire", overloaded)
    monkeypatch.setattr(
        SimulatedInstrument, "prepare_acquisition", lambda self: calls.append("prepare"), raising=False
    )
    code, response, report = run_cli(
        tmp_path,
        capsys,
        "stream",
        "--count",
        "2",
        "--channels",
        "101",
        "--interval",
        "0.05",
        "--confirm",
        adapter="keithley.2701",
    )
    assert calls == ["prepare"] and code == 2
    for item in (response, report):
        assert item["paths"] and item["committed"] == 2
        assert item["recording_status"] == "complete" and item["analysis_state"] == "complete"
        assert not item["complete"] and item["overload_counts"] == {"101": 2}


@pytest.mark.parametrize("preview", [True, False])
def test_cleanup_failure_is_published_once_and_preserves_primary_error(
    tmp_path, capsys, monkeypatch, preview
):
    def failed(self):
        raise OSError("mock cleanup failed")

    monkeypatch.setattr(
        SimulatedInstrument, "close_local" if preview else "release_control", failed, raising=False
    )
    params = tmp_path / "input.json"
    params.write_text('{"value":0.002}', encoding="utf-8")
    command = (
        ["set", "timebase", "--parameters", str(params)] if preview else ["acquire", "--kind", "waveform"]
    )
    code, response, report = run_cli(tmp_path, capsys, *command)
    assert code == 2
    assert len(list(tmp_path.rglob("reports/*.json"))) == 1
    for item in (response, report):
        assert item["code"] == ("confirmation_required" if preview else "cleanup_failed")
        assert "mock cleanup failed" in str(item["cleanup_errors"])
        assert item["device_final_state"] == "unknown"
