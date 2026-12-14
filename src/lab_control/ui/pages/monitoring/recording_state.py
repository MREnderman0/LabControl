"""Presentation of the existing recording lifecycle; no instrument or storage I/O."""

import time
from typing import Any

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QSizePolicy, QToolButton, QWidget

from lab_control.domain.recording import capture_warning, recording_problem
from lab_control.ui.styles import tokens as tk


def recording_phase(task: dict[str, Any]) -> str:
    if task.get("recording_preparing"):
        return "preparing"
    if task.get("recording"):
        return "recording"
    recorder = task.get("recording_state", {})
    return "draining" if recorder and not recorder.get("binary_done", False) else "idle"


def recording_save_notice(task: dict[str, Any]) -> str:
    if task.get("recording_preparing"):
        return "正在准备记录目录；准备完成后开始逐帧保存"
    state = task.get("recording_state", {})
    failures = task.get("recording_failures", ())
    previous = [f for f in failures if str(f.get("folder")) != str(state.get("folder"))]
    history = ""
    if previous:
        failure = previous[-1]
        history = f"此前批次保存未完整完成：{failure['error']}\n目录：{failure['folder']}"
    if not state:
        return history
    if state.get("error"):
        message = "原始数据保存未完成：" + str(state["error"])
    elif state.get("csv_error"):
        message = "分析 CSV 生成失败（已提交的原始数据保留）：" + str(state["csv_error"])
    elif paused := recording_problem(state):
        message = f"记录不完整 · 已提交 {state.get('committed', 0)} 帧 · {paused}"
    elif state.get("binary_done") and state.get("committed") == 0:
        message = "没有生成有效数据 CSV"
    elif not state.get("binary_done"):
        message = (
            ("记录中" if task.get("recording") else "记录收尾中")
            + " · 原始数据已保存 "
            + str(state.get("committed", 0))
            + " 帧 · 分析 CSV 生成中"
        )
    elif state.get("converted", 0) < state.get("committed", 0):
        message = "原始数据已保存 · 分析 CSV 生成中"
    else:
        message = "原始数据已保存 · 分析 CSV 已完成"
    if warning := capture_warning(state):
        message = f"记录不完整 · {warning}\n{message}"
    if state.get("capacity_warning") and not state.get("binary_done"):
        message += "\n" + state["capacity_warning"]
    if state.get("folder"):
        message += "\n目录：" + str(state["folder"])
    return message + ("\n" + history if history else "")


def _property(widget: QWidget, name: str, value: Any) -> None:
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def update_recording_frame(frame: QWidget, task: dict[str, Any]) -> None:
    phase = recording_phase(task)
    _property(frame, "recordingFrame", True)
    _property(frame, "recordingPhase", phase)
    hint = {
        "preparing": "本设备正在准备记录目录；尚未开始保存采集帧。",
        "recording": "本设备正在记录；保存范围以当前记录任务为准。",
        "draining": "本设备正在收尾：等待已接收数据写入二进制记录。",
        "idle": "",
    }[phase]
    if frame.toolTip() != hint:
        frame.setToolTip(hint)


def _icon(stop: bool) -> QIcon:
    icon = QIcon()
    for ratio in (1, 2, 3):
        pixmap = QPixmap(16 * ratio, 16 * ratio)
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(tk.ERR))
        if stop:
            painter.drawRoundedRect(QRectF(3, 3, 10, 10), 1.5, 1.5)
        else:
            painter.drawEllipse(QRectF(3, 3, 10, 10))
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class RecordingButton(QToolButton):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("recordButton")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setIconSize(QSize(14, 14))
        self.setProperty("buttonSize", "compact")
        self.setMinimumWidth(108)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.icons = {False: _icon(False), True: _icon(True)}
        self.refresh({}, connected=False, busy=False, locked=False)

    def refresh(self, task: dict[str, Any], *, connected: bool, busy: bool, locked: bool) -> None:
        phase = recording_phase(task)
        _property(self, "recordingPhase", phase)
        text = {"idle": "开始记录", "preparing": "准备中…", "recording": "停止记录", "draining": "收尾中…"}[
            phase
        ]
        if phase == "recording":
            started = task.get("recording_started_at")
            if isinstance(started, (int, float)) and started > 0:
                text = f"停止记录 {_format_elapsed(time.monotonic() - started)}"
        if self.text() != text:
            self.setText(text)
            self.setAccessibleName(text)
            self.updateGeometry()
        self.setIcon(self.icons[phase != "idle"])
        self.setEnabled(
            bool(
                (connected or (task.get("recovering") and phase == "recording"))
                and task.get("running")
                and not busy
                and phase not in {"draining", "preparing"}
            )
            and (phase == "recording" or not locked)
        )
        self.setToolTip(
            "正在准备保存目录；停止监测可取消本次记录准备。"
            if phase == "preparing"
            else "等待二进制记录收尾；完成后可再次记录，CSV 转换在后台继续。"
            if phase == "draining"
            else "停止记录并继续监测"
            if phase == "recording"
            else "逐帧保存监测数据"
            if self.isEnabled()
            else "开始监测且当前操作完成后可记录"
        )
