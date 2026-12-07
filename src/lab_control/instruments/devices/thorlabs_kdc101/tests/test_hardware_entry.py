import json
from types import SimpleNamespace
from unittest.mock import Mock

from lab_control.domain.instruments import ApplyResult, DeviceError, DeviceStatus
from lab_control.instruments.common.sdk_acceptance import result_exit_code

from ..hardware import stop_check
from .peer import STAGE


def test_rejected_mcp_stop_sends_one_fallback_and_reports_failure(monkeypatch, tmp_path):
    commands = []
    agent = Mock()
    agent.preview_change.return_value = {"id": "preview"}
    agent.get_capabilities.return_value = {}
    agent.apply_change.side_effect = DeviceError("request ID conflict", "request_conflict")
    state = {"raw_position": 4000, "fresh": True, "moving": True}

    class Batch:
        def __init__(self, *args):
            self.folder = tmp_path
            self.phase, self.key = "", "one-axis"
            self.report = {"stages": {}}
            self.adapter = SimpleNamespace(stage=STAGE, settings={"backlash_raw": 1920})
            self.runtime = SimpleNamespace(agent=agent)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            (tmp_path / "results.json").write_text(json.dumps(self.report), encoding="utf-8")

        def call(self, operation, argument=None):
            if operation == "apply":
                commands.append(argument.operation)
                return ApplyResult("success", argument.operation, argument.parameters)
            return DeviceStatus(state)

        def mark(self, phase, status="passed", **evidence):
            self.report["stages"][phase] = {"status": status, **evidence}

    monkeypatch.setattr(stop_check, "SdkBatch", Batch)
    monkeypatch.setattr(stop_check, "settle", lambda *args, **kwargs: state)
    folder = stop_check.run("27000001")
    assert commands == ["home", "move_absolute", "move_absolute", "stop"]
    assert result_exit_code(folder) == 1
