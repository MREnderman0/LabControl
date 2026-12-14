"""A missing acquisition frame never abandons an authorized continuous task."""

import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lab_control.application.config import ConnectionConfig
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand, DeviceError
from lab_control.storage.recording import read_frames


def wait_for(predicate, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("Recovery did not reach expected state")


@pytest.mark.parametrize(
    "adapter", ["joinwit.jw8105", "rigol.dsa815", "rs.rtm3004", "gwinstek.gpd4303s", "pico.6404e"]
)
def test_monitoring_reconnects_same_asset_and_continues_same_recording(tmp_path, adapter):
    config = ConnectionConfig("mock://recovery", adapter, "mock")
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        created = []

        def factory(selected):
            assert selected == config
            result = SimulatedInstrument(selected)
            original = result.acquire
            calls = 0

            def acquire(request):
                nonlocal calls
                calls += 1
                if len(created) == 1 and calls == 2:
                    raise DeviceError("temporary cable outage", "timeout")
                return original(request)

            result.acquire = acquire
            result.apply = lambda _command: pytest.fail("Recovery must not replay controls")
            created.append(result)
            return result

        runtime.sessions.factory = factory
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.monitoring.start(
            device,
            (AcquisitionRequest("scalar", points=1),),
            interval=0.05,
            record_interval=None,
            recording=True,
        )
        task = runtime.monitoring.tasks[device]
        recorder = task.recorder
        wait_for(lambda: len(created) == 2 and task.sequence >= 4)
        assert task.running and task.recording and task.recorder is recorder
        assert created[0].closed
        assert runtime.sessions.sessions[device].config == config
        runtime.monitoring.stop(device).result(10)
        frames = [f for p in recorder.segments.paths for f in read_frames(Path(p))]
        assert len(frames) >= 4
        gaps = [
            f["configuration"]["_acquisition_gap"] for f in frames if "_acquisition_gap" in f["configuration"]
        ]
        assert len(gaps) == 1 and gaps[0]["attempts"] == 1
        assert all(m["quality"] == "simulated" for f in frames for m in f["measurements"])
        events = [
            json.loads(line)
            for line in (recorder.raw_folder / "acquisition-events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert [e["event"] for e in events] == ["acquisition_interrupted", "acquisition_resumed"]
        assert events[-1]["resumed_at"] == recorder.snapshot()["last_gap"]["resumed_at"]
        assert recorder.snapshot()["gap_count"] == 1 and not recorder.snapshot()["complete"]
        assert not runtime.sessions.sessions[device].controls_locked


def hold_second_read(adapter, error):
    entered, release = threading.Event(), threading.Event()
    acquire = adapter.acquire

    def read(request):
        if adapter.sample_index == 1 and not entered.is_set():
            entered.set()
            assert release.wait(8), "test did not release in-flight read"
            if error:
                raise DeviceError("in-flight read failed", error)
        return acquire(request)

    adapter.acquire = read
    return entered, release


@pytest.mark.parametrize("rename", [False, True])
def test_recovery_after_recording_stops_never_writes_finished_folder(tmp_path, rename):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(ConnectionConfig("mock://closed", "rigol.dg5504pro", "mock"))
        runtime.connect(device).result(4)
        monitor.start(device, (AcquisitionRequest("waveform", points=32),), interval=0.05, recording=True)
        task = monitor.tasks[device]
        recorder = task.recorder
        wait_for(lambda: recorder.committed >= 2)
        monitor.set_recording(device, False)
        recorder.finished.result(12)
        assert task.running and not task.recording
        destination = recorder.folder
        if rename:
            destination = recorder.folder.rename(recorder.folder.with_name("closed"))
        previous = {p.name: p.read_bytes() for p in destination.rglob("*") if p.is_file()}
        original = runtime.sessions.sessions[device].adapter
        sequence = task.sequence

        def timeout(request):
            raise DeviceError("timeout after recording", "timeout")

        original.acquire = timeout
        wait_for(lambda: original.closed and task.recovery is None and task.sequence > sequence)
        assert task.running and not task.error
        assert previous == {p.name: p.read_bytes() for p in destination.rglob("*") if p.is_file()}


@pytest.mark.parametrize("before_stop", [0, 1])
def test_setup_pause_ends_recording_and_watch_requires_explicit_restart(tmp_path, before_stop):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(ConnectionConfig("mock://occupied", "joinwit.jw8105", "mock"))
        runtime.connect(device).result(4)
        adapter = runtime.sessions.sessions[device].adapter
        request = AcquisitionRequest("scalar", quantity="power", points=1)
        read, calls = adapter.acquire, []

        def blocked(req):
            calls.append(req)
            if len(calls) > before_stop:
                raise DeviceError("input not confirmed", "acquisition_setup_blocked")
            return read(req)

        adapter.acquire = blocked
        monitor.start(device, (request,), interval=0.05, recording=True, record_interval=None)
        task = monitor.tasks[device]
        wait_for(lambda: task.occupancy_released and task.recorder.finished.done(), timeout=12)
        summary = json.loads((task.recorder.raw_folder / "summary.json").read_text(encoding="utf-8"))
        assert summary["committed"] == before_stop and not summary["complete"]
        assert summary["recording_status"] == ("partial" if before_stop else "failed")
        assert summary["stop_code"] == task.stop_code == "acquisition_setup_blocked"
        assert "input not confirmed" in summary["stop_reason"]
        assert "input not confirmed" in monitor.recording_results_since(0)[-1]["error"]
        assert "input not confirmed" in (task.recorder.folder / "记录说明.txt").read_text(
            encoding="utf-8-sig"
        )
        revision = monitor.stop_revision(device)
        for _ in range(10):
            monitor.sync_watch(device, (request,), 20, "interval", revision)
            assert monitor.tasks[device] is task and not task.running
        assert len(calls) == before_stop + 1
        adapter.acquire = read
        monitor.start(device, (request,), interval=0.05)
        wait_for(lambda: monitor.tasks[device].sequence >= 1)
        assert not monitor.tasks[device].stop_code


def test_identical_start_and_refresh_keep_inflight_recording_frame(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(ConnectionConfig("mock://duplicate", "joinwit.jw8105", "mock"))
        runtime.connect(device).result(4)
        adapter = runtime.sessions.sessions[device].adapter
        entered, release = hold_second_read(adapter, None)
        request = AcquisitionRequest("scalar", quantity="power", points=1)
        monitor.start(device, (request,), interval=0.05, recording=True, record_interval=None)
        task = monitor.tasks[device]
        try:
            assert entered.wait(5)
            rev = task.request_revision
            monitor.start(device, (request,), interval=0.1, recording=True, record_interval=None)
            monitor.replace_requests(device, (request,))
            assert task.request_revision == rev
        finally:
            release.set()
        wait_for(lambda: task.sequence >= 3)
        monitor.stop(device).result(12)
        assert task.recorder.committed == adapter.sample_index == task.sequence


def test_genuine_request_change_marks_discarded_frame_in_recording(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(ConnectionConfig("mock://changed", "joinwit.jw8105", "mock"))
        runtime.connect(device).result(4)
        adapter = runtime.sessions.sessions[device].adapter
        entered, release = hold_second_read(adapter, None)
        request = AcquisitionRequest("scalar", quantity="power", points=1)
        monitor.start(device, (request,), interval=0.05, recording=True, record_interval=None)
        task = monitor.tasks[device]
        try:
            assert entered.wait(5)
            monitor.replace_requests(device, (replace(request, channels=(2,)),))
        finally:
            release.set()
        wait_for(lambda: task.sequence >= 3)
        monitor.stop(device).result(12)
        summary = json.loads((task.recorder.raw_folder / "summary.json").read_text(encoding="utf-8"))
        assert summary["discarded_frames"] == 1 and not summary["complete"]
        assert summary["committed"] + 1 == adapter.sample_index


def test_blocked_statistics_does_not_hold_monitor_lock_or_stall_peers(tmp_path, monkeypatch):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        first, peer = (
            runtime.add(ConnectionConfig("mock://" + name, "joinwit.jw8105", "mock"))
            for name in ("slow", "peer")
        )
        for device in (first, peer):
            runtime.connect(device).result(4)
        request = AcquisitionRequest("scalar", quantity="power", points=1)
        entered, release = threading.Event(), threading.Event()
        write = runtime.repository.audit

        def delayed(event, **details):
            if event == "pipeline_statistics" and details.get("device_id") == first:
                entered.set()
                release.wait(8)
            return write(event, **details)

        monkeypatch.setattr(runtime.repository, "audit", delayed)
        monitor.start(peer, (request,), interval=0.05)
        monitor.start(first, (request,), interval=0.05)
        try:
            assert entered.wait(4)
            sequence = monitor.tasks[peer].sequence
            wait_for(lambda: monitor.tasks[peer].sequence >= sequence + 2, timeout=3)
            assert monitor.snapshots()[peer]["running"]
        finally:
            release.set()


@pytest.mark.parametrize("update", ["replace", "append", "clear_then_select"])
def test_revised_request_recovers_latest_channels_in_same_recording(tmp_path, update):
    config = ConnectionConfig("mock://power", "joinwit.jw8105", "mock")
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(config)
        runtime.connect(device).result(3)
        session = runtime.sessions.sessions[device]
        original = session.adapter
        error_code = "connection_failed" if update == "append" else "timeout"
        entered, release = hold_second_read(original, error_code)
        initial = AcquisitionRequest("scalar", channels=(9, 10), points=1, quantity="power")
        latest = replace(initial, channels=(9, 10, 11))
        peer = runtime.add(replace(config, resource="mock://peer"))
        runtime.connect(peer).result(3)
        monitor.start(peer, (initial,), interval=0.05)
        monitor.start(device, (initial,), interval=0.05, record_interval=None, recording=True)
        task = monitor.tasks[device]
        try:
            assert entered.wait(5)
            recorder = task.recorder
            peer_sequence = monitor.tasks[peer].sequence
            if update == "append":
                monitor.start(
                    device, (replace(initial, channels=(11,)),), interval=0.05, record_interval=None
                )
            elif update == "clear_then_select":
                monitor.replace_requests(device, ())
            else:
                monitor.replace_requests(device, (replace(initial, channels=(9,)),))
                monitor.replace_requests(device, (latest,))
            wait_for(lambda: monitor.tasks[peer].sequence > peer_sequence)
        finally:
            release.set()
        if update == "clear_then_select":
            wait_for(lambda: (task.recovery and task.recovery.ready) or not task.running)
            assert task.running and task.sequence == 1
            monitor.replace_requests(device, (latest,))
        wait_for(lambda: task.sequence >= 3 or not task.running)
        assert original.closed and task.running and task.recording
        assert task.recorder is recorder and recorder is not None
        monitor.stop(device).result(10)
        frames = [frame for path in recorder.segments.paths for frame in read_frames(Path(path))]
        assert len(frames) >= 3
        assert [m["channel"] for m in frames[0]["measurements"]] == [9, 10]
        assert all([m["channel"] for m in frame["measurements"]] == [9, 10, 11] for frame in frames[1:])
        assert [i for i, frame in enumerate(frames) if "_acquisition_gap" in frame["configuration"]] == [1]
        gap = frames[1]["configuration"]["_acquisition_gap"]
        assert gap["last_valid_at"] == frames[0]["timestamp"]
        assert gap["attempts"] == 1 and gap["code"] == error_code
        events = (recorder.raw_folder / "acquisition-events.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["event"] for line in events] == [
            "acquisition_interrupted",
            "acquisition_resumed",
        ]


@pytest.mark.parametrize(
    "adapter,quantity,action",
    [
        ("joinwit.jw8105", "power", "stop"),
        ("joinwit.jw8105", "power", "replace_success"),
        ("keysight.53220a", "frequency", "watch_disconnect"),
    ],
)
def test_inflight_revision_respects_stop_success_and_watch_updates(tmp_path, adapter, quantity, action):
    config = ConnectionConfig("mock://revision", adapter, "mock")
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monitor = runtime.monitoring
        device = runtime.add(config)
        runtime.connect(device).result(3)
        original = runtime.sessions.sessions[device].adapter
        entered, release = hold_second_read(original, None if action == "replace_success" else "disconnected")
        initial = AcquisitionRequest("scalar", channels=(1,), points=1, quantity=quantity)
        latest = replace(initial, channels=(2,))
        if action == "watch_disconnect":
            monitor.sync_watch(device, (initial,), 0.5, "interval", monitor.stop_revision(device))
        else:
            monitor.start(device, (initial,), interval=0.05)
        task = monitor.tasks[device]
        try:
            assert entered.wait(5)
            if action == "watch_disconnect":
                monitor.sync_watch(device, (latest,), 0.5, "interval", monitor.stop_revision(device))
            else:
                monitor.replace_requests(device, (latest,))
            if action == "stop":
                stopped = monitor.stop(device)
        finally:
            release.set()
        if action == "stop":
            stopped.result(5)
            assert not original.closed and not task.running and task.recovery is None
            assert task.sequence == 1
        else:
            wait_for(lambda: task.sequence >= 2 or not task.running)
            assert task.running and original.closed == (action == "watch_disconnect")
            assert task.frames[("scalar", quantity)].request.channels == latest.channels
            assert all(
                f.request.channels == latest.channels for f in task.frame_history[("scalar", quantity)]
            )


def test_unavailable_device_keeps_retrying_until_user_stop_without_affecting_peer(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://target", "rigol.dg5504pro", "mock")
        target = runtime.add(config)
        runtime.connect(target).result(3)
        peer_config = replace(config, resource="mock://peer")
        peer = runtime.add(peer_config)
        runtime.connect(peer).result(3)
        old = runtime.sessions.sessions[target].adapter
        old.acquire = lambda _request: (_ for _ in ()).throw(DeviceError("gone", "disconnected"))
        attempts = []

        def unavailable(selected):
            attempts.append(time.monotonic())
            raise DeviceError("still unplugged", "connection_failed")

        runtime.sessions.factory = unavailable
        request = AcquisitionRequest("waveform", points=32)
        runtime.monitoring.start(peer, (request,), interval=0.05)
        runtime.monitoring.start(target, (request,), interval=0.05, recording=True)
        task = runtime.monitoring.tasks[target]
        wait_for(lambda: len(attempts) >= 3)
        assert task.running and task.recording and not task.recorder.binary_done
        assert runtime.monitoring.snapshots()[target]["recovering"]
        assert runtime.monitoring.tasks[peer].sequence > 3
        runtime.monitoring.stop(target).result(10)
        stopped = len(attempts)
        time.sleep(0.1)
        assert len(attempts) == stopped and not task.recovery_pending
        assert not runtime.sessions.sessions[target].monitoring
        assert not runtime.sessions.sessions[target].controls_locked


def test_stop_during_identity_read_never_resumes_acquisition(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://stop-recovery", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.sessions.sessions[device].adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("gone", "timeout")
        )
        entered, release = threading.Event(), threading.Event()
        created = []

        def factory(selected):
            result = SimulatedInstrument(selected)
            identity = result.identify

            def identify():
                entered.set()
                assert release.wait(3)
                return identity()

            result.identify = identify
            result.acquire = lambda _r: pytest.fail("User stop must win")
            created.append(result)
            return result

        runtime.sessions.factory = factory
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),), interval=0.05)
        try:
            assert entered.wait(3)
            stopped = runtime.monitoring.stop(device)
            assert not stopped.done()
            task = runtime.monitoring.tasks[device]
            assert runtime.monitoring.snapshots()[device]["stopping"]
            with pytest.raises(DeviceError) as caught:
                runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),))
            assert caught.value.code == "task_busy"
            assert runtime.monitoring.tasks[device] is task
        finally:
            release.set()
        stopped.result(5)
        assert created[0].closed
        assert not runtime.monitoring.tasks[device].running


