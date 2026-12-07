"""Readout strip: label over value cells, used in chart card headers and on its own."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from lab_control.ui.kit.base import ElideLabel
from lab_control.ui.kit.numeric import ReadingLabel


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
