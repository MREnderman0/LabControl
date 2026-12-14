"""Live-state, readback, source validation and recording quality on isolated mocks."""

import threading
import time

import pytest

from lab_control.application.agents import metrics as metric_tasks
from lab_control.application.agents.policy import INTERNAL_CLIENT as CLIENT
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.devices.pangu_kt616r.tests.test_workspace import (
    ADAPTER_ID,
    InputBanks,
    RecorderAdapter,
)
from lab_control.storage.layout import raw_folder
from lab_control.storage.metric_results import MetricStore

from .test_agent_collaboration import wait_task
from .test_agent_finite_capture import finite as finite
from .test_agent_recording_status import REQUEST
from .test_agent_recording_status import pt100 as pt100
from .test_monitoring_timing import wait_for


@pytest.mark.parametrize("outcome", ["cancel", "resume", "failure"])
def test_explicit_connection_reactivates_retry_and_tracks_deferred_start(tmp_path, outcome, monkeypatch):
    config = ConnectionConfig("mock://deferred", ADAPTER_ID, "mock", options=("float_order=ABCD", "unit=°C"))
    wire = InputBanks()
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = lambda cfg: RecorderAdapter(cfg, wire)
        device = app.add(config)
        app.connections.request(device, configure=False).result(5)
        app.connections.disconnect(device).result(5)
        assert device in app.connections.suppressed_devices()
        app.record_on_connect[device] = ADAPTER_ID
        wire.empty = True
        service = app.agent
        grant = service.grant_all_devices()[0]
        opened = wait_task(service, CLIENT, grant, service.connect_device(CLIENT, grant, device, "open"))
        status = opened["result"]["record_on_connect"]
        assert status["state"] == "waiting_for_inputs" and status["pending"] and not status["active"]
        task_id = status["task_id"]
        session = app.sessions.sessions[device]
        assert session.connection_managed and device not in app.connections.suppressed_devices()
        assert app.connections.snapshots()[device]["phase"] == "online"
        assert session.reconnect_admission is not None
        (pending,) = service.get_live_state(CLIENT, grant)["tasks"]
        assert pending["id"] == task_id and pending["phase"] == "waiting_for_inputs"
        restricted = service.policy.create_grant(
            CLIENT, [device], ["view", "stop"], channels=[1], operations=[], limits={}, asset_confirmed=True
        )
        assert not service.get_live_state(CLIENT, restricted)["tasks"]
        with pytest.raises(DeviceError):
            service.stop_task(CLIENT, restricted, task_id, "denied")

        if outcome == "cancel":
            stopped = service.stop_task(CLIENT, grant, task_id, "stop")
            assert wait_task(service, CLIENT, grant, stopped)["result"]["cancelled_pending_start"]
            assert service.get_task_status(CLIENT, grant, task_id)["state"] == "cancelled"
        elif outcome == "failure":

            def failed(*args, **kwargs):
                raise DeviceError("failed before writer", "mock_start_failed")

            monkeypatch.setattr(app.monitoring, "start", failed)
        sync = app.monitoring.settings_sync
        sync.enabled = True
        app.monitoring.wake.set()
        wait_for(lambda: device in sync.tasks and sync.tasks[device].batches >= 1)
        wire.empty = False
        previous = app.sessions.readback_frames(device)[1, "input_raw"].received_at
        wait_for(lambda: time.monotonic() > previous)
        sync.request(device)
        app.monitoring.wake.set()
        wait_for(lambda: not session.capability_snapshot.details["acquisition_waiting"])
        if outcome == "cancel":
            app._record_after_connect(device, ADAPTER_ID, resumed=True)
            assert device not in app.monitoring.tasks and session.pending_record_revision is None
        elif outcome == "resume":
            wait_for(lambda: device in app.monitoring.tasks and app.monitoring.tasks[device].recording)
            assert service.get_task_status(CLIENT, grant, task_id)["phase"] == "recording"
            stopped = service.stop_task(CLIENT, grant, task_id, "stop")
            assert wait_task(service, CLIENT, grant, stopped)["state"] == "completed"
        else:
            wait_for(lambda: session.auto_record_error)
            assert service.get_task_status(CLIENT, grant, task_id)["code"] == "record_on_connect_failed"
            reused = wait_task(service, CLIENT, grant, service.connect_device(CLIENT, grant, device, "retry"))
            assert reused["result"]["record_on_connect"]["state"] == "failed"
        disconnected = service.disconnect_device(CLIENT, grant, device, "disconnect")
        assert wait_task(service, CLIENT, grant, disconnected)["state"] == "completed"
        assert device in app.connections.suppressed_devices()


