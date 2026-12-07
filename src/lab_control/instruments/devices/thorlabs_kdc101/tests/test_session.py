import time
from dataclasses import replace

import pytest

from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError

from ..adapter import MotionAdapter
from .peer import STAGE, Peer


def test_safe_stop_uses_owned_worker_after_unknown_write_and_mcp_deduplicates(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        peers = {s: Peer(s) for s in ("27000001", "27000002")}
        runtime.sessions.factory = lambda config: MotionAdapter(
            config, peers[config.expected_serial], stage=STAGE
        )
        keys = [
            runtime.add(
                ConnectionConfig("KINESIS::" + s, "thorlabs.kdc101", "mock", expected_serial=s, timeout=0.1)
            )
            for s in peers
        ]
        for key in keys:
            runtime.connect(key).result(5)
        key, other = keys
        session = runtime.sessions.sessions[key]
        peer = peers["27000001"]
        agent = runtime.agent
        grant = agent.policy.create_grant(
            INTERNAL_CLIENT,
            keys,
            ["view", "read_parameters", "apply", "output_trigger"],
            channels=[1],
            operations=["position", "motion_status", "move_absolute", "home", "stop"],
            limits={},
            asset_confirmed=True,
        )
        assert agent.get_capabilities(INTERNAL_CLIENT, grant, key)["data_sources"] == []
        preview = agent.preview_change(INTERNAL_CLIENT, grant, key, "move_absolute", {"value": 30})
        peer.fail_write = True
        task = agent.apply_change(INTERNAL_CLIENT, grant, key, preview["id"], "one-move")
        duplicate = agent.apply_change(INTERNAL_CLIENT, grant, key, preview["id"], "one-move")
        assert duplicate["id"] == task["id"]
        deadline = time.monotonic() + 8
        while session.pending and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session.state == "degraded" and len(peer.writes) == 1
        with pytest.raises(DeviceError):
            runtime.sessions.submit(key, "apply", DeviceCommand("home", confirmed=True))
        session.capability_snapshot = replace(session.capability_snapshot, stale=True)
        peer.fail_write = False
        peer.stale = True
        preview = agent.preview_change(INTERNAL_CLIENT, grant, key, "stop", {})
        before = len(peer.calls)
        task = agent.apply_change(INTERNAL_CLIENT, grant, key, preview["id"], "one-stop")
        deadline = time.monotonic() + 5
        while session.pending and time.monotonic() < deadline:
            time.sleep(0.01)
        assert [c[0] for c in peer.calls[before:]] == ["CC_StopImmediate"]
        assert session.state == "degraded"  # Stop does not certify recovery.
        assert not peers["27000002"].writes
        assert runtime.sessions.sessions[other].state == "connected"


def test_safe_stop_cannot_reuse_disconnected_or_unowned_handle(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        peer = Peer()
        runtime.sessions.factory = lambda c: MotionAdapter(c, peer, stage=STAGE)
        key = runtime.add(ConnectionConfig("KINESIS::27000001", "thorlabs.kdc101", "mock", timeout=0.1))
        runtime.connect(key).result(5)
        runtime.sessions.disconnect(key)
        with pytest.raises(DeviceError):
            runtime.sessions.submit(key, "apply", DeviceCommand("stop"))
        assert not peer.writes
