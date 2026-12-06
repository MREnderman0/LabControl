import pytest

from lab_control.domain.instruments import ApplyResult
from lab_control.instruments.devices.coremorrow_e70_d3s_l.hardware.roundtrip import run_roundtrip


def test_feedback_roundtrip_and_failed_restoration_are_reported():
    current = [4.2]
    writes = []

    def read():
        return dict(loop_mode="CLOSED", input_source="DIGITAL", measured_angle=current[0])

    def apply(command):
        writes.append(command.parameters["value"])
        current[0] = writes[-1]
        return ApplyResult("success", "angle", command.parameters)

    result = run_roundtrip(read, apply, lambda: None, lambda e: None, interval=0)
    assert writes == [4.201, 4.2]
    assert result["restoration"]["status"] == "passed"
    assert not result["original_setpoint_restored"] and not result["physical_motion_verified"]

    def failed_reconnect():
        raise RuntimeError("restore connection failed")

    result = run_roundtrip(read, apply, failed_reconnect, lambda e: None, interval=0)
    assert result["restoration"]["status"] == "failed"
    assert result["restoration"]["final_state"] == "unknown"
    assert len(writes) == 3


def test_unstable_baseline_does_not_write_or_increase_delta():
    values = iter([4.2, 4.203] * 5)
    writes = []
    result = run_roundtrip(
        lambda: dict(loop_mode="CLOSED", input_source="DIGITAL", measured_angle=next(values)),
        writes.append,
        lambda: None,
        lambda e: None,
        interval=0,
    )
    assert result["write"]["status"] == "blocked"
    assert result["increment_mrad"] == 0.001 and not writes


def test_explicit_001_increment_with_observed_noise_restores_ch1_only():
    current = [4.2]
    reads = [0]
    writes = []

    def read():
        reads[0] += 1
        # Baseline noise observed in the earlier blocked 0.001 mrad test.
        value = current[0] + (-0.0007 if reads[0] % 2 else 0.0008)
        return dict(loop_mode="CLOSED", input_source="DIGITAL", measured_angle=value)

    def apply(command):
        writes.append(command)
        current[0] = command.parameters["value"]
        return ApplyResult("success", "angle", command.parameters)

    result = run_roundtrip(read, apply, lambda: None, lambda e: None, interval=0, increment_mrad=0.01)
    assert result["write"]["status"] == result["restoration"]["status"] == "passed"
    assert len(writes) == 2 and all(c.channel == 1 and c.operation == "angle" for c in writes)
    assert writes[0].parameters["value"] - writes[1].parameters["value"] == pytest.approx(0.01)
    assert result["stability_peak_to_peak_limit_mrad"] == 0.003
    assert result["restoration_median_tolerance_mrad"] == 0.001


def test_001_increment_still_blocks_unstable_feedback():
    values = iter([4.2, 4.204] * 5)
    writes = []
    result = run_roundtrip(
        lambda: dict(loop_mode="CLOSED", input_source="DIGITAL", measured_angle=next(values)),
        writes.append,
        lambda: None,
        lambda e: None,
        interval=0,
        increment_mrad=0.01,
    )
    assert result["write"]["status"] == "blocked" and not writes