def test_live_poll_and_history_use_per_device_authority_once(pt100, monkeypatch):
    app, service, grant, device, _ = pt100
    task = service.start_monitoring(CLIENT, grant, device, REQUEST, "start", 0.1)
    for i in range(30):
        ended = dict(task, id=f"done-{i}", request_id=f"done-{i}", state="completed")
        service.ledger.insert(ended, str(i))
    calls = []
    main = threading.current_thread()

    def count(instance, name):
        original = getattr(instance, name)

        def wrapped(*a, **kw):
            if threading.current_thread() is main:
                calls.append(name)
            return original(*a, **kw)

        monkeypatch.setattr(instance, name, wrapped)

    count(app.inventory, "all")
    count(app.inventory, "by_id")
    count(service.ledger, "tasks")
    live = service.get_live_state(CLIENT, grant)
    assert [t["id"] for t in live["tasks"]] == [task["id"]]
    assert calls == ["by_id"]
    calls.clear()
    assert service.get_device_state(CLIENT, grant, device)["cached"]
    assert calls == ["by_id"]
    calls.clear()
    page = service.list_tasks(CLIENT, grant, history_offset=10, history_limit=2)
    assert [t["id"] for t in page] == [task["id"], "done-19", "done-18"]
    assert calls.count("by_id") == calls.count("tasks") == 1 and "all" not in calls


def test_listing_reuses_verified_summary_and_isolates_corruption(pt100, monkeypatch):
    app, service, grant, device, _ = pt100
    for i in range(2):
        task = service.start_recording(CLIENT, grant, device, REQUEST, f"record-{i}", 0.1)
        monitor = app.monitoring.tasks[device]
        wait_for(lambda: monitor.recorder and monitor.recorder.committed)
        stop = service.stop_task(CLIENT, grant, task["id"], f"stop-{i}")
        wait_task(service, CLIENT, grant, stop)
    store = service.metrics.store
    first = service.list_recordings(CLIENT, grant, device)
    assert len(first) == 2 and all(v["available"] for v in first)
    second_store = MetricStore(app.repository)
    monkeypatch.setattr(service.metrics, "store", second_store)
    with monkeypatch.context() as patch:
        patch.setattr(second_store, "fingerprint", lambda *_: pytest.fail("unexpected full rehash"))
        second = service.list_recordings(CLIENT, grant, device, limit=1, offset=1)
        assert second[0]["recording_id"] == first[1]["recording_id"]
        assert second[0]["verification"] == "cached"
    path = next(raw_folder(monitor.recorder.folder).glob("segment-*.sqlite3"))
    path.write_bytes(b"incomplete mock database")
    with monkeypatch.context() as patch:
        patch.setattr(metric_tasks, "LIST_VERIFY_BYTES", 0)
        changed = next(v for v in service.list_recordings(CLIENT, grant) if not v["available"])
        assert changed["verification"] == "changed" and changed["code"] == "verification_required"
    values = service.list_recordings(CLIENT, grant)
    assert len(values) == 2 and sum(v["available"] for v in values) == 1
    failed = next(v for v in values if not v["available"])
    assert failed["code"] == "recording_unavailable"
    (selected,) = service.list_recordings(CLIENT, grant, recording_id=failed["recording_id"])
    assert selected["code"] == "recording_unavailable"
    assert not app.repository.record_access.held
    assert store is not service.metrics.store


def test_single_frame_preserves_execution_success_and_labels_missing_channels(pt100):
    _, service, grant, device, meter = pt100
    meter.reply = b"+9.9E37,201INTCHAN"
    task = service.acquire_once(CLIENT, grant, device, REQUEST, "once")
    done = wait_task(service, CLIENT, grant, task)
    assert done["state"] == "completed" and not done["result"]["complete"]
    assert done["result"]["overload_counts"] == {"201": 1}
    assert done["result"]["available_channels"] == [101]


def test_finite_capture_reports_progress_before_completion(finite, monkeypatch):
    app, service, device, grant, request = finite
    adapter = app.sessions.sessions[device].adapter
    original = adapter.run_acquisition
    release = threading.Event()

    def delayed(request, stop):
        for frame in original(request, stop):
            yield frame
            assert release.wait(10)

    monkeypatch.setattr(adapter, "run_acquisition", delayed)
    task = service.start_recording(CLIENT, grant, device, request, "finite")
    try:
        wait_for(lambda: app.sessions.sessions[device].direct_recording.committed)
        current = service.get_task_status(CLIENT, grant, task["id"])
        assert current["state"] == "running" and current["recording"]["committed"] == 1
        assert service.snapshot(active_only=True)["tasks"][0]["recorded_frames"] == 1
    finally:
        release.set()
    done = wait_task(service, CLIENT, grant, task, 20)
    assert done["result"]["recording_status"] == "complete" and done["result"]["frames"] == 62
