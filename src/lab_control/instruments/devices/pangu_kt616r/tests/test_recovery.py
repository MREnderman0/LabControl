"""Only opted-in, verified inputs may start a deferred record-on-connect task."""

import time

import pytest

from lab_control.application import connection_retry
from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.storage.recording import read_frames

from ..adapter import ADAPTER_ID, RecorderAdapter
from .test_workspace import InputBanks


@pytest.mark.parametrize("cancel", [False, True])
def test_empty_inputs_resume_only_after_real_idle_readback(tmp_path, qtbot, cancel):
    cfg = ConnectionConfig("mock://inputs", ADAPTER_ID, "mock", options=("float_order=ABCD", "unit=°C"))
    wire = InputBanks()
    wire.empty = True
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        key = app.add(cfg)
        app.sessions.factory = lambda config: RecorderAdapter(config, wire)
        app.record_on_connect[key] = ADAPTER_ID
        app.connections.request(key, configure=None).result(3)
        session = app.sessions.sessions[key]
        assert session.pending_record_revision is not None and "暂无有效输入" in session.last_error
        sync = app.monitoring.settings_sync
        sync.enabled = True
        app.monitoring.wake.set()
        qtbot.waitUntil(lambda: key in sync.tasks and sync.tasks[key].batches >= 1)
        assert sync.tasks[key].waiting_inputs and (1, "input_raw") in app.sessions.readback_frames(key)
        assert session.capability_snapshot.details["acquisition_channels"] == []
        assert key not in app.monitoring.tasks and not list(
            app.repository.data_root.rglob("segment-*.sqlite3")
        )
        if cancel:
            app.monitoring.stop(key).result(3)
        wire.empty = False
        # Force a second real idle read without waiting for the ten-second poll.
        # Monotonic timestamps may share one clock tick on Windows.
        previous = app.sessions.readback_frames(key)[1, "input_raw"].received_at
        qtbot.waitUntil(lambda: time.monotonic() > previous)
        sync.request(key)
        app.monitoring.wake.set()
        qtbot.waitUntil(lambda: session.pending_record_revision is None)
        assert session.capability_snapshot.details["acquisition_channels"] == [1, 2]
        assert not sync.tasks[key].waiting_inputs
        if cancel:
            assert key not in app.monitoring.tasks
            return
        qtbot.waitUntil(lambda: bool(app.monitoring.snapshots().get(key, {}).get("last_path")))
        app.monitoring.stop(key).result(5)
        segments = list(app.repository.data_root.rglob("segment-*.sqlite3"))
        assert len(segments) == 1
        frame = next(read_frames(segments[0]))
        assert [float(row["values"][0]) for row in frame["measurements"]] == [21.5, 23.75]


@pytest.mark.parametrize("cancel", [False, True])
def test_capability_retry_starts_at_most_one_recording(tmp_path, qtbot, monkeypatch, cancel):
    cfg = ConnectionConfig("mock://recorder", ADAPTER_ID, "mock", options=("float_order=ABCD", "unit=°C"))
    attempts = []
    monkeypatch.setattr(connection_retry, "retry_delay", lambda *args, **kwargs: 300)

    def fail():
        raise DeviceError("input query timeout", "timeout")

    def build(config):
        attempts.append(config)
        adapter = RecorderAdapter(config, InputBanks())
        if len(attempts) == 1:
            adapter.refresh_capabilities = fail
        return adapter

    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        key = app.add(cfg)
        app.sessions.factory = build
        app.record_on_connect[key] = ADAPTER_ID
        with pytest.raises(DeviceError) as failed:
            app.connections.request(key, configure=None).result(3)
        assert failed.value.code == "timeout" and key not in app.monitoring.tasks
        if cancel:
            app.monitoring.stop(key).result(3)
        with app.connections.condition:
            app.connections.intents[key].due = 0
            app.connections.condition.notify_all()
        qtbot.waitUntil(lambda: app.connections.snapshots()[key]["phase"] == "online")
        assert len(attempts) == 2
        assert app.sessions.sessions[key].pending_record_revision is None
        if cancel:
            assert key not in app.monitoring.tasks
            return
        qtbot.waitUntil(lambda: bool(app.monitoring.snapshots().get(key, {}).get("last_path")))
        app.monitoring.stop(key).result(5)
        segments = list(app.repository.data_root.glob("*/**/*_continuous_*/_raw/segment-*.sqlite3"))
        assert len(segments) == 1
        assert [item["channel"] for item in next(read_frames(segments[0]))["measurements"]] == [1, 2]
        app.connections.request(key, reconnect=True).result(3)
        assert not app.monitoring.snapshots()[key]["recording"]


def test_model_only_requires_opt_in_same_endpoint_and_live_identification(tmp_path, qtbot):
    cfg = ConnectionConfig("tcp://192.0.2.50:502", ADAPTER_ID, "tcp")
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.device_changes.enabled = True
        app.sessions.factory = lambda config: RecorderAdapter(config, InputBanks())
        ident = app.sessions.factory(cfg).identify()
        key = app.inventory.merge(DiscoveryCandidate(cfg, "configured"), "scan", ident, cfg.adapter)["id"]

        def discover(resource, reason="identified"):
            item = {"resource": resource, "device_id": key, "reason": reason}
            app.connections.discovered({"state": "complete", "id": "next", "items": [item]})

        discover(cfg.resource)
        app.connections.discovery_exceptions[key] = ADAPTER_ID
        discover("tcp://192.0.2.51:502")
        discover(cfg.resource, "cached_active_session")
        assert key not in app.connections.snapshots()
        discover(cfg.resource)
        qtbot.waitUntil(lambda: app.connections.snapshots()[key]["phase"] == "online")
        app.connections.disconnect(key).result(3)
        discover(cfg.resource)
        assert key not in app.connections.snapshots()