@pytest.mark.parametrize("code", ["timeout", "disconnected", "parse_error"])
def test_direct_recording_recovers_without_resetting_count_or_destination(tmp_path, code):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://direct", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        session = runtime.sessions.sessions[device]
        session.adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("temporary read failure", code)
        )
        paths = runtime.sessions.start_acquisition(
            device, AcquisitionRequest("waveform", points=32), count=3, interval=0.01
        ).result(10)
        frames = [f for p in paths for f in read_frames(Path(p))]
        assert len(frames) == 3
        assert frames[0]["configuration"]["_acquisition_gap"]["code"] == code
        assert session.state == "connected" and not session.controls_locked


def test_identity_conflict_is_fatal_and_uncertain_control_is_never_replayed(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://identity", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        session = runtime.sessions.sessions[device]
        session.adapter.acquire = lambda _r: (_ for _ in ()).throw(DeviceError("gone", "timeout"))

        def wrong_device(selected):
            result = SimulatedInstrument(selected)
            result.identity = replace(result.identity, serial="wrong instrument")
            return result

        runtime.sessions.factory = wrong_device
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),), interval=0.05)
        wait_for(lambda: not runtime.monitoring.tasks[device].running)
        assert "身份" in runtime.monitoring.tasks[device].error
        assert runtime.monitoring.tasks[device].sequence == 0
        runtime.monitoring.stop(device).result(5)
        with pytest.raises(DeviceError):
            runtime.sessions.submit(device, "apply", DeviceCommand("output", {"value": True}))


