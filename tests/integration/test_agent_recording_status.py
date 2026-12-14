"""Offline lifecycle checks through the shared Agent facade, without an MCP listener."""

import pytest

from lab_control.application.agents.policy import INTERNAL_CLIENT as CLIENT
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceError
from lab_control.domain.metrics import MetricDefinition, MetricParameters, MetricProfile
from lab_control.instruments.devices.keithley_2701.tests.test_pt100 import Thermometer
from lab_control.instruments.devices.pangu_kt616r.tests.test_workspace import (
    ADAPTER_ID,
    InputBanks,
    RecorderAdapter,
)
from lab_control.instruments.registry import build_scpi_adapter

from .test_agent_collaboration import wait_task
from .test_monitoring_timing import wait_for

REQUEST = {"kind": "scalar", "channels": [101, 201]}


class OfflineMeter(Thermometer):
    interrupt_once = False

    def query(self, command):
        if command == "*OPT?" and self.interrupt_once:
            self.interrupt_once = False
            raise DeviceError("simulated interruption", "disconnected")
        return super().query(command)

    def close(self):
        pass


@pytest.fixture
def pt100(tmp_path):
    meter = OfflineMeter()
    config = ConnectionConfig("mock://agent/pt100", "keithley.2701", "mock", expected_serial="TEST")
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = lambda cfg: build_scpi_adapter(cfg, meter)
        device = app.add(config)
        app.repository.save_workspace(
            f"device-control-state/{device}",
            {
                "pt100": {
                    "serial": "TEST",
                    "cards": {"1": meter.serial, "2": meter.serial},
                    "channels": [101, 201],
                }
            },
        )
        app.connections.request(device, configure=False).result(5)
        yield app, app.agent, app.agent.grant_all_devices()[0], device, meter


@pytest.mark.parametrize("first_frame", [True, False])
def test_protective_pause_keeps_reason_and_only_committed_data(pt100, first_frame):
    app, service, grant, device, meter = pt100
    occupied = dict(system_channel="(@101,121)", closed_relays="(@101,121,141)")
    if first_frame:
        meter.state.update(occupied)
    task = service.start_recording(CLIENT, grant, device, REQUEST, "protected", 1)
    monitor = app.monitoring.tasks[device]
    if not first_frame:
        wait_for(lambda: monitor.recorder and monitor.recorder.committed)
        with app.monitoring.lock:
            meter.state.update(occupied)
            monitor.next_at = 0
        app.monitoring.wake.set()
    done = wait_task(service, CLIENT, grant, task, 15)
    assert done["state"] == ("failed" if first_frame else "partial"), done
    assert done["code"] == "acquisition_setup_blocked"
    assert done["error"] == monitor.stop_reason and done["error"]
    assert done["result"]["complete"] is False
    (record,) = service.list_recordings(CLIENT, grant, device)
    assert record["recording_id"] == done["recording_id"]
    assert record["available"] is not first_frame
    assert bool(record["frames"]) is not first_frame
    assert record["frames"] == done["result"]["committed"]
    for key in ("complete", "stop_code", "stop_reason", "recording_status", "discarded_frames"):
        assert record[key] == done["result"][key]


def test_stop_writer_publishes_result_while_monitor_remains_live(pt100):
    app, service, grant, device, _ = pt100
    task = service.start_recording(CLIENT, grant, device, REQUEST, "record", 0.1)
    monitor = app.monitoring.tasks[device]
    wait_for(lambda: monitor.recorder and monitor.recorder.committed)
    with service.lock:
        app.monitoring.set_recording(device, False)
        monitor.recorder.finished.result(15)
        stop = service.stop_task(CLIENT, grant, task["id"], "old-writer-stop")
    assert wait_task(service, CLIENT, grant, stop)["state"] == "completed"
    done = wait_task(service, CLIENT, grant, task)
    assert done["state"] == "completed" and done["result"]["complete"]
    assert service.list_recordings(CLIENT, grant, device)[0]["recording_id"] == done["recording_id"]
    assert monitor.running and not monitor.recording
    (local,) = [t for t in service.list_tasks(CLIENT, grant) if t["state"] == "running"]
    assert local["action"] == "monitor"
    app.monitoring.stop(device).result(5)


