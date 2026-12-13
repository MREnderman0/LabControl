"""Device-management view for native phase-noise rounds."""

from datetime import datetime

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lab_control.ui.kit.numeric import ReadingDelegate, ReadingLabel, number_text
from lab_control.ui.styles import tokens as tk
from lab_control.ui.widgets.workspace_combo import WorkspaceComboBox

COLORS = tk.CHANNEL_COLORS
METRICS = (
    ("carrier_hz", "载波频率", "Hz"),
    ("carrier_dbm", "载波电平", "dBm"),
    ("attenuation_db", "衰减", "dB"),
    ("rbw_percent", "RBW", "%"),
    ("xcorr", "互相关", "×"),
    ("estimated_s", "预计用时", "s"),
)


class PhaseRoundView(QWidget):
    """Presentation for paired phase-noise and Allan-deviation traces."""

    def __init__(self, plot, labels):
        super().__init__()
        self.key = ""
        self.last = {}
        self.baseline = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        actions = QHBoxLayout()
        self.single, self.cont, self.stop, self.preview = [
            QPushButton(t) for t in ("单次采集", "连续采集", "停止", "读取当前结果")
        ]
        self.single.setObjectName("primaryButton")
        for b in (self.single, self.cont, self.stop, self.preview):
            actions.addWidget(b)
        self.status = QLabel("准备就绪")
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        actions.addWidget(self.status, 1)
        layout.addLayout(actions)
        bar = QFrame()
        bar.setObjectName("operationCard")
        summary = QGridLayout(bar)
        self.metrics = {}
        for col, (key, metric_name, _) in enumerate(METRICS):
            caption = QLabel(metric_name)
            caption.setObjectName("mutedText")
            self.metrics[key] = ReadingLabel("—")
            self.metrics[key].setProperty("role", "value")
            summary.addWidget(caption, 0, col)
            summary.addWidget(self.metrics[key], 1, col)
            summary.setColumnStretch(col, 1)
        layout.addWidget(bar)
        body = QSplitter(Qt.Orientation.Horizontal)
        charts = QSplitter(Qt.Orientation.Vertical)
        self.pn = plot("单边带相噪谱", "频偏", "Hz", "相噪", "dBc/Hz", False)
        self.adev = plot("Allan 偏差", "平均时间 τ", "s", "分数频率偏差 σᵧ", "", True)
        for chart in (self.pn, self.adev):
            chart.getAxis("left").setWidth(68)
        self.adev.getPlotItem().legend.hide()
        charts.addWidget(self.pn)
        charts.addWidget(self.adev)
        charts.setSizes([345, 245])
        body.addWidget(charts)
        aside = QWidget()
        side = QVBoxLayout(aside)
        side.setContentsMargins(7, 1, 3, 2)
        title = QLabel("Spot Noise · dBc/Hz")
        title.setObjectName("controlTitle")
        side.addWidget(title)
        self.spots = QTableWidget(0, 3)
        self.spots.setItemDelegate(ReadingDelegate(self.spots))
        self.spots.setHorizontalHeaderLabels(["迹线", "频偏 (Hz)", "相噪 (dBc/Hz)"])
        self.spots.verticalHeader().setMinimumSectionSize(18)
        self.spots.verticalHeader().setDefaultSectionSize(23)
        self.spots.verticalHeader().hide()
        self.spots.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.spots.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.spots.setShowGrid(False)
        self.spots.setAlternatingRowColors(True)
        self.spots.horizontalHeader().setMinimumSectionSize(60)
        self.spots.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.spots.setMinimumHeight(105)
        side.addWidget(self.spots, 1)
        title = QLabel("测量参数")
        title.setObjectName("controlTitle")
        side.addWidget(title)
        form = QFormLayout()
        self.fields = {}
        for name, label in labels.items():
            field = QLineEdit()
            field.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.fields[name] = field
            if name == "attenuation_db":
                row = QHBoxLayout()
                self.att_mode = WorkspaceComboBox()
                self.att_mode.addItems(["自动", "手动"])
                row.addWidget(self.att_mode)
                row.addWidget(field, 1)
                form.addRow(label, row)
            else:
                form.addRow(label, field)
        side.addLayout(form)
        row = QHBoxLayout()
        self.read_button, self.apply = QPushButton("刷新参数"), QPushButton("应用")
        row.addWidget(self.read_button)
        row.addWidget(self.apply)
        side.addLayout(row)
        self.open = QPushButton("打开采集目录")
        side.addWidget(self.open)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(aside)
        scroll.setMinimumWidth(255)
        body.addWidget(scroll)
        body.setStretchFactor(0, 1)
        body.setSizes([780, 295])
        layout.addWidget(body, 1)
        self.stamp = QLabel("")
        self.stamp.setObjectName("mutedText")
        layout.addWidget(self.stamp)

    def set_settings(self, values, *, preserve=False):
        old_auto = self.baseline.get("attenuation_auto")
        new_auto = values.get("attenuation_auto", True)
        dirty_mode = old_auto is not None and old_auto != (self.att_mode.currentIndex() == 0)
        self.baseline = values
        if not preserve or not dirty_mode:
            self.att_mode.blockSignals(True)
            self.att_mode.setCurrentIndex(0 if new_auto else 1)
            self.att_mode.blockSignals(False)
        for name, _, unit in METRICS:
            v = values.get(name)
            if name == "estimated_s" and v is not None:
                text = f"约 {v:.1f} s"
            elif name == "carrier_hz" and v is not None and v >= 1e6:
                scale, label = (1e9, "GHz") if v >= 1e9 else (1e6, "MHz")
                text = f"{number_text(v / scale)} {label}"
            else:
                text = "—" if v is None else f"{number_text(v)} {unit}"
            self.metrics[name].setText(text)
        for name, field in self.fields.items():
            if preserve and field.isModified():
                continue
            v = values.get(name)
            field.setText("" if v is None else f"{v:.15g}")
            field.setModified(False)

    def draw(self, *, preserve_drafts=False):
        self.pn.clear()
        self.adev.clear()
        self.spots.setRowCount(0)
        self.stamp.clear()
        if self.key not in self.last:
            self.set_settings({})
            return
        frame, _ = self.last[self.key]
        cfg = frame["configuration"]
        self.set_settings(cfg["settings"], preserve=preserve_drafts)
        for c in frame["measurements"]:
            x, y, m = c["axis"], c["values"], c["metadata"]
            if c["quantity"] == "adev":
                valid = np.asarray(y) > 0
                self.adev.plot(x[valid], y[valid], pen=pg.mkPen(COLORS[0], width=2))
            else:
                t = m["trace"]
                self.pn.plot(
                    x,
                    y,
                    pen=pg.mkPen(COLORS[(t - 1) % len(COLORS)], width=2),
                    name=f"窗口 {m['window']} · T{t}",
                )
        by_offset: dict[float, dict[tuple[int, int], float]] = {}
        traces = sorted({(s["window"], s["trace"]) for s in cfg["spot_noise"]})
        for spot in cfg["spot_noise"]:
            by_offset.setdefault(spot["offset_hz"], {})[(spot["window"], spot["trace"])] = spot["dbc_hz"]
        self.spots.setColumnCount(1 + len(traces))
        self.spots.setHorizontalHeaderLabels(["频偏 (Hz)"] + [f"W{w}·T{t}" for w, t in traces])
        for row, (offset, levels) in enumerate(sorted(by_offset.items())):
            self.spots.insertRow(row)
            values = [f"{number_text(offset)}"] + [
                f"{number_text(levels[t], 2)}" if t in levels else "—" for t in traces
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
                self.spots.setItem(row, col, item)
        label = "面板已有结果 · 读取于" if cfg["origin"] == "display" else "最近完成轮次"
        stamp = datetime.fromisoformat(frame["timestamp"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        self.stamp.setText(f"{label}  {stamp}")

    def open_folder(self):
        if self.key in self.last:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last[self.key][1])))
