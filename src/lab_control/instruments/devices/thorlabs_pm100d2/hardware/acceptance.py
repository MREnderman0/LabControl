"""PM100D2 formal-session parameter readback and restoration."""

import argparse
import math

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand, DeviceError, Quality, jsonable
from lab_control.instruments.common.sdk_acceptance import SdkBatch, result_exit_code


def run(resource: str, serial: str, *, exercise=False):
    config = ConnectionConfig(resource, "thorlabs.pm100d2", "tlpmx", expected_serial=serial)
    batch = SdkBatch(
        config,
        "PM100D2",
        "Read-only" if not exercise else "Wavelength 1 nm and W/dBm switch, actual readback then restore",
    )
    with batch:
        batch.phase = "parameter_read"
        initial = batch.call("read_settings", (("wavelength", "unit"), 1))
        before = {r.operation: r.value for r in initial}
        batch.report["before"] = {"settings": before, "status": jsonable(batch.call("status"))}
        batch.mark("parameter_read")
        try:
            power = batch.call("acquire", AcquisitionRequest())
            batch.report["power_snapshot"] = jsonable(power)
            if not power.measurements or any(
                reading.quality != Quality.GOOD
                or reading.unit != "W"
                or not all(math.isfinite(float(value)) for value in reading.values)
                or len(reading.values) != 1
                for reading in power.measurements
            ):
                raise DeviceError("No valid finite power sample", "invalid_measurement")
            batch.mark("power_read", evidence="Protocol/sample validity only; no optical accuracy claim")
        except Exception as exc:
            batch.mark("power_read", "blocked", reason=str(exc))
        batch.mark(
            "physical_output",
            "not_tested",
            reason="No calibrated reference optical source or reference meter",
        )
        if exercise:
            bounds = batch.adapter.capabilities().get("wavelength").parameters["value"]
            delta = 1 if before["wavelength"] + 1 <= bounds.maximum else -1
            for name, target in (
                ("wavelength", before["wavelength"] + delta),
                ("unit", "DBM" if before["unit"] == "W" else "W"),
            ):
                batch.phase = "parameter_write"
                result = batch.call("apply", DeviceCommand(name, {"value": target}))
                if result.outcome != "success":
                    raise DeviceError("Parameter write not verified: " + result.error, "operation_uncertain")
                actual = batch.call("read_settings", ((name,), 1))[0].value
                if actual != target:
                    raise DeviceError("Actual parameter readback mismatch", "operation_uncertain")
                batch.mark(name + "_write", request=target, readback=actual)
                batch.phase = "restoration"
                result = batch.call("apply", DeviceCommand(name, {"value": before[name]}))
                actual = batch.call("read_settings", ((name,), 1))[0].value
                if result.outcome != "success" or actual != before[name]:
                    raise DeviceError("Original parameter restoration unverified", "operation_uncertain")
                batch.mark(name + "_restoration", request=before[name], readback=actual)
            batch.mark("parameter_write")
            batch.mark("restoration")
        batch.report["final_state"] = jsonable(batch.call("status"))
    return batch.folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--exercise", action="store_true")
    args = parser.parse_args()
    folder = run(args.resource, args.serial, exercise=args.exercise)
    print(folder)
    raise SystemExit(result_exit_code(folder))


if __name__ == "__main__":
    main()