def test_recovery_reports_one_gap_across_events_and_raw_frames(pt100):
    app, service, grant, device, meter = pt100
    task = service.start_recording(CLIENT, grant, device, REQUEST, "record", 0.1)
    monitor = app.monitoring.tasks[device]
    wait_for(lambda: monitor.recorder and monitor.recorder.committed)
    meter.interrupt_once = True
    wait_for(lambda: monitor.recorder.snapshot()["last_gap"].get("resumed_at"), timeout=10)
    service.stop_task(CLIENT, grant, task["id"], "stop")
    done = wait_task(service, CLIENT, grant, task, 15)
    assert done["state"] == "partial" and done["code"] == "incomplete_recording"
    (record,) = service.list_recordings(CLIENT, grant, device)
    assert record["available"] and not record["complete"] and record["recording_status"] == "complete"
    assert record["gap_count"] == 1
    assert record["last_gap"]["started_at"] and record["last_gap"]["resumed_at"]
    for key in ("gap_count", "last_gap", "last_valid_at", "complete", "recording_status"):
        assert record[key] == done["result"][key]


def test_overload_is_readable_but_never_treated_as_a_numeric_sample(pt100, monkeypatch):
    app, service, grant, device, meter = pt100
    meter.reply = b"+9.9E37,201INTCHAN"
    task = service.start_recording(CLIENT, grant, device, REQUEST, "overload", 0.1)
    monitor = app.monitoring.tasks[device]
    wait_for(lambda: monitor.recorder and monitor.recorder.committed)
    assert service.get_latest_measurement(CLIENT, grant, device, channel=101)["available"]
    missing = service.get_latest_measurement(CLIENT, grant, device, channel=201)
    assert not missing["available"] and missing["code"] == "overload"
    assert missing["measurements"][0]["points"] == 0
    service.stop_task(CLIENT, grant, task["id"], "stop")
    done = wait_task(service, CLIENT, grant, task, 15)
    assert done["state"] == "partial"
    (record,) = service.list_recordings(CLIENT, grant, device)
    assert record["available"] and not record["complete"]
    assert record["channels"] == [101, 201]
    assert record["overload_counts"] == done["result"]["overload_counts"] == {"201": record["frames"]}
    limited = service.policy.create_grant(
        CLIENT, [device], ["view", "results"], channels=[101], operations=[], limits={}
    )
    assert not service.list_recordings(CLIENT, limited, device)
    strict = MetricProfile(
        "test.strict",
        "1",
        "strict",
        MetricParameters,
        (MetricDefinition("t", "K", "temperature"),),
        lambda *_: pytest.fail("strict metric must not run on missing samples"),
    )
    monkeypatch.setattr(service.metrics, "profiles", lambda *_: (strict,))
    job = service.start_processing(CLIENT, grant, device, "strict", record["recording_id"], strict.id)
    assert wait_task(service, CLIENT, grant, job)["code"] == "incomplete_recording"


def test_unselected_channel_and_stale_cache_are_unavailable(pt100):
    app, service, grant, device, _ = pt100
    task = service.start_monitoring(CLIENT, grant, device, {"kind": "scalar", "channels": [101]}, "monitor")
    wait_for(lambda: app.monitoring.latest(device, "scalar"))
    assert service.get_latest_measurement(CLIENT, grant, device, channel=101)["available"]
    missing = service.get_latest_measurement(CLIENT, grant, device, channel=201)
    assert not missing["available"] and missing["code"] == "not_sampled" and not missing.get("measurements")
    stop = service.stop_task(CLIENT, grant, task["id"], "stop")
    assert wait_task(service, CLIENT, grant, stop)["state"] == "completed"
    stale = service.get_latest_measurement(CLIENT, grant, device, channel=101)
    assert not stale["available"] and stale["code"] == "stale"


def test_monitor_survives_recent_history_limit_without_gui_duplicate(pt100):
    _, service, grant, device, _ = pt100
    task = service.start_monitoring(CLIENT, grant, device, REQUEST, "monitor")
    for number in range(201):
        service.connect_device(CLIENT, grant, device, f"reuse-{number}")
        service._tick()
    tasks = service.list_tasks(CLIENT, grant)
    assert len(tasks) == len({t["id"] for t in tasks}) == 201
    assert [t["id"] for t in tasks if t["state"] == "running"] == [task["id"]]
    assert not any(t["id"].startswith("gui-") for t in tasks)
    assert "reuse-0" not in {t["request_id"] for t in tasks}


