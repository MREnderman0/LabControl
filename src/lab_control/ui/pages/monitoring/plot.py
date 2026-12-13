from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from datetime import datetime
from typing import Any

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from lab_control.application.acquisition_pipeline import validate_displayed_batch
from lab_control.application.controls import DataSource
from lab_control.application.monitoring import MonitorFrame
from lab_control.domain.instruments import DeviceError
from lab_control.ui.kit.numeric import number_text
from lab_control.ui.pages.monitoring.scalar_readouts import ScalarReadouts
from lab_control.ui.pages.monitoring.trace_view import TraceView
from lab_control.ui.styles import tokens as tk
from lab_control.ui.widgets.plot_export import InstrumentMenuCanvas, PublicationViewBox


class MonitoringPlotItem(pg.PlotItem):
    """Trace fit uses the application's one-shot policy, not continuous autorange."""

    fit_requested = Signal()
    one_shot_fit = False

    def autoBtnClicked(self) -> None:  # noqa: N802
        if self.one_shot_fit:
            self.fit_requested.emit()
        else:
            super().autoBtnClicked()


class LivePlot(QWidget):
    y_axis_label: str | None = None
    canvas_type = InstrumentMenuCanvas
    trace_view_type = TraceView

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.value = ScalarReadouts()
        layout.addWidget(self.value)
        self.plot_item = MonitoringPlotItem(viewBox=PublicationViewBox())
        self.plot_item.fit_requested.connect(self.fit_current)
        self.plot = self.canvas_type(
            background=tk.CHART_BG, plotItem=self.plot_item, restore_view=self.fit_current
        )
        self.plot.showGrid(x=True, y=True, alpha=0.16)
        self.plot.addLegend(
            offset=(8, 8),
            labelTextColor=tk.TEXT_2,
            brush=pg.mkBrush(22, 23, 26, 215),
            pen=pg.mkPen(tk.BORDER),
        )
        self.plot.setMinimumSize(150, 170)
        layout.addWidget(self.plot, 1)
        self.meta = QLabel("尚无数据 · 选择设备后开始监测")
        self.meta.setWordWrap(True)
        self.meta.setObjectName("mutedText")
        layout.addWidget(self.meta)
        self.curves: dict[tuple[int, str], Any] = {}
        self.history: dict[tuple[int, str], deque[tuple[float, float]]] = defaultdict(
            lambda: deque(maxlen=1200)
        )
        self.last_token: tuple | None = None
        self.unit_signature: tuple[str, str] | None = None
        self.axis_signature: tuple | None = None
        self.displayed_frame: MonitorFrame | None = None
        self.readout_context: tuple | None = None
        self.readout_quantities: tuple[str, ...] = ()
        self.trace_view = self.trace_view_type(self.plot)

    def reset(self) -> None:
        self.plot.clear()
        self.curves.clear()
        self.history.clear()
        self.last_token = None
        self.unit_signature = None
        self.axis_signature = None
        self.displayed_frame = None
        self.readout_context = None
        self.readout_quantities = ()
        self.trace_view.reset()
        self.plot_item.one_shot_fit = False
        self.plot_item.showButtons()
        self.plot.enableAutoRange()
        self.value.clear()
        self.meta.setText("尚无数据")

    def display_measurement(self, measurement):
        return measurement

    def show_frame(self, frame: MonitorFrame, source: DataSource, channels: tuple[int, ...]) -> None:
        token = (
            frame.session_id,
            frame.sequence,
            frame.received_at,
            frame.batch.timestamp,
            frame.configuration_version,
            source.key,
            channels,
        )
        if token == self.last_token:
            return
        if (
            source.kind == "scalar"
            and self.last_token is not None
            and (token[0], token[-2:]) == (self.last_token[0], self.last_token[-2:])
            and (frame.received_at, frame.sequence) <= (self.last_token[2], self.last_token[1])
        ):
            # Pages may replay their bounded recent-frame window on every UI tick.
            # Keep trend time ordered, with each frame represented exactly once.
            return
        wanted = [
            m
            for m in frame.batch.measurements
            if m.channel in channels and (not source.measurement or m.quantity == source.measurement)
        ]
        candidate = replace(frame, batch=replace(frame.batch, measurements=tuple(wanted)))
        valid = True
        try:
            validate_displayed_batch(candidate.batch)
        except DeviceError:
            # A failed update must not replace the valid snapshot still on screen.
            if any(np.asarray(m.values).size for m in wanted):
                return
            valid = False  # Preserve the existing "unknown" scalar display.
        self.last_token = token
        if valid:
            wanted = [self.display_measurement(m) for m in wanted]
        stable_trace = source.kind in {"spectrum", "waveform"}
        self.plot_item.one_shot_fit = stable_trace
        if stable_trace and valid:
            # Fit raw arrays first: peak decimation at the initial seconds-wide
            # viewport can turn a microsecond trace into zero display points.
            points = [(np.asarray(m.axis), np.asarray(m.values)) for m in wanted if m.axis is not None]
            self.trace_view.update(
                candidate, source.key, channels, points, waveform=source.kind == "waveform"
            )
        used = set()
        readings: dict[tuple[int, str], tuple[str, str]] = {}
        for measurement in wanted:
            values = np.asarray(measurement.values)
            key = (measurement.channel, measurement.quantity)
            if not values.size:
                text = measurement.metadata.get("display_value")
                if measurement.channel_overload:
                    text = "过载"
                    now = datetime.fromisoformat(frame.batch.timestamp).timestamp()
                    self.history[key].append((now, np.nan))
                    while self.history[key] and now - self.history[key][0][0] > 600:
                        self.history[key].popleft()
                readings[key] = ("未知" if text is None else str(text), measurement.unit)
                continue
            unit = measurement.unit
            if np.iscomplexobj(values):
                if source.view == "phase":
                    values, unit = np.angle(values, deg=True), "°"
                else:
                    with np.errstate(divide="ignore"):
                        values = 20 * np.log10(np.abs(values))
                    unit = "dB"
            signature = (unit, measurement.axis_unit)
            if self.unit_signature is not None and self.unit_signature != signature:
                self.history.clear()
            self.unit_signature = signature
            if measurement.axis is None:
                now = datetime.fromisoformat(frame.batch.timestamp).timestamp()
                history = self.history[key]
                history.append((now, float(values[-1])))
                while history and now - history[0][0] > 600:
                    history.popleft()
                x, y = np.asarray(history).T
                x = x - now
                axis_label, axis_unit = "相对当前时间", "s"
            else:
                x, y = np.asarray(measurement.axis), values
                axis_unit = measurement.axis_unit
                axis_label = {"s": "时间", "Hz": "频率", "nm": "波长", "index": "样本序号"}.get(
                    axis_unit, "坐标"
                )
                if measurement.metadata.get("axis_kind") == "transfer_sample_index":
                    axis_label = "传输样本序号（频率未核实）"
            if key not in self.curves:
                color = tk.channel_color(measurement.channel)
                curve = self.plot.plot(pen=pg.mkPen(color, width=1), name=f"CH {measurement.channel}")
                curve.setDownsampling(auto=True, method="peak")
                curve.setClipToView(True)
                self.curves[key] = curve
            self.curves[key].setData(
                x, y, connect="finite", symbol="o" if len(x) == 1 else None, symbolSize=5, useCache=False
            )
            self.curves[key].show()
            used.add(key)
            log_x = source.quantity in {"phase_noise", "am_noise", "stability"} and bool(np.all(x > 0))
            y_label = self.y_axis_label or source.label
            axis_signature = (
                axis_label,
                axis_unit,
                y_label,
                unit,
                log_x,
                source.quantity == "stability",
            )
            if axis_signature != self.axis_signature:
                self.plot.setLabel("bottom", axis_label, units=axis_unit or None)
                self.plot.setLabel("left", y_label, units=unit or None)
                self.plot.setLogMode(x=log_x, y=source.quantity == "stability")
                self.axis_signature = axis_signature
            readings[key] = (number_text(float(values[-1])), unit)
        for key, curve in self.curves.items():
            if key not in used:
                curve.hide()
        # Keep selected channel slots even when a frame has no value for one.
        # Sorting also prevents device report order from moving the readouts.
        context = (frame.session_id, source, tuple(sorted(set(channels))))
        quantities = {m.quantity for m in wanted}
        if context == self.readout_context:
            quantities.update(self.readout_quantities)
        quantities.discard("")
        self.readout_context = context
        self.readout_quantities = tuple(sorted(quantities)) or (source.measurement or source.quantity,)
        keys = tuple(
            (channel, quantity) for channel in sorted(set(channels)) for quantity in self.readout_quantities
        )
        self.value.show_values(keys, readings)
        self.value.setVisible(
            source.kind == "scalar" or source.view == "number" or any(len(m.values) <= 1 for m in wanted)
        )
        quality = " / ".join(sorted({m.quality.value for m in wanted}))
        count = (
            " · 实收 " + " / ".join(f"CH {m.channel}: {len(m.values)} 点" for m in wanted)
            if stable_trace
            else ""
        )
        complete = (
            " · 按仪器完整波形读取"
            if frame.batch.performance.get("requested_points_is_not_a_hardware_limit")
            else ""
        )
        self.meta.setText(
            f"{frame.batch.timestamp} · {quality} · 配置版本 {frame.configuration_version}{count}{complete}"
        )
        self.displayed_frame = candidate if valid else None

    def fit_current(self) -> None:
        if self.trace_view.active:
            self.trace_view.fit()
        else:
            self.plot.autoRange()
