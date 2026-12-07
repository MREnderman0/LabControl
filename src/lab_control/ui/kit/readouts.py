"""Readouts: strip of label/value cells, a large single reading and a range position bar."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from lab_control.ui.kit.base import ElideLabel, set_property
from lab_control.ui.kit.numeric import ReadingLabel, number_text
from lab_control.ui.styles import tokens as tk


class ReadoutCell(QFrame):
    def __init__(self, label: str, *, highlight: bool = False) -> None:
        super().__init__()
        self.setObjectName("readoutCell")
        self.setProperty("highlight", highlight)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 9, 16, 9)
        layout.setSpacing(1)
        self.label = ElideLabel(label)
        self.label.setObjectName("readoutLabel")
        self.value = ReadingLabel("—")
        self.value.setObjectName("readoutValue")
        layout.addWidget(self.label)
        layout.addWidget(self.value)

    def set(self, value: str, label: str | None = None) -> None:
        if self.value.full_text != value:
            self.value.setText(value)
        if label is not None and self.label.text() != label:
            self.label.setText(label)


class ReadoutStrip(QFrame):
    """``embedded`` drops the outer border so the strip can sit inside a card header."""

    def __init__(
        self, cells: dict[str, str], highlight: tuple[str, ...] = (), *, embedded: bool = False
    ) -> None:
        super().__init__()
        self.setObjectName("readoutStrip")
        self.setProperty("embedded", embedded)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.grid = layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.cells = {key: ReadoutCell(label, highlight=key in highlight) for key, label in cells.items()}
        self.columns = 0
        self._arrange(self.width())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._arrange(event.size().width())

    def _arrange(self, width: int) -> None:
        columns = min(len(self.cells), max(1, width // 132))
        if columns == self.columns:
            return
        for column in range(self.columns):
            self.grid.setColumnStretch(column, 0)
        self.columns = columns
        compact = columns < len(self.cells)
        for index, cell in enumerate(self.cells.values()):
            layout = cell.layout()
            assert layout is not None
            layout.setContentsMargins(
                7 if compact else 12, 4 if compact else 9, 7 if compact else 12, 4 if compact else 9
            )
            self.grid.addWidget(cell, index // columns, index % columns)
            self.grid.setColumnStretch(index % columns, 1)
            # The strip draws its own outer border; the row's last cell needs no inner rule.
            set_property(cell, "last", index % columns == columns - 1 or index == len(self.cells) - 1)

    def set(self, key: str, value: str, label: str | None = None) -> None:
        self.cells[key].set(value, label)


class _FullWidthReading(ReadingLabel):
    """Prefers the width of the full reading, so a layout only shortens it when space runs out."""

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        width = self.fontMetrics().horizontalAdvance(self.full_text) + 4
        return QSize(width + self.contentsMargins().left() + self.contentsMargins().right(), hint.height())

    def setText(self, text):  # noqa: N802
        super().setText(text)
        self.updateGeometry()


class BigReadout(QWidget):
    """Primary reading of a control card: caption, large monospaced value and its unit.

    ``value`` is a width-aware ``ReadingLabel``; ``set`` keeps unchanged text untouched so
    frequent refreshes do not relayout the card.
    """

    def __init__(self, caption: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("bigReadout")
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        self.caption = ElideLabel(caption, self)
        self.caption.setObjectName("bigReadoutCaption")
        column.addWidget(self.caption)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.value = _FullWidthReading("—", self)
        self.value.setObjectName("bigReadoutValue")
        self.value.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.unit = ElideLabel("", self)
        self.unit.setObjectName("bigReadoutUnit")
        row.addWidget(self.value, 0, Qt.AlignmentFlag.AlignBaseline)
        row.addWidget(self.unit, 0, Qt.AlignmentFlag.AlignBaseline)
        row.addStretch(1)
        column.addLayout(row)

    def set(self, value: str, unit: str | None = None, caption: str | None = None) -> None:
        if self.value.full_text != value:
            self.value.setText(value)
        if unit is not None and self.unit.text() != unit:
            self.unit.setText(unit)
        if caption is not None and self.caption.text() != caption:
            self.caption.setText(caption)


class RangeBar(QWidget):
    """Where a reading sits inside its range: track, filled position and an optional target mark.

    Used under a ``BigReadout`` for positioners and setpoint channels. ``set_value`` and
    ``set_target`` accept ``None`` to hide the mark; out-of-range values are pinned to the end
    of the track and drawn in the error color, never silently clamped into range.
    """

    TRACK = 4

    def __init__(self, color: str = tk.ACCENT, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("rangeBar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._color = color
        self._low: float | None = None
        self._high: float | None = None
        self._unit = ""
        self._value: float | None = None
        self._target: float | None = None

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(160, 18 + self.fontMetrics().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(60, self.sizeHint().height())

    def set_color(self, color: str) -> None:
        if color != self._color:
            self._color = color
            self.update()

    def set_range(self, low: float | None, high: float | None, unit: str = "") -> None:
        if (low, high, unit) != (self._low, self._high, self._unit):
            self._low, self._high, self._unit = low, high, unit
            self.update()

    def set_value(self, value: float | None) -> None:
        if value != self._value:
            self._value = value
            self.update()

    def set_target(self, value: float | None) -> None:
        if value != self._target:
            self._target = value
            self.update()

    def has_range(self) -> bool:
        return (
            self._low is not None
            and self._high is not None
            and math.isfinite(self._low)
            and math.isfinite(self._high)
            and self._high > self._low
        )

    def _position(self, value: float, left: float, width: float) -> tuple[float, bool]:
        assert self._low is not None and self._high is not None
        ratio = (value - self._low) / (self._high - self._low)
        inside = 0.0 <= ratio <= 1.0
        return left + max(0.0, min(1.0, ratio)) * width, inside

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Inset so end marks and the target triangle stay whole at either limit.
        left, width = 5.0, max(1.0, self.width() - 10.0)
        top = 7.0
        track = QRectF(left, top, width, self.TRACK)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(tk.SURFACE_2 if self.isEnabled() else tk.SURFACE))
        painter.drawRoundedRect(track, 2, 2)
        painter.setPen(QPen(QColor(tk.BORDER_STRONG), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(track.adjusted(-0.5, -0.5, 0.5, 0.5), 2.5, 2.5)
        ranged = self.has_range()
        enabled = self.isEnabled()
        if ranged and self._value is not None and math.isfinite(self._value):
            x, inside = self._position(self._value, left, width)
            color = QColor(self._color if inside else tk.ERR)
            if not enabled:
                color = QColor(tk.TEXT_3)
            fill = QColor(color)
            fill.setAlphaF(0.32)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(left, top, max(0.0, x - left), self.TRACK), 2, 2)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(x - 1.5, top - 4, 3, self.TRACK + 8), 1.5, 1.5)
        if ranged and self._target is not None and math.isfinite(self._target):
            x, inside = self._position(self._target, left, width)
            path = QPainterPath()
            path.moveTo(QPointF(x - 4.5, 0.5))
            path.lineTo(QPointF(x + 4.5, 0.5))
            path.lineTo(QPointF(x, 5.5))
            path.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tk.ACCENT if inside else tk.ERR))
            painter.drawPath(path)
        painter.setPen(QColor(tk.TEXT_3))
        painter.setFont(self.font())
        text_top = top + self.TRACK + 5
        rect = QRectF(0, text_top, self.width(), self.height() - text_top)
        if ranged:
            assert self._low is not None and self._high is not None
            unit = f" {self._unit}" if self._unit else ""
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignLeft), number_text(round(self._low, 9)))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignRight), number_text(round(self._high, 9)) + unit)
        else:
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignLeft), "范围未确认")