def test_connection_discloses_local_auto_recording_without_replacing_it(tmp_path):
    config = ConnectionConfig(
        "mock://agent/local-policy", ADAPTER_ID, "mock", options=("float_order=ABCD", "unit=°C")
    )
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = lambda cfg: RecorderAdapter(cfg, InputBanks())
        device = app.add(config)
        app.connections.request(device, configure=False).result(5)
        app.connections.disconnect(device).result(5)
        app.record_on_connect[device] = ADAPTER_ID
        service = app.agent
        grant = service.grant_all_devices()[0]
        task = service.connect_device(CLIENT, grant, device, "connect")
        done = wait_task(service, CLIENT, grant, task)
        status = done["result"]["record_on_connect"]
        assert status["enabled"] and status["active"] and status["origin"] == "local_ui"
        assert service.get_task_status(CLIENT, grant, status["task_id"])["action"] == "record"
        monitor = app.monitoring.tasks[device]
        wait_for(lambda: monitor.recorder and monitor.recorder.committed)
        active_writer = monitor.recorder
        conflicting = service.start_recording(CLIENT, grant, device, {"kind": "scalar"}, "duplicate")
        assert conflicting["code"] == "task_conflict" and monitor.recorder is active_writer
        limited = service.policy.create_grant(
            CLIENT,
            [device],
            ["view", "connect"],
            channels=[1],
            operations=[],
            limits={},
            asset_confirmed=True,
        )
        limited_task = service.connect_device(CLIENT, limited, device, "restricted")
        limited_result = wait_task(service, CLIENT, limited, limited_task)
        assert "task_id" not in limited_result["result"]["record_on_connect"]
        assert not any(t["id"] == task["id"] for t in service.list_tasks(CLIENT, limited))
        app.monitoring.stop(device).result(15)
        reused = service.connect_device(CLIENT, grant, device, "reuse")
        idle = wait_task(service, CLIENT, grant, reused)["result"]
        assert (
            idle["reused"]
            and idle["record_on_connect"]["enabled"]
            and not idle["record_on_connect"]["active"]
        )


def test_local_task_status_is_terminal_after_stop(pt100):
    app, service, grant, device, _ = pt100
    app.monitoring.start(device, (AcquisitionRequest(channels=(101,), confirmed=True),))
    (local,) = service.list_tasks(CLIENT, grant)
    stop = service.stop_task(CLIENT, grant, local["id"], "stop")
    assert wait_task(service, CLIENT, grant, stop)["state"] == "completed"
    assert service.get_task_status(CLIENT, grant, local["id"])["state"] == "completed"
    assert not any(t["id"] == local["id"] for t in service.list_tasks(CLIENT, grant))


def test_disconnected_acquisition_does_not_create_a_save_context(pt100, monkeypatch):
    app, service, grant, device, _ = pt100
    stop = service.disconnect_device(CLIENT, grant, device, "disconnect")
    assert wait_task(service, CLIENT, grant, stop)["state"] == "completed"
    monkeypatch.setattr(app.repository, "new_save_context", lambda *_a, **_kw: pytest.fail("unexpected save"))
    for index, request in enumerate((REQUEST, {"kind": "scalar"}, {"kind": "status", "quantity": "x"})):
        task = service.acquire_once(CLIENT, grant, device, request, f"once-{index}")
        assert (
            task["state"] == "failed" and task["code"] == "disconnected" and "connect_device" in task["error"]
        )
    assert service.start_recording(CLIENT, grant, device, REQUEST, "record")["code"] == "disconnected"


def test_reconnect_between_context_creation_and_submission_rejects_the_old_request(pt100, monkeypatch):
    app, service, grant, device, meter = pt100
    original = app.repository.new_save_context
    initial = app.sessions.sessions[device]

    def replace_session(*args, **kwargs):
        context = original(*args, **kwargs)
        app.sessions.disconnect(device, drain_reads=True)
        app.connect(device, configure_acquisition=False).result(5)
        return context

    monkeypatch.setattr(app.repository, "new_save_context", replace_session)
    task = service.acquire_once(CLIENT, grant, device, REQUEST, "session-switch")
    assert app.sessions.sessions[device] is not initial
    assert task["state"] == "failed" and task["code"] == "configuration_conflict"
    assert not meter.writes and not service.list_recordings(CLIENT, grant, device)
