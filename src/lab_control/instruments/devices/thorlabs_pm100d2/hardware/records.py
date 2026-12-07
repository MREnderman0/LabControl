"""PM100D2 version-one hardware record conversion."""

from lab_control.storage.hardware_records import matches, normalize


def recognizes(report, folder):
    return matches(report, folder, "thorlabs.pm100d2", ("PM100D2",))


def summarize(report):
    return normalize(
        report, adapter_id="thorlabs.pm100d2", model="PM100D2", stage_names={}, expected_models=("PM100D2",)
    )
