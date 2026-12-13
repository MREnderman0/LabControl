"""Offline interleavings around recording admission, task replacement and navigation."""

import threading
from dataclasses import replace

import pytest

from lab_control.application.config import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceError

from .test_monitoring_timing import connected, intercept_recording, wait_for
from .test_recording_context import streaming_adapter
from .test_session_admission import block_worker
from .test_unified_device_pages import simulated_window

REQUEST = AcquisitionRequest("spectrum")


def test_idle_stop_and_restart_settle_the_previous_waiter_in_one_lock(tmp_path):
    runtime, key = connected(tmp_path)
    with runtime:
        service = runtime.monitoring
        with service.lock:
            service.start(key, (REQUEST,))
            previous = service.tasks[key]
            stopped = service.stop(key)
            service.start(key, (REQUEST,))
            assert stopped.done() and stopped.result() is None
            assert service.tasks[key] is not previous
            runtime.sessions.set_monitoring(key, False, owner=previous)
            assert runtime.sessions.try_submit_idle(key, "acquire", REQUEST, monitor_owner=previous) is None
            assert runtime.sessions.sessions[key].monitoring
        wait_for(lambda: service.tasks[key].sequence > 0)
        service.stop(key).result(3)


def test_disconnect_after_snapshot_cannot_interrupt_peer_or_unlock_replacement(tmp_path, monkeypatch):
    runtime, key = connected(tmp_path)
    with runtime:
        service, sessions = runtime.monitoring, runtime.sessions
        peer = runtime.add(ConnectionConfig("mock://other-scope", "rigol.dsa815", "mock"))
        runtime.connect(peer).result(3)
        service.start(peer, (REQUEST,), interval=0.05)
        service.start(key, (REQUEST,))
        service.stop(key).result(3)
        with service.lock:
            previous = service.tasks[peer].sequence
            stale = sessions.snapshots()
            sessions.disconnect(key)
            with monkeypatch.context() as patch:
                patch.setattr(sessions, "snapshots", lambda: stale)
                service._tick()
            sessions.set_monitoring(key, False)
            with pytest.raises(DeviceError) as failure:
                sessions.set_monitoring(key, True)
            assert failure.value.code == "disconnected"
        runtime.connect(key).result(3)
        with service.lock:
            sessions.set_monitoring(key, True)
            service._tick()
            assert sessions.sessions[key].monitoring
            sessions.set_monitoring(key, False)
        wait_for(lambda: service.tasks[peer].sequence > previous)
        assert service.thread.is_alive()
        service.stop(peer).result(3)


@pytest.mark.parametrize("reject", [False, True])
def test_queued_external_acquisition_reserves_until_io_or_admission_rejection(tmp_path, reject):
    runtime, key = connected(tmp_path)
    with runtime:
        session = runtime.sessions.sessions[key]
        release, blocker = block_worker(session.worker)

        def guard(_session):
            if reject:
                raise DeviceError("revoked", "cancelled")

        try:
            request = runtime.sessions.submit(key, "acquire", REQUEST, before_io=guard)
            with pytest.raises(DeviceError) as busy:
                runtime.monitoring.start(key, (REQUEST,), recording=True)
            assert busy.value.code == "task_busy"
        finally:
            release.set()
            blocker.result(3)
        if reject:
            with pytest.raises(DeviceError, match="revoked"):
                request.result(3)
        else:
            request.result(3)
        assert session.control_pending == session.pending == 0
        assert not session.recording


def test_monitor_owns_acquisition_during_record_preparation_writing_and_drain(tmp_path, monkeypatch):
    runtime, key = connected(tmp_path)
    with runtime:
        service, sessions = runtime.monitoring, runtime.sessions
        preparing, prepared = threading.Event(), threading.Event()
        writing, written = threading.Event(), threading.Event()

        def write(*_args):
            writing.set()
            assert written.wait(10)

        intercept_recording(runtime, write)
        factory = runtime.repository.create_recording

        def prepare(*args, **kwargs):
            preparing.set()
            assert prepared.wait(10)
            return factory(*args, **kwargs)

        def assert_locked():
            task = service.tasks[key]
            # Copying an existing frame's metadata cannot claim a scheduled read.
            for request in (REQUEST, replace(REQUEST, initiate=True, confirmed=True)):
                if task.acquisition_context_id:
                    request = replace(request, consistency="stream", context_id=task.acquisition_context_id)
                with pytest.raises(DeviceError) as busy:
                    sessions.submit(key, "acquire", request)
                assert busy.value.code == "task_busy"
                assert sessions.try_submit_idle(key, "acquire", request) is None

        monkeypatch.setattr(runtime.repository, "create_recording", prepare)
        try:
            future = service.start(key, (REQUEST,), recording=True, background=True, interval=5)
            assert preparing.wait(3)
            assert_locked()
            prepared.set()
            future.result(3)
            assert writing.wait(3)
            assert_locked()
            stopped = service.stop(key)
            assert not stopped.done()
            assert_locked()
        finally:
            prepared.set()
            written.set()
        stopped.result(5)
        assert service.tasks[key].recorder.committed == 1
        assert sessions.sessions[key].control_pending == 0
        sessions.submit(key, "acquire", REQUEST).result(3)


