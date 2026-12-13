"""Exercise the tracker against local monitor transitions, without starting an MCP server."""

from concurrent.futures import Future

import pytest

from .test_agent_collaboration import experiment as experiment
from .test_agent_collaboration import wait_task
from .test_monitoring_timing import wait_for

REQUEST = {"kind": "waveform", "points": 32}


@pytest.mark.parametrize("revoke", [False, True])
def test_agent_recording_keeps_its_writer_across_local_restart_between_ticks(experiment, revoke):
    runtime, service, client, grant, device = experiment
    monitoring = runtime.monitoring
    # Hold the watcher across both preparations. The old recording must already be
    # bound before a status query, even if no watcher tick has ever seen it.
    with service.lock:
        task = service.start_recording(client, grant, device, REQUEST, "first", 0.05)
        monitor = monitoring.tasks[device]
        wait_for(lambda: monitor.recorder and monitor.recorder.committed)
        first = monitor.recorder
        monitoring.set_recording(device, False)
        first.finished.result(5)
        monitoring.set_recording(device, True)
        second = monitor.recorder
        assert second is not first
        status = service.get_task_status(client, grant, task["id"])
        assert status["recording"]["folder"] == str(first.folder)
        visible = next(
            item for item in service.snapshot(active_only=True)["tasks"] if item["id"] == task["id"]
        )
        assert visible["recorded_frames"] == first.committed
        stop = service.stop_task(client, grant, task["id"], "stop-first")
        assert monitor.running and monitor.recording
        if revoke:
            service.policy.revoke_grant(grant)
            service._tick()
            assert not monitor.running
            grant = service.policy.create_grant(
                client, [device], ["view"], channels=[1], operations=[], limits={}
            )
    result = wait_task(service, client, grant, task)
    assert result["state"] == "completed" and result["result"]["folder"] == str(first.folder)
    assert wait_task(service, client, grant, stop)["state"] == "completed"
    if not revoke:
        wait_for(lambda: second.committed > 0)
        assert monitor.running and monitor.recorder is second
    monitoring.stop(device).result(5)


@pytest.mark.parametrize("fail_cleanup", [False, True])
def test_agent_and_stop_wait_for_input_cleanup_and_report_its_outcome(experiment, fail_cleanup):
    runtime, service, client, grant, device = experiment
    task = service.start_monitoring(client, grant, device, REQUEST, "monitor", 0.05)
    monitor = runtime.monitoring.tasks[device]
    wait_for(lambda: monitor.sequence)
    cleanup = Future()
    try:
        with runtime.monitoring.lock:
            monitor.release_input = lambda: cleanup
        stop = service.stop_task(client, grant, task["id"], "stop")
        wait_for(lambda: monitor.input_cleanup is cleanup)
        service._tick()
        for tracked in (task, stop):
            assert service.get_task_status(client, grant, tracked["id"])["state"] in {"stopping", "running"}
    finally:
        if fail_cleanup:
            cleanup.set_exception(RuntimeError("cleanup fixture failed"))
        else:
            cleanup.set_result(None)
    for tracked in (task, stop):
        result = wait_task(service, client, grant, tracked)
        assert result["state"] == ("failed" if fail_cleanup else "completed")
        if fail_cleanup:
            assert "cleanup fixture failed" in result["error"]
