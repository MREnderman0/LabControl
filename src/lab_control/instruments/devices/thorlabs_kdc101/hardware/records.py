"""KDC101 version-one hardware record conversion."""

from lab_control.storage.hardware_records import matches, normalize


def recognizes(report, folder):
    return matches(report, folder, "thorlabs.kdc101", ("KDC101",))


def summarize(report):
    return normalize(
        report, adapter_id="thorlabs.kdc101", model="KDC101", stage_names={}, expected_models=("KDC101",)
    )