def test_monitor_retains_a_paused_recording_as_an_incomplete_result(tmp_path, monkeypatch):
    runtime, key = connected(tmp_path)
    with runtime:
        service = runtime.monitoring
        factory = runtime.repository.create_recording
        monkeypatch.setattr(
            runtime.repository, "create_recording", lambda *a, **kw: factory(*a, max_bytes=1, **kw)
        )
        service.start(key, (REQUEST,), interval=0.1, recording=True)
        wait_for(lambda: service.recording_results_since(0))
        task = service.tasks[key]
        assert task.running and not task.recording and task.recorder.pause_reason
        assert service.recording_results_since(0)[0]["error"] == task.recorder.pause_reason
        assert service.snapshots()[key]["recording_failures"][0]["committed"] == 0
        service.stop(key).result(5)


def test_stream_export_cannot_introduce_an_undeclared_read_during_recording(tmp_path):
    runtime, key = connected(tmp_path)
    with runtime:
        _, reads = streaming_adapter(runtime, key)
        service = runtime.monitoring
        service.start(key, (REQUEST,), recording=True, interval=1)
        wait_for(lambda: service.tasks[key].sequence > 0)
        with pytest.raises(DeviceError) as failure:
            service.capture_and_export(key, replace(REQUEST, points=2000), "electronic")
        assert failure.value.code == "task_busy"
        service.capture_and_export(key, REQUEST, "electronic").result(3)
        service.stop(key).result(5)
        assert all(request.points == REQUEST.points and request.consistency == "stream" for request in reads)


def test_dashboard_distinguishes_low_disk_space_from_a_paused_partial_recording(qtbot, tmp_path, monkeypatch):
    with simulated_window(qtbot, tmp_path, ["joinwit.jw8105"]) as (window, runtime, devices):
        key = devices["joinwit.jw8105"]
        window.dashboard.refresh()
        card = window.dashboard.cards[key]
        state = dict(binary_done=False, committed=7, converted=7, capacity_warning="low disk space")
        task = dict(running=True, recording=True, recording_state=state)
        with monkeypatch.context() as patch:
            patch.setattr(runtime.monitoring, "snapshots", lambda: {key: task})
            card.refresh()
            assert card.state.text() == "空间预警"
            assert state["capacity_warning"] in card.detail_state.text()
            task["recording"] = False
            state["paused"] = "buffer full"
            card.refresh()
            assert card.state.text() == "记录不完整"
            assert "buffer full" in card.detail_state.text()
            state["binary_done"] = True
            state["pause_reason"] = state.pop("paused")
            card.refresh()
            assert card.state.text() == "记录不完整"
            assert "buffer full" in card.detail_state.text()
            assert "已保存" not in card.detail_state.text()


@pytest.mark.parametrize("model,quantity", [("joinwit.jw8105", "power"), ("kplusk.fxe", "frequency")])
def test_dashboard_focus_and_interval_edit_preserve_independent_recording(qtbot, tmp_path, model, quantity):
    with simulated_window(qtbot, tmp_path, [model]) as (window, runtime, devices):
        key = devices[model]
        window.dashboard.refresh()
        card = window.dashboard.cards[key]
        card.enabled.setChecked(False)
        request = AcquisitionRequest("scalar", channels=(1, 2), quantity=quantity, points=1)
        service = runtime.monitoring
        service.start(key, (request,), record_interval=None, recording=True, interval=0.1)
        task = service.tasks[key]
        recorder = task.recorder
        wait_for(lambda: recorder.committed > 0)
        revision = task.request_revision
        card.interval.setValue(0.2)
        assert task.interval == 0.2 and task.running and task.recording
        card.title.click()
        page = window.stack.currentWidget()
        assert page.channels() == (1, 2)
        assert service.tasks[key] is task and task.recorder is recorder
        assert task.requests == (request,) and task.request_revision == revision
        sequence = recorder.committed
        wait_for(lambda: recorder.committed > sequence)
        card.enabled.setChecked(True)
        card.enabled.setChecked(False)
        assert not task.running
        service.stop(key).result(5)
