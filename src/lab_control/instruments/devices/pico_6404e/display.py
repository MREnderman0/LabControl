"""Translate the saved channel configuration into the physical scope grid."""

from lab_control.domain.instruments import Measurement, MeasurementBatch
from lab_control.domain.oscilloscope import ScopeDisplay


def scope_display(measurement: Measurement, batch: MeasurementBatch) -> ScopeDisplay | None:
    config = batch.configuration
    settings = config.get("channels", {})
    channel = settings.get(measurement.channel, settings.get(str(measurement.channel)))
    if channel is None or measurement.axis is None or not len(measurement.axis):
        return None
    start, stop = float(measurement.axis[0]), float(measurement.axis[-1])
    duration = stop - start if len(measurement.axis) > 1 else config["sample_interval_s"]
    return ScopeDisplay.parse(
        dict(
            units_per_div=float(channel["range"]) / 4,
            reference_value=-float(channel["offset"]),
            seconds_per_div=duration / 10,
            time_center=(start + stop) / 2,
        )
    )
