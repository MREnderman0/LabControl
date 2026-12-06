"""Model-owned hardware summary adapter."""

from lab_control.storage.hardware_records import matches, normalize

ADAPTER_ID = "coremorrow.e70_d3s_l"


def recognizes(report, folder):
    return matches(report, folder, ADAPTER_ID, ("E70.D3S-L",))


def summarize(report):
    return normalize(
        report, adapter_id=ADAPTER_ID, model="E70.D3S-L", stage_names={}, expected_models=("E70.D3S-L",)
    )


def publish_report(folder):
    from lab_control.storage.hardware_documents import refresh_after_batch
    from lab_control.storage.hardware_records import publish_report as publish

    publish(folder, summarize)
    refresh_after_batch(folder)
