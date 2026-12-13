import time

import pytest

from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.devices.coremorrow_e70_d3s_l import E70Adapter
from lab_control.instruments.devices.coremorrow_e70_d3s_l.profile import profile

from .peer import Peer


def test_agent_exposes_only_supported_e70_capabilities_and_readbacks(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        peer = Peer()
        runtime.sessions.factory = lambda c: E70Adapter(peer, profile(), c)
        key = runtime.add(ConnectionConfig("mock://agent-e70-capabilities", "coremorrow.e70_d3s_l", "mock"))
        runtime.connect(key).result(5)
        service, client = runtime.agent, INTERNAL_CLIENT
        grant = service.policy.create_grant(
            client,
            [key],
            ["view", "read_parameters"],
            channels=[1, 2, 3],
            operations=[],
            limits={},
            asset_confirmed=True,
        )
        capabilities = service.get_capabilities(client, grant, key)
        assert capabilities["data_sources"] == []
        expected = {
            "angle",
            "voltage",
            "measured_angle",
            "measured_voltage",
            "loop_mode",
            "input_source",
            "device_config",
        }
        for ch, caps in capabilities["snapshot"]["channels"].items():
            operations = {cap["name"]: cap for cap in caps["operations"]}
            assert set(operations) == expected
            if int(ch) == 3:
                assert not any(cap["writable"] for cap in operations.values())
                assert not operations["measured_angle"]["available"]
            else:
                assert operations["angle"]["writable"]
                assert not operations["voltage"]["writable"]  # Fixture starts closed-loop.
                assert operations["loop_mode"]["writable"]
        readings = service.read_parameters(
            client,
            grant,
            key,
            ["measured_angle", "measured_voltage", "loop_mode", "input_source", "device_config"],
            1,
        ).result(5)
        assert {r.operation for r in readings} == expected - {"angle", "voltage"}
        assert service.read_parameters(client, grant, key, ["measured_voltage"], 3).result(5)
        for operation in ("angle", "voltage", "measured_angle"):
            with pytest.raises(DeviceError):
                service.read_parameters(client, grant, key, [operation], 3)
        assert peer.writes == []


def test_agent_preview_uses_channel_ranges_and_deduplicates_writes(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        peer = Peer()
        runtime.sessions.factory = lambda c: E70Adapter(peer, profile(), c)
        key = runtime.add(ConnectionConfig("mock://agent-e70", "coremorrow.e70_d3s_l", "mock"))
        runtime.connect(key).result(5)
        service, client = runtime.agent, INTERNAL_CLIENT
        grant = service.policy.create_grant(
            client,
            [key],
            ["view", "read_parameters", "apply", "results", "output_trigger"],
            channels=[1, 2, 3],
            operations=["angle", "voltage", "loop_mode"],
            limits={},
            asset_confirmed=True,
        )
        for op, val, ch in [("angle", 11, 1), ("voltage", 1, 1), ("angle", 0, 3), ("loop_mode", "OPEN", 3)]:
            with pytest.raises(DeviceError):
                service.preview_change(client, grant, key, op, {"value": val}, channel=ch)
        preview = service.preview_change(client, grant, key, "angle", {"value": 4.219}, channel=1)
        task = service.apply_change(client, grant, key, preview["id"], "e70-single-write")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = service.get_task_status(client, grant, task["id"])
            if result["state"] not in {"accepted", "running"}:
                break
            time.sleep(0.01)
        assert result["state"] == "completed", result
        duplicate = service.apply_change(client, grant, key, preview["id"], "e70-single-write")
        assert duplicate["id"] == task["id"] and len(peer.writes) == 1
