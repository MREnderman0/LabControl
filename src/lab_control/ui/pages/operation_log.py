"""Read-only operation log: the daily JSONL audit files in the runtime ``logs`` folder."""

from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from lab_control.ui.kit import icons
from lab_control.ui.kit.base import plain_tooltip
from lab_control.ui.pages.mcp_labels import ACTION_LABELS, STATE_LABELS
from lab_control.ui.styles import tokens as tk
from lab_control.ui.widgets.workspace_combo import WorkspaceComboBox

MAX_ENTRIES = 5000
EVENT_LABELS = {
    "scan_started": "开始扫描",
    "scan_finished": "扫描完成",
    "discovery_result": "发现结果",
    "connected": "已连接",
    "disconnected": "已断开",
    "connection_failed": "连接失败",
    "manual_reconnect_succeeded": "手动重连成功",
    "manual_reconnect_failed": "手动重连失败",
    "serial_autoconnect_error": "串口自动连接异常",
    "bulk_connection_item": "批量连接 · 单台结果",
    "bulk_connection_finished": "批量连接完成",
    "capabilities_refreshed": "能力刷新",
    "capability_publish_failed": "能力发布失败",
    "slot_created": "新建功能槽位",
    "slot_renamed": "重命名功能槽位",
    "slot_deleted": "删除功能槽位",
    "operation_requested": "参数操作请求",
    "operation_completed": "参数操作完成",
    "operation_failed": "参数操作失败",
    "settings_sync_state": "参数同步状态",
    "control_release_failed": "控制释放失败",
    "acquisition_setup_started": "采集准备",
    "acquisition_started": "开始采集",
    "acquisition_statistics": "采集统计",
    "monitor_started": "开始监测",
    "monitor_paused": "暂停监测",
    "monitor_save_timing": "监测保存耗时",
    "monitor_settle_expired": "监测等待超时",
    "recording_completed": "记录完成",
    "capture_save_failed": "单帧保存失败",
    "stream_failed": "数据流失败",
    "stream_cleanup_failed": "数据流清理失败",
    "frame_listener_failed": "帧监听失败",
    "listener_error": "监听异常",
    "cleanup_failed": "清理失败",
    "agent_grant_created": "MCP 设备授权",
    "agent_grant_revoked": "撤销 MCP 授权",
    "agent_acquisition_started": "MCP 采集",
    "agent_task_finished": "MCP 任务结束",
    "agent_request_accepted": "MCP 已接受请求",
    "agent_desktop_grant_updated": "MCP 设备授权更新",
    "agent_tracking_failed": "MCP 任务跟踪失败",
    "agent_firewall_requested": "申请防火墙规则",
    "agent_firewall_completed": "防火墙规则完成",
}
CATEGORIES = (
    ("all", "全部"),
    ("device", "设备与连接"),
    ("operation", "参数操作"),
    ("acquisition", "采集与数据"),
    ("agent", "MCP 与网络"),
    ("problem", "异常"),
)
DEVICE_EVENTS = (
    "scan_",
    "discovery_",
    "connect",
    "disconnect",
    "manual_reconnect",
    "serial_",
    "bulk_connection",
    "slot_",
    "capabilit",
)
APPLY_PROBLEMS = {"partial": "部分完成", "uncertain": "结果未确认", "rejected": "已拒绝"}