def test_error_event_before_future_completion_does_not_pause_monitor(tmp_path):
    """Real VISA reproduced this window between degraded and Future completion."""
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://event-race", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        session = runtime.sessions.sessions[device]
        session.adapter.acquire = lambda _r: (_ for _ in ()).throw(DeviceError("gone", "timeout"))
        entered, release = threading.Event(), threading.Event()

        def hold_failed_worker(event):
            if event["event"] == "error" and event.get("operation") == "acquire":
                entered.set()
                assert release.wait(5)

        runtime.sessions.subscribe(hold_failed_worker)
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),), interval=0.05)
        task = runtime.monitoring.tasks[device]
        try:
            assert entered.wait(3)
            with runtime.monitoring.lock:
                runtime.monitoring._tick()
                assert task.running and not task.error
                runtime.monitoring.set_recording(device, False)
        finally:
            release.set()
        wait_for(lambda: task.sequence >= 2)
        assert task.running and not task.error


def test_invalid_recovery_frame_cannot_end_gap_or_reach_recording(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://invalid-recovery", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.sessions.sessions[device].adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("gone", "timeout")
        )
        attempts = []

        def factory(selected):
            result = SimulatedInstrument(selected)
            attempts.append(result)
            original = result.acquire
            if len(attempts) == 1:

                def invalid(request):
                    batch = original(request)
                    return replace(
                        batch,
                        measurements=(replace(batch.measurements[0], values=[float("nan")], axis=None),),
                    )

                result.acquire = invalid
            return result

        runtime.sessions.factory = factory
        runtime.monitoring.start(
            device, (AcquisitionRequest("waveform", points=32),), interval=0.05, recording=True
        )
        task = runtime.monitoring.tasks[device]
        wait_for(lambda: task.sequence >= 2)
        runtime.monitoring.stop(device).result(10)
        frames = [f for p in task.recorder.segments.paths for f in read_frames(Path(p))]
        assert len(attempts) == 2
        assert frames[0]["configuration"]["_acquisition_gap"]["failed_reads"] == 2
        events = [
            json.loads(line)["event"]
            for line in (task.recorder.raw_folder / "acquisition-events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert events.count("acquisition_resumed") == 1


def test_uncertain_recovery_initialization_is_never_replayed(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://initialization", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.sessions.sessions[device].adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("gone", "timeout")
        )
        attempts = []

        def factory(selected):
            result = SimulatedInstrument(selected)

            def prepare():
                attempts.append(1)
                raise DeviceError("format write uncertain", "timeout")

            result.prepare_acquisition = prepare
            return result

        runtime.sessions.factory = factory
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),), interval=0.05)
        task = runtime.monitoring.tasks[device]
        wait_for(lambda: not task.running)
        runtime.monitoring.stop(device).result(5)
        assert len(attempts) == 1 and "初始化" in task.error


