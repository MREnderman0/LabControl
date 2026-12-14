"""Regressions for stop idempotence and local recording changes between tracker ticks."""

import sqlite3

import pytest

from lab_control.domain.instruments import AcquisitionRequest, DeviceError
from lab_control.storage.agent_ledger import MissingTaskError

from .test_agent_collaboration import experiment as experiment
from .test_agent_collaboration import wait_task
from .test_monitoring_timing import wait_for

REQUEST = {"kind": "waveform", "points": 32}


def unavailable(*args, **kwargs):
    raise sqlite3.OperationalError("temporary storage failure")


@pytest.mark.parametrize("broken", ["find_request", "insert", "all"])
def test_authorized_cleanup_and_dedup_survive_storage_failure(experiment, monkeypatch, broken):
    app, service, client, grant, device = experiment
    task = service.start_monitoring(client, grant, device, REQUEST, "monitor", 0.1)
    monitor = app.monitoring.tasks[device]
    wait_for(lambda: monitor.sequence)
    limited = service.policy.create_grant(
        client, [device], ["stop", "view"], channels=[2], operations=[], limits={}
    )
    with monkeypatch.context() as patch:
        for name in ["find_request", "insert", "update", "tasks"] if broken == "all" else [broken]:
            patch.setattr(service.ledger, name, unavailable)
        with pytest.raises(DeviceError):
            service.stop_task(client, limited, task["id"], "unauthorized")
        assert monitor.running
        stop = service.stop_task(client, grant, task["id"], "stop")
        assert not monitor.running
        assert wait_task(service, client, grant, stop)["state"] == "completed"
        assert service.stop_task(client, grant, task["id"], "stop")["id"] == stop["id"]
        assert stop["id"] in {v["id"] for v in service.list_tasks(client, grant)}
    service._tick()
    assert service.ledger.get(stop["id"])["state"] == "completed"
    assert service.stop_task(client, grant, task["id"], "stop")["id"] == stop["id"]
    with pytest.raises(MissingTaskError):
        service.ledger.update({"id": "not-a-row"})


def test_late_stop_cannot_change_a_terminal_state_waiting_for_storage(experiment, monkeypatch):
    _, service, client, grant, device = experiment
    with service.lock:
        task = service.connect_device(client, grant, device, "reuse")
        with monkeypatch.context() as patch:
            patch.setattr(service.ledger, "update", unavailable)
            service._tick()
            assert task["id"] in service.unjournaled and task["id"] not in service.active
            late = service.stop_task(client, grant, task["id"], "late")
        service._tick()
    assert wait_task(service, client, grant, late)["result"]["already_finished"]
    assert service.ledger.get(task["id"])["state"] == "completed"
    assert task["id"] in {v["id"] for v in service.list_tasks(client, grant)}


def test_gui_stop_replay_preserves_replacement_monitor(experiment):
    app, service, client, grant, device = experiment
    request = AcquisitionRequest(kind="waveform", points=32)
    app.monitoring.start(device, (request,))
    (old,) = service.list_tasks(client, grant)
    stop = service.stop_task(client, grant, old["id"], "stop")
    assert wait_task(service, client, grant, stop)["state"] == "completed"
    app.monitoring.start(device, (request,))
    assert service.stop_task(client, grant, old["id"], "stop")["id"] == stop["id"]
    new = next(v for v in service.list_tasks(client, grant) if v["id"].startswith("gui-"))
    with pytest.raises(DeviceError) as error:
        service.stop_task(client, grant, new["id"], "stop")
    assert error.value.code == "request_conflict"
    assert app.monitoring.tasks[device].running
    app.monitoring.stop(device).result(5)


def test_local_writers_have_separate_results_and_leave_parent_stoppable(experiment):
    app, service, client, grant, device = experiment
    parent = service.start_monitoring(client, grant, device, REQUEST, "monitor", 0.1)
    monitor = app.monitoring.tasks[device]
    with service.lock:
        app.monitoring.set_recording(device, True)
        wait_for(lambda: monitor.recorder.committed > 0)
        first = monitor.recorder
        app.monitoring.set_recording(device, False)
        first.finished.result(10)
        app.monitoring.set_recording(device, True)
        wait_for(lambda: monitor.recorder.committed > 0)
        second = monitor.recorder
        assert second is not first
        service._tick()
        service._tick()
        tasks = service.list_tasks(client, grant)
        batches = [v for v in tasks if v.get("parent_task_id") == parent["id"]]
        assert len(batches) == 2
        completed = next(v for v in batches if v["state"] == "completed")
        active = next(v for v in batches if v["state"] == "running")
        assert completed["result"]["folder"] == str(first.folder)
        assert service.list_artifacts(client, grant, completed["id"])
        assert service.get_task_status(client, grant, parent["id"])["state"] == "running"
    stop = service.stop_task(client, grant, active["id"], "stop-writer")
    assert wait_task(service, client, grant, stop)["state"] == "completed"
    assert monitor.running and not monitor.recording
    assert wait_task(service, client, grant, active)["result"]["folder"] == str(second.folder)
    stop = service.stop_task(client, grant, parent["id"], "stop-monitor")
    assert wait_task(service, client, grant, stop)["state"] == "completed"
