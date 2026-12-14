"""Recording completion evidence independent of workers, sessions and filesystems."""

from dataclasses import dataclass
from typing import Any, Mapping

from lab_control.domain.instruments import DeviceError, MeasurementBatch, is_channel_overload


class CaptureIntegrity:
    """Fold journal events and committed frames into the same capture evidence."""

    def __init__(self) -> None:
        self._gaps: set[str] = set()
        self._latest = ""
        self.last_gap: dict[str, Any] = {}
        self.overload_counts: dict[str, int] = {}
        self.last_valid_at = ""
        self.started = self.finished = False
        self.finish_reason = ""
        self.has_data_gaps = False

    def event(self, event: str, details: Mapping[str, Any]) -> None:
        if event == "acquisition_started":
            self.started = True
        elif event == "acquisition_finished":
            self.finished = True
            if details.get("complete") is not True:
                self.finish_reason = str(details.get("error") or details.get("reason") or "采集提前结束")
        if event not in {"acquisition_interrupted", "acquisition_resumed", "acquisition_recovery_stopped"}:
            return
        key = str(details.get("id") or details.get("started_at") or "")
        self._gaps.add(key)
        if self.last_gap and details.get("started_at", "") < self.last_gap.get("started_at", ""):
            return
        if key != self._latest:
            self.last_gap = {}
        self._latest = key
        self.last_gap.update(details)
        self.last_gap.pop("timestamp", None)
        self.last_gap["event"] = event

    def frame(self, frame: Mapping[str, Any] | MeasurementBatch) -> None:
        if isinstance(frame, MeasurementBatch):
            timestamp, configuration = frame.timestamp, frame.configuration
            overloads = (m.channel for m in frame.measurements if m.channel_overload)
        else:
            timestamp, configuration = frame.get("timestamp", ""), frame.get("configuration") or {}
            overloads = (
                m.get("channel", 1)
                for m in frame["measurements"]
                if is_channel_overload(m.get("quality"), m["values"], m.get("axis"), m.get("metadata", {}))
            )
        gap = configuration.get("_acquisition_gap")
        if isinstance(gap, Mapping):
            self.event("acquisition_resumed", gap)
        self.has_data_gaps |= bool(configuration.get("has_data_gaps"))
        for channel in overloads:
            key = str(channel)
            self.overload_counts[key] = self.overload_counts.get(key, 0) + 1
        self.last_valid_at = timestamp

    def snapshot(self) -> dict[str, Any]:
        return dict(
            gap_count=len(self._gaps),
            has_data_gaps=self.has_data_gaps or bool(self._gaps),
            last_gap=dict(self.last_gap),
            overload_counts=dict(self.overload_counts),
            last_valid_at=self.last_valid_at,
            acquisition_warning="缺少采集收尾事件"
            if self.started and not self.finished
            else self.finish_reason,
        )


def capture_warning(state: Mapping[str, Any]) -> str:
    warnings = []
    if state.get("acquisition_warning"):
        warnings.append(str(state["acquisition_warning"]))
    if state.get("committed") == 0 and state.get("binary_done", True):
        warnings.append("无有效帧，不能作为完整记录")
    changes = state.get("configuration_discards", 0)
    total = state.get("discarded_frames", 0)
    if type(total) is not int or type(changes) is not int or not 0 <= changes <= total:
        warnings.append("无效帧统计无法核实")
    else:
        if changes:
            warnings.append(f"仪器配置变化，已舍弃 {changes} 帧无效数据")
        if revised := total - changes:
            warnings.append(f"采集请求变更，已舍弃 {revised} 帧旧请求数据")
    if state.get("gap_count"):
        gap = state["last_gap"] if isinstance(state.get("last_gap"), Mapping) else {}
        end = gap.get("resumed_at") or ("已恢复" if gap.get("event") == "acquisition_resumed" else "未恢复")
        warnings.append(
            f"存在 {state['gap_count']} 次采集缺口，最近一次 {gap.get('started_at', '')} 至 {end}"
        )
    elif state.get("has_data_gaps"):
        warnings.append("设备报告采集缺口")
    if overloads := state.get("overload_counts"):
        warnings.append(
            "通道过载，缺少数值：" + "、".join(f"CH{k} {v} 次" for k, v in overloads.items())
            if isinstance(overloads, Mapping)
            else "过载统计无法核实"
        )
    return "；".join(warnings)


def recording_problem(state: Mapping[str, Any]) -> str:
    """A successful CSV conversion cannot make an interrupted capture complete."""
    return str(
        state.get("error")
        or state.get("csv_error")
        or state.get("paused")
        or state.get("pause_reason")
        or state.get("stop_reason")
        or ""
    )


@dataclass(frozen=True)
class RecordingOutcome:
    paths: tuple[str, ...]
    received: int
    committed: int
    converted: int
    binary_error: str = ""
    csv_error: str = ""
    pause_reason: str = ""

    @property
    def error(self) -> str:
        return self.binary_error or self.csv_error or self.pause_reason


class RecordingError(DeviceError):
    """A failed recording with evidence of the data that was actually committed."""

    def __init__(self, outcome: RecordingOutcome, code: str = "recording_failed") -> None:
        super().__init__(
            outcome.error or outcome.pause_reason or "Recording buffer full; acquisition paused", code
        )
        self.outcome = outcome