def test_gap_journal_failure_cleans_up_once_and_keeps_scheduler_alive(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://journal", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.monitoring.start(
            device, (AcquisitionRequest("waveform", points=32),), interval=0.05, recording=True
        )
        task = runtime.monitoring.tasks[device]
        wait_for(lambda: task.sequence >= 1)
        # A directory at the event path models a durable-write failure.
        (task.recorder.raw_folder / "acquisition-events.jsonl").mkdir()
        runtime.sessions.sessions[device].adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("gone", "timeout")
        )
        wait_for(lambda: not task.running and task.recovery is None)
        runtime.monitoring.stop(device).result(10)
        assert runtime.monitoring.thread.is_alive()
        assert task.recorder.error and "缺口" in task.error


def test_stop_recording_during_outage_preserves_monitoring_intent(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://record-stop", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        runtime.sessions.sessions[device].adapter.acquire = lambda _r: (_ for _ in ()).throw(
            DeviceError("gone", "timeout")
        )
        original_factory = runtime.sessions.factory
        runtime.sessions.factory = lambda _c: (_ for _ in ()).throw(
            DeviceError("offline", "connection_failed")
        )
        runtime.monitoring.start(
            device, (AcquisitionRequest("waveform", points=32),), interval=0.05, recording=True
        )
        task = runtime.monitoring.tasks[device]
        wait_for(lambda: task.recovery and task.recovery.attempts >= 1)
        runtime.monitoring.set_recording(device, False)
        wait_for(lambda: task.recorder.binary_done)
        runtime.sessions.factory = original_factory
        wait_for(lambda: task.sequence >= 2)
        assert task.running and not task.recording and task.recorder.received == 0


def test_single_read_does_not_turn_into_continuous_recovery(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        config = ConnectionConfig("mock://once", "rigol.dg5504pro", "mock")
        device = runtime.add(config)
        runtime.connect(device).result(3)
        session = runtime.sessions.sessions[device]
        original = session.adapter
        original.acquire = lambda _r: (_ for _ in ()).throw(DeviceError("late", "timeout"))
        runtime.sessions.factory = lambda _c: pytest.fail("Single read must not reconnect")
        runtime.monitoring.start(device, (AcquisitionRequest("waveform", points=32),), once=True)
        wait_for(lambda: not runtime.monitoring.tasks[device].running)
        assert session.adapter is original and not session.recovery