@dataclass(frozen=True)
class LogEntry:
    timestamp: str
    event: str
    details: dict[str, Any]

    @cached_property
    def category(self) -> str:
        if self.event.startswith("agent_"):
            return "agent"
        if self.event.startswith(DEVICE_EVENTS):
            return "device"
        if self.event.startswith(("operation_", "settings_sync", "control_")):
            return "operation"
        return "acquisition"

    @cached_property
    def apply_result(self) -> dict:
        result = self.details.get("result")
        if self.event == "operation_completed" and isinstance(result, dict) and "outcome" in result:
            return result
        return {}

    @cached_property
    def mcp_task(self) -> dict:
        task = self.details.get("task")
        return task if self.event == "agent_task_finished" and isinstance(task, dict) else {}

    @cached_property
    def problem(self) -> bool:
        text = self.event.lower()
        status = str(self.details.get("status", "")).lower()
        return (
            text
            in {
                "acquisition_interrupted",
                "acquisition_paused",
                "record_on_connect_failed",
                "recording_partial",
            }
            or "fail" in text
            or "error" in text
            or bool(self.details.get("error"))
            or str(self.apply_result.get("outcome", "")) in APPLY_PROBLEMS
            or bool(self.apply_result.get("error"))
            or status in {"failed", "error", "rejected", "interrupted", "partial", "paused"}
            or self.mcp_task.get("state") in {"failed", "partial", "interrupted"}
        )

    @cached_property
    def label(self) -> str:
        outcome = str(self.apply_result.get("outcome", ""))
        if outcome in APPLY_PROBLEMS:
            return "参数操作 · " + APPLY_PROBLEMS[outcome]
        if self.event in EVENT_LABELS:
            return EVENT_LABELS[self.event]
        if self.event.startswith("history_"):
            action = self.event.removeprefix("history_").removesuffix("_failed")
            return f"历史数据 · {action}" + (" 失败" if self.event.endswith("_failed") else "")
        return self.event

    @cached_property
    def device(self) -> str:
        if self.mcp_task.get("device_id"):
            return str(self.mcp_task["device_id"])
        for key in ("device_id", "device", "label", "slot", "source", "scan_id", "task_id"):
            value = self.details.get(key)
            if isinstance(value, str) and value:
                return value
        return "—"

    @cached_property
    def summary(self) -> str:
        if self.event == "pipeline_statistics":
            return f"性能统计 · {self.details.get('frame_count', len(self.details.get('frames') or ()))} 帧"
        if self.event == "acquisition_interrupted":
            recovery = self.details.get("recovery") or {}
            if isinstance(recovery, dict) and recovery.get("error"):
                return str(recovery["error"])
        if task := self.mcp_task:
            action, state = task.get("action", ""), task.get("state", "")
            fields = (
                ACTION_LABELS.get(action, action),
                STATE_LABELS.get(state, state),
                task.get("error"),
                task.get("id"),
            )
            return " · ".join(str(item) for item in fields if item)
        result = self.apply_result
        if result.get("error"):
            return " · ".join(str(item) for item in (result.get("operation"), result["error"]) if item)
        if self.details.get("error"):
            return str(self.details["error"])
        parts = []
        for key, value in self.details.items():
            if key in {"device_id", "device"}:
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            parts.append(f"{key}={text}")
        return "  ".join(parts)

    @cached_property
    def local_time(self) -> str:
        try:
            return datetime.fromisoformat(self.timestamp).astimezone().strftime("%H:%M:%S")
        except ValueError:
            return self.timestamp

    @cached_property
    def search_index(self):
        return f"{self.event} {self.label} {self.device} {self.summary}".lower()


def _end_before(stream, size, cutoff):
    """Seek to local midnight in an append-ordered UTC log without reading the whole day."""
    lo, hi = 0, size
    while hi - lo > 65536:
        mid = (lo + hi) // 2
        stream.seek(mid)
        if mid:
            stream.readline()
        if stream.tell() >= hi:
            if mid == lo:
                break
            hi = mid
            continue
        try:
            stamp = datetime.fromisoformat(json.loads(stream.readline())["timestamp"]).timestamp()
        except (KeyError, ValueError, TypeError, OverflowError):
            break
        if stamp < cutoff:
            lo = stream.tell()
        else:
            hi = mid
    stream.seek(lo)
    while stream.tell() < size:
        pos = stream.tell()
        raw = stream.readline()
        if not raw:
            return pos
        try:
            if datetime.fromisoformat(json.loads(raw)["timestamp"]).timestamp() >= cutoff:
                return pos
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return size


def read_log(path: Path, limit: int = MAX_ENTRIES, *, before=None) -> list[LogEntry]:
    """Newest first; malformed lines are skipped, never fatal."""
    entries = []
    try:
        if limit <= 0:
            return []
        with path.open("rb") as stream:
            end = stream.seek(0, 2)
            if before is not None:
                end = _end_before(stream, end, before)
            chunks = []
            breaks = 0
            while end and breaks <= limit:
                size = min(end, 65536)
                end -= size
                stream.seek(end)
                chunk = stream.read(size)
                chunks.append(chunk)
                breaks += chunk.count(b"\n")
            lines = b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    for line in lines:
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("event"), str):
            timestamp = str(raw.pop("timestamp", ""))
            event = raw.pop("event")
            entries.append(LogEntry(timestamp, event, raw))
    entries.reverse()
    return entries


def _local_day(path, stamp):
    try:
        moment = datetime.fromisoformat(stamp)
        if moment.astimezone(UTC).date().isoformat() == path.stem:
            return moment.astimezone().date().isoformat()
    except (ValueError, OSError, OverflowError):
        pass
    return path.stem


