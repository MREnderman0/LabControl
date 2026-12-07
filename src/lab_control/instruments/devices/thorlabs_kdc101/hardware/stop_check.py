"""Explicitly authorized home, motion/stop via MCP service, restoration and final home."""

import argparse
import time
from uuid import uuid4

from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError, jsonable
from lab_control.instruments.common.sdk_acceptance import SdkBatch, result_exit_code

from .acceptance import settle


def run(serial: str):
    if not serial.isdigit() or len(serial) != 8 or not serial.startswith("27"):
        raise ValueError("Select one exact KDC101 serial")
    config = ConnectionConfig("KINESIS::" + serial, "thorlabs.kdc101", "kinesis", expected_serial=serial)
    batch = SdkBatch(
        config, "KDC101", "Authorized homing and moving-stop through MCP service; restore and home"
    )
    with batch:
        stop_sent = False
        started = False

        def apply(name, value=None):
            nonlocal started
            started = True
            command = DeviceCommand(name, {} if value is None else {"value": value}, confirmed=True)
            result = batch.call("apply", command)
            if result.outcome != "success":
                raise DeviceError(result.error or result.outcome, "operation_uncertain")

        try:
            batch.report["before"] = jsonable(batch.call("status"))
            batch.call("refresh_capabilities")
            batch.phase = "home"
            apply("home")
            batch.mark("home", evidence=settle(batch, homed=True))
            adapter = batch.adapter
            stage = adapter.stage
            baseline = 2 * adapter.settings["backlash_raw"] + 2
            batch.phase = "staging"
            apply("move_absolute", stage.decode(baseline))
            baseline = settle(batch, baseline, homed=True)["raw_position"]
            target = baseline + int(10 * stage.counts_per_degree)
            batch.report["motion_request"] = {"baseline_counts": baseline, "target_counts": target}
            batch.phase = "moving_stop"
            apply("move_absolute", stage.decode(target))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                moving = batch.call("status").values
                if moving["fresh"] and moving["moving"]:
                    break
                if moving.get("arrived"):
                    raise DeviceError("Move completed before moving-stop could be tested", "invalid_state")
                time.sleep(0.05)
            else:
                raise DeviceError("Moving state was not observed", "timeout")
            assert batch.runtime is not None
            service = batch.runtime.agent
            grant = service.policy.create_grant(
                INTERNAL_CLIENT,
                [batch.key],
                ["view", "read_parameters", "apply"],
                channels=[1],
                operations=["position", "motion_status", "stop"],
                limits={},
                asset_confirmed=True,
            )
            batch.report["mcp_capabilities"] = service.get_capabilities(INTERNAL_CLIENT, grant, batch.key)
            preview = service.preview_change(INTERNAL_CLIENT, grant, batch.key, "stop", {})
            request_id = "stop-" + uuid4().hex
            task = service.apply_change(INTERNAL_CLIENT, grant, batch.key, preview["id"], request_id)
            stop_sent = True
            duplicate = service.apply_change(INTERNAL_CLIENT, grant, batch.key, preview["id"], request_id)
            assert duplicate["id"] == task["id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                task = service.get_task_status(INTERNAL_CLIENT, grant, task["id"])
                if task["state"] in {"completed", "failed", "cancelled"}:
                    break
                time.sleep(0.05)
            batch.report["mcp_stop_task"] = task
            batch.save()
            if task["state"] != "completed":
                raise DeviceError("MCP stop did not complete", "operation_uncertain")
            stopped = settle(batch, homed=True)
            batch.mark("moving_stop", before_stop=moving, after_stop=stopped, duplicate_task=duplicate["id"])
            batch.phase = "restoration"
            apply("move_absolute", stage.decode(baseline))
            batch.mark("restoration", evidence=settle(batch, baseline, homed=True))
            batch.phase = "final_home"
            apply("home")
            batch.report["final_state"] = settle(batch, homed=True)
            batch.mark("final_home", evidence=batch.report["final_state"])
            batch.mark("physical_output", "not_tested", reason="No external angular reference")
        except Exception as exc:
            batch.mark(batch.phase, "failed", reason=str(exc))
            if started and not stop_sent:
                batch.report["abnormal_stop"] = jsonable(batch.call("apply", DeviceCommand("stop")))
            try:
                batch.report["final_state"] = jsonable(batch.call("status"))
            except Exception as status_error:
                batch.report["final_state"] = {"unknown": str(status_error)}
    return batch.folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--exercise-and-home", required=True, action="store_true")
    args = parser.parse_args()
    folder = run(args.serial)
    print(folder)
    raise SystemExit(result_exit_code(folder))


if __name__ == "__main__":
    main()
