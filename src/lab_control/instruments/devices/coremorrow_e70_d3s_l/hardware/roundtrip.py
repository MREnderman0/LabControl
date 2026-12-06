"""One explicitly authorized CH1 position-feedback round trip, never a mode change."""

import statistics
import time
from typing import Any

from lab_control.domain.instruments import DeviceCommand, jsonable

from ..protocol import encode_numeric, numeric


def run_roundtrip(read, apply, reconnect, save, *, interval=0.15, increment_mrad=0.001):
    # Larger increments require an explicit caller choice; never retry at a
    # larger amplitude. Keep baseline noise below 30% of the 0.01 mrad test.
    if type(increment_mrad) not in (int, float) or increment_mrad not in (0.001, 0.01):
        raise ValueError("Supported explicitly selected increments: 0.001 or 0.01 mrad")
    noise_limit = min(increment_mrad, 0.003)
    evidence: dict[str, Any] = {
        "increment_mrad": increment_mrad,
        "stability_peak_to_peak_limit_mrad": noise_limit,
        "restoration_median_tolerance_mrad": 0.001,
        "restore_kind": "position_feedback",
        "original_setpoint_restored": False,
        "physical_motion_verified": False,
        "write": {"status": "blocked"},
        "restoration": {"status": "not_tested"},
    }
    sent = False
    baseline = None

    def sample(count):
        values = []
        for _ in range(count):
            row = read()
            if row["loop_mode"] != "CLOSED" or row["input_source"] != "DIGITAL":
                raise ValueError("CH1 must remain digital and closed-loop")
            values.append(row["measured_angle"])
            if interval:
                time.sleep(interval)
        return values

    try:
        values = sample(10)
        evidence["baseline_samples_mrad"] = values
        spread = max(values) - min(values)
        evidence["baseline_peak_to_peak_mrad"] = spread
        if spread > noise_limit + 1e-9:
            raise ValueError(f"Baseline peak-to-peak exceeds {noise_limit:g} mrad; no amplitude increase")
        baseline = round(statistics.median(values), 4)
        target = round(baseline + increment_mrad, 4)
        if abs(numeric(encode_numeric(target)) - numeric(encode_numeric(baseline)) - increment_mrad) > 1e-9:
            raise ValueError("Requested increment cannot be encoded exactly")
        evidence.update(baseline_mrad=baseline, requested_mrad=target)
        save(evidence)
        sent = True  # Treat exceptions as a possibly completed write.
        result = apply(DeviceCommand("angle", {"value": target}, 1, True))
        evidence["write"] = {
            "status": "passed" if result.outcome == "success" else "failed",
            "result": jsonable(result),
        }
        if result.outcome != "success":
            raise ValueError(result.error or result.outcome)
        post = sample(5)
        evidence["post_samples_mrad"] = post
        evidence["target_median_error_mrad"] = abs(statistics.median(post) - target)
        evidence["post_peak_to_peak_mrad"] = max(post) - min(post)
        evidence["feedback_delta_mrad"] = statistics.median(post) - statistics.median(values)
        evidence["feedback_exceeds_baseline_noise"] = abs(evidence["feedback_delta_mrad"]) > spread
        if (
            evidence["target_median_error_mrad"] > 0.003
            or evidence["post_peak_to_peak_mrad"] > noise_limit + 1e-9
        ):
            raise ValueError("Post-write feedback failed target/stability verification")
    except Exception as exc:
        evidence["error"] = str(exc)
        evidence["write"].update(status="failed" if sent else "blocked", reason=str(exc))
    finally:
        if sent and baseline is not None:
            save(evidence)
            try:
                # A fresh read-only connection clears uncertain cached state; it
                # does not replay the test write or any initialization command.
                reconnect()
                sample(1)
                restored = apply(DeviceCommand("angle", {"value": baseline}, 1, True))
                final = sample(10)
                error = abs(statistics.median(final) - baseline)
                stable = max(final) - min(final) <= noise_limit + 1e-9
                passed = restored.outcome == "success" and error <= 0.001 and stable
                evidence["restoration"] = {
                    "status": "passed" if passed else "failed",
                    "result": jsonable(restored),
                    "samples_mrad": final,
                    "median_error_mrad": error,
                    "stable": stable,
                    "reason": "Position feedback compared to measured baseline; target register unavailable",
                }
            except Exception as exc:
                evidence["restoration"] = {"status": "failed", "reason": str(exc), "final_state": "unknown"}
        save(evidence)
    return evidence
