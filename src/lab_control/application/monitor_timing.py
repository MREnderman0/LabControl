"""The workspace has one cadence. Only explicit API arguments enable subsampling."""

from lab_control.application.acquisition_pipeline import validate_cadence
from lab_control.application.catalog import instrument_category
from lab_control.domain.instruments import ValidationError


def workspace_timing(
    runtime, device_id: str, mode: str, record: dict, task: dict, *, fallback: float = 0.0
) -> dict:
    default = {
        "optical_spectrometer": 10.0,
        "power_supply": 1.0,
        "spectrum_analyzer": 0.5,
        "oscilloscope": 0.5,
        "optical_power_meter": 0.5,
    }.get(instrument_category(record), fallback)
    key = f"monitor-timing/{mode}/{device_id}"
    preferences = runtime.monitoring_preferences
    if key not in preferences:
        preferences.setdefault(key, runtime.repository.load_workspace(key, {}) if device_id else {})
    values = task if task.get("running") else preferences[key]
    try:
        interval = 0.0 if values.get("cadence") == "fastest" else float(values.get("interval", default))
        validate_cadence(interval, "interval")
    except (AttributeError, TypeError, ValueError, ValidationError):
        interval = default
    return dict(interval=interval, record_interval=None, cadence="interval", csv_interval=5)