def _bounds(path):
    """Only inspect the first and last log records to map UTC files to local dates."""
    try:
        with path.open("rb") as stream:
            first = json.loads(stream.readline(65536)).get("timestamp", "")
        tail = read_log(path, 4)
        return {_local_day(path, first), _local_day(path, tail[0].timestamp if tail else "")}
    except (OSError, TypeError, ValueError, AttributeError):
        return {path.stem}


def local_entries(paths, day):
    entries: list[LogEntry] = []
    for path in paths:
        before = None
        try:
            large = path.stat().st_size > 262144
        except OSError:
            continue
        if large:
            try:
                midnight = datetime.fromisoformat(day) + timedelta(days=1)
                if midnight.astimezone(UTC).date().isoformat() == path.stem:
                    before = midnight.timestamp()
            except ValueError:
                pass
        for entry in read_log(path, MAX_ENTRIES - len(entries), before=before):
            if _local_day(path, entry.timestamp) == day:
                # Build the full text once off the GUI thread for large logs.
                _ = entry.search_index, entry.problem
                entries.append(entry)
    return entries


class LogModel(QAbstractTableModel):
    columns = ("时间", "类别", "事件", "设备 / 对象", "详情")

    def __init__(self, resolve=None, parent=None) -> None:
        super().__init__(parent)
        self.entries: list[LogEntry] = []
        self.resolve = resolve

    def set_entries(self, entries: list[LogEntry]) -> None:
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.columns[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        entry = self.entries[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.ForegroundRole:
            if entry.problem and column in (2, 4):
                return QColor(tk.ERR)
            if column in (0, 1, 3):
                return QColor(tk.TEXT_2)
            return None
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == 4:
                return plain_tooltip(json.dumps(entry.details, ensure_ascii=False, indent=2, default=str))
            if column == 0:
                return plain_tooltip(entry.timestamp)
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        device = entry.device
        if column == 3 and self.resolve is not None and device != "—":
            device = self.resolve(device) or device
        value = (
            entry.local_time,
            dict(CATEGORIES)["problem"] if entry.problem else dict(CATEGORIES)[entry.category],
            entry.label,
            device,
            entry.summary,
        )[column]
        return plain_tooltip(value) if role == Qt.ItemDataRole.ToolTipRole else value


class OperationLogPage(QWidget):
    def __init__(self, repository, parent=None, *, resolve_device=None) -> None:
        """``resolve_device`` maps a device id to a readable name (inventory model / display name)."""
        super().__init__(parent)
        self.setObjectName("operationLog")
        self.resolve_device = resolve_device
        self.folder = Path(repository.root) / "logs"
        self.entries: list[LogEntry] = []
        self.signature: tuple | None = None
        self.log_bounds: dict[Path, tuple[tuple[int, int], set[str]]] = {}
        self.paths: dict[str, list[Path]] = {}
        self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="log-reader")
        self.destroyed.connect(
            lambda *_args, reader=self.reader: reader.shutdown(wait=False, cancel_futures=True)
        )
        self.job: Future | None = None
        self.poller = QTimer(self)
        self.poller.setInterval(50)
        self.poller.timeout.connect(self.finish_read)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.timeout.connect(self.apply_filter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.day = WorkspaceComboBox()
        self.day.setAccessibleName("日志日期")
        self.day.setMinimumWidth(150)
        self.day.currentIndexChanged.connect(lambda _index: self.load(force=True))
        bar.addWidget(self.day)
        group_frame = QFrame()
        group_frame.setObjectName("logFilters")
        filters = QHBoxLayout(group_frame)
        filters.setContentsMargins(3, 3, 3, 3)
        filters.setSpacing(2)
        self.category = QButtonGroup(self)
        for index, (key, label) in enumerate(CATEGORIES):
            button = QPushButton(label)
            button.setObjectName("logFilter")
            button.setCheckable(True)
            button.setChecked(index == 0)
            button.setProperty("category", key)
            self.category.addButton(button, index)
            filters.addWidget(button)
        self.category.idClicked.connect(lambda _id: self.apply_filter())
        bar.addWidget(group_frame)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索事件、设备或详情")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(180)
        self.search.textChanged.connect(
            lambda _text: self.debounce.start(140) if len(self.entries) > 250 else self.apply_filter()
        )
        bar.addWidget(self.search, 1)
        refresh = QPushButton("刷新")
        refresh.setProperty("buttonSize", "compact")
        refresh.setIcon(icons.icon("scan", tk.TEXT_2))
        refresh.clicked.connect(lambda: self.load(force=True))
        bar.addWidget(refresh)
        folder = QPushButton("打开日志目录")
        folder.setProperty("buttonSize", "compact")
        folder.clicked.connect(self.open_folder)
        bar.addWidget(folder)
        layout.addLayout(bar)

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setObjectName("overviewNote")
        layout.addWidget(self.summary)
        self.model = LogModel(resolve_device, self)
        self.table = QTableView()
        self.table.setObjectName("operationLogTable")
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        header = self.table.horizontalHeader()
        for column, width in enumerate((86, 110, 190, 220)):
            self.table.setColumnWidth(column, width)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.empty = QLabel(self.table.viewport())
        self.empty.setObjectName("watchEmpty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.hide()

        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.load)
        self.refresh_days()

    def open_folder(self) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder))):
                self.summary.setText("无法打开日志目录")
        except OSError as exc:
            self.summary.setText(str(exc))

    def refresh_days(self) -> None:
        self.paths = {}
        for path in sorted(self.folder.glob("*.jsonl"), reverse=True):
            try:
                stat = path.stat()
            except OSError:
                continue
            key = stat.st_mtime_ns, stat.st_size
            if path not in self.log_bounds or self.log_bounds[path][0] != key:
                self.log_bounds[path] = (key, _bounds(path))
            for day in self.log_bounds[path][1]:
                self.paths.setdefault(day, []).append(path)
        days = sorted(self.paths, reverse=True)
        current = self.day.currentData()
        if [self.day.itemData(i) for i in range(self.day.count())] != days:
            self.day.blockSignals(True)
            self.day.clear()
            for day in days:
                self.day.addItem(
                    day + ("（今天）" if day == datetime.now().strftime("%Y-%m-%d") else ""), day
                )
            index = self.day.findData(current)
            self.day.setCurrentIndex(index if index >= 0 else 0)
            self.day.blockSignals(False)
        self.day.setEnabled(bool(days))

    def load(self, force: bool = False) -> None:
        self.refresh_days()
        day = self.day.currentData()
        paths = self.paths.get(day, [])
        signature = (day, tuple((path, self.log_bounds[path][0]) for path in paths))
        if not force and signature == self.signature:
            return
        if self.job:
            if not force and self.signature and day == self.signature[0]:
                return
            self.job.cancel()
            self.job = None
        self.signature = signature
        if sum(self.log_bounds[path][0][1] for path in paths) > 262144:
            self.job = self.reader.submit(local_entries, paths, day)
            self.summary.setText("正在读取日志…")
            self.poller.start()
        else:
            self.entries = local_entries(paths, day)
            self.apply_filter()

    def finish_read(self):
        if self.job is not None and not self.job.done():
            return
        self.poller.stop()
        if self.job is None:
            return
        job, self.job = self.job, None
        try:
            self.entries = job.result()
            self.apply_filter()
        except Exception as exc:
            self.summary.setText(f"读取日志失败 · {exc}")
            self.signature = None

    def apply_filter(self) -> None:
        button = self.category.checkedButton()
        category = button.property("category") if button else "all"
        needle = self.search.text().strip().lower()
        shown = [
            e
            for e in self.entries
            if (category == "all" or (e.problem if category == "problem" else e.category == category))
            and (not needle or needle in self.search_text(e))
        ]
        self.model.set_entries(shown)
        problems = sum(e.problem for e in self.entries)
        self.summary.setText(
            f"共 {len(self.entries)} 条"
            + (f" · 异常 {problems} 条" if problems else "")
            + (f" · 显示 {len(shown)} 条" if len(shown) != len(self.entries) else "")
            + f" · 来源 {self.folder}"
            + (f" · 仅显示最近 {MAX_ENTRIES} 条" if len(self.entries) >= MAX_ENTRIES else "")
        )
        self.empty.setText(
            "当天没有符合条件的记录"
            if self.entries
            else "还没有操作日志\n扫描、连接、换槽、采集和 MCP 操作会按日记录在这里"
        )
        self.empty.setGeometry(self.table.viewport().rect())
        self.empty.setVisible(not shown)

    def search_text(self, entry: LogEntry) -> str:
        if self.resolve_device is None or entry.device == "—":
            return entry.search_index
        name = ""
        if self.resolve_device is not None and entry.device != "—":
            name = self.resolve_device(entry.device) or ""
        return entry.search_index + " " + name.lower()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.empty.setGeometry(self.table.viewport().rect())

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.load(force=True)
        self.timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        super().hideEvent(event)
