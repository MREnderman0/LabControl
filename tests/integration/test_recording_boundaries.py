"""Exercise read ownership and disk isolation with mock workers and private storage."""

import json
import threading
import time
from pathlib import Path

import pytest

from lab_control.application.config import ConnectionConfig
from lab_control.application.monitor_timing import workspace_timing
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.instruments import AcquisitionRequest, DeviceError, ValidationError
from lab_control.storage.recording import (
    DEFAULT_BUFFER_BYTES,
    check_frame_capacity,
    read_frames,
    reservation_bytes,
)

REQUEST = AcquisitionRequest("waveform", points=16)


def wait_for(predicate):
    deadline = time.monotonic() + 8
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def connect(runtime, name="scope"):
    key = runtime.add(ConnectionConfig("mock://" + name, "rs.rtm3004", "mock"))
    runtime.connect(key).result(5)
    return key


def fail_second(runtime, key, code, entered, release):
    adapter = runtime.sessions.sessions[key].adapter
    original = adapter.acquire
    calls = 0

    def read(request):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            assert release.wait(8)
            raise DeviceError("failed second read", code)
        return original(request)

    adapter.acquire = read
    runtime.monitoring.start(key, (REQUEST,), interval=0.05, recording=True)
    return runtime.monitoring.tasks[key].recorder


@pytest.mark.parametrize("stop", ["recording", "monitor", "close"])
def test_failed_reserved_tail_is_not_a_clean_stop(tmp_path, stop):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        key = connect(runtime)
        entered, release = threading.Event(), threading.Event()
        mon = runtime.monitoring
        rec = fail_second(runtime, key, "timeout", entered, release)
        try:
            assert entered.wait(5)
            if stop == "monitor":
                mon.stop(key)
            elif stop == "recording":
                mon.set_recording(key, False)
            else:
                closer = threading.Thread(target=mon.close)
                closer.start()
                wait_for(lambda: mon.closing)
        finally:
            release.set()
        rec.finished.result(12)
        if stop == "close":
            closer.join(8)
            assert not closer.is_alive()
        summary = json.loads((rec.raw_folder / "summary.json").read_text(encoding="utf-8"))
        assert not summary["complete"] and summary["committed"] == 1
        assert summary["gap_count"] == 1 and summary["last_gap"]["stopped_at"]
        assert summary["stop_code"] == "timeout" and summary["stop_reason"] == "failed second read"


@pytest.mark.parametrize("code", ["monitor_no_signal", "configuration_changed"])
def test_resumed_invalid_interval_discloses_gap(tmp_path, code):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        key = connect(runtime)
        release = threading.Event()
        release.set()
        rec = fail_second(runtime, key, code, threading.Event(), release)
        wait_for(lambda: rec.committed >= 2)
        runtime.monitoring.stop(key).result(10)
        state = rec.snapshot()
        assert state["gap_count"] == 1 and not state["complete"]
        assert state["configuration_discards"] == int(code == "configuration_changed")
        frames = list(read_frames(Path(rec.segments.paths[0])))
        gap = frames[1]["configuration"]["_acquisition_gap"]
        assert gap["started_at"] and gap["resumed_at"] and gap["code"] == code


def test_slow_gap_journal_cannot_block_another_device(tmp_path, monkeypatch):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        a, b = connect(runtime, "a"), connect(runtime, "b")
        entered, release = threading.Event(), threading.Event()
        original = Path.open

        def delayed_open(path, *args, **kwargs):
            if path.name == "acquisition-events.jsonl":
                entered.set()
                assert release.wait(10)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", delayed_open)
        ready = threading.Event()
        ready.set()
        mon = runtime.monitoring
        mon.start(b, (REQUEST,), interval=0.05)
        try:
            fail_second(runtime, a, "monitor_no_signal", threading.Event(), ready)
            assert entered.wait(5)
            sequence = mon.tasks[b].sequence
            wait_for(lambda: mon.tasks[b].sequence >= sequence + 2)
        finally:
            release.set()
        mon.stop(a).result(10)
        mon.stop(b).result(10)


def test_legacy_interval_only_throttles_explicit_calls(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        key = connect(runtime)
        runtime.repository.save_workspace(
            f"monitor-timing/general/{key}", {"interval": 0.1, "record_interval": 60}
        )
        timing = workspace_timing(runtime, key, "general", {}, {})
        assert timing["record_interval"] is None and timing["interval"] == 0.1
        paths = runtime.sessions.start_acquisition(
            key, REQUEST, interval=0.02, count=3, record_interval=30
        ).result(10)
        raw = Path(paths[0]).parent
        summary = json.loads((raw / "summary.json").read_text(encoding="utf-8"))
        end = json.loads((raw / "acquisition-events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        for state in (summary, end):
            assert state["complete"] and state["record_interval"] == 30
            assert state["acquired"] == 3 and state["planned_saves"] == state["committed"] == 1


def test_large_frame_preflight_distinguishes_capacity_from_backlog():
    request = AcquisitionRequest("waveform", (1, 2), 2_100_000)
    check_frame_capacity(request)
    assert 67_200_000 <= reservation_bytes(request) < DEFAULT_BUFFER_BYTES
    with pytest.raises(ValidationError, match="单帧.*通道.*点"):
        check_frame_capacity(AcquisitionRequest("waveform", (1, 2, 3), 4_000_000))
