"""One explicitly selected KDC101: read-only, or authorized home and 10 degree return."""

import argparse
import time

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceCommand, DeviceError, jsonable
from lab_control.instruments.common.sdk_acceptance import SdkBatch, result_exit_code

from ..profile import path_bounds


def settle(batch, target=None, *, homed=False):
    deadline = time.monotonic() + 30
    stable = []
    while time.monotonic() < deadline:
        status = batch.call("status").values
        raw = status["raw_position"]
        valid = (
            status["fresh"]
            and not status["moving"]
            and not status.get("pending")
            and (not homed or status["homed"])
        )
        if valid and (target is None or abs(raw - target) <= 2):
            stable.append(raw)
            if len(stable) >= 3 and max(stable[-3:]) - min(stable[-3:]) <= 2:
                return status
        else:
            stable.clear()
        time.sleep(0.15)
    raise DeviceError("Motion did not settle within 30 seconds", "timeout")


def run(serial: str, *, exercise=False, home_first=False):
    if not serial.isdigit() or len(serial) != 8 or not serial.startswith("27"):
        raise ValueError("Select one exact KDC101 serial")
    config = ConnectionConfig("KINESIS::" + serial, "thorlabs.kdc101", "kinesis", expected_serial=serial)
    batch = SdkBatch(
        config,
        "KDC101",
        "Read-only"
        if not exercise
        else "Authorized home, safe staging, 10 degree roundtrip and final home"
        if home_first
        else "10 degree roundtrip",
    )
    with batch:
        batch.phase = "parameter_read"
        before = batch.call("status").values
        snapshot = batch.call("refresh_capabilities")
        batch.report["before"] = {"status": before, "capabilities": jsonable(snapshot)}
        batch.mark("parameter_read")
        batch.mark("physical_output", "not_tested", reason="No independent external angle metrology")
        if not exercise:
            batch.report["final_state"] = before
            batch.mark("home", "not_tested")
            batch.mark("parameter_write", "not_tested")
            return batch.folder
        adapter = batch.adapter
        baseline = None
        motion_started = False

        def send(operation, value=None):
            nonlocal motion_started
            motion_started = True
            command = DeviceCommand(operation, {} if value is None else {"value": value}, confirmed=True)
            result = batch.call("apply", command)
            if result.outcome != "success":
                raise DeviceError(result.error or result.outcome, "operation_uncertain")
            return result

        try:
            if home_first:
                batch.phase = "home"
                send("home")
                home = settle(batch, homed=True)
                batch.mark("home", evidence=home)
                # A reverse return to exactly zero would overrun the verified
                # lower travel bound by the existing backlash. Keep it unchanged:
                # stage to > backlash first, test there, then home separately.
                baseline = max(home["raw_position"], 2 * adapter.settings["backlash_raw"] + 2)
                if baseline != home["raw_position"]:
                    send("move_absolute", adapter.stage.decode(baseline))
                    settle(batch, baseline, homed=True)
                batch.report["staging"] = {
                    "home": home,
                    "baseline_counts": baseline,
                    "reason": "Preserve backlash and keep the reverse approach inside verified travel",
                }
            state = settle(batch, homed=True)
            if not state["coordinate_valid"] or adapter.stage is None:
                raise DeviceError("Valid homed coordinate and stage profile required", "invalid_parameter")
            baseline = state["raw_position"]
            stage = adapter.stage
            increment = int(10 * stage.counts_per_degree)
            candidates = [baseline + increment, baseline - increment]
            target = None
            for candidate in candidates:
                paths = (
                    path_bounds(baseline, candidate, adapter.settings["backlash_raw"]),
                    path_bounds(candidate, baseline, adapter.settings["backlash_raw"]),
                )
                lo, hi = min(p[0] for p in paths), max(p[1] for p in paths)
                if (
                    max(stage.encode(stage.minimum), baseline - increment)
                    <= lo
                    <= hi
                    <= min(stage.encode(stage.maximum), baseline + increment)
                ):
                    target = candidate
                    break
            if target is None:
                raise DeviceError(
                    "No full 10 degree return path including existing backlash", "invalid_parameter"
                )
            batch.report["roundtrip"] = {
                "baseline_counts": baseline,
                "target_counts": target,
                "actual_increment_deg": stage.decode(target - baseline),
                "backlash_counts": adapter.settings["backlash_raw"],
            }
            batch.phase = "parameter_write"
            send("move_absolute", stage.decode(target))
            arrival = settle(batch, target, homed=True)
            batch.mark("parameter_write", evidence=arrival)
            batch.phase = "restoration"
            send("move_absolute", stage.decode(baseline))
            restored = settle(batch, baseline, homed=True)
            batch.mark(
                "restoration", evidence=restored, criterion="3 fresh stable counts, <=2 counts from baseline"
            )
            if home_first:
                batch.phase = "final_home"
                send("home")
                final = settle(batch, homed=True)
                batch.mark("final_home", evidence=final)
            else:
                final = restored
            batch.report["final_state"] = final
        except Exception as exc:
            batch.mark(batch.phase, "blocked" if not motion_started else "failed", reason=str(exc))
            if motion_started:
                try:
                    batch.report["abnormal_stop"] = jsonable(batch.call("apply", DeviceCommand("stop")))
                    # Read directly through the same worker only when still admitted;
                    # uncertainty never causes automatic recovery/motion replay.
                    batch.report["final_state"] = batch.call("status").values
                except Exception as final_exc:
                    batch.report["final_state"] = {"unknown": str(final_exc)}
            batch.report["error"] = str(exc)
    return batch.folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--exercise", action="store_true")
    parser.add_argument(
        "--home-first", action="store_true", help="Requires explicit authorization for real homing"
    )
    args = parser.parse_args()
    folder = run(args.serial, exercise=args.exercise, home_first=args.home_first)
    print(folder)
    raise SystemExit(result_exit_code(folder))


if __name__ == "__main__":
    main()
