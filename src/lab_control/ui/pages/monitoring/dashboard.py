from __future__ import annotations

import math
import time
from dataclasses import replace
from functools import partial
from typing import Any

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from lab_control.application.bulk_connection import device_label
from lab_control.application.catalog import instrument_category, mode_applicable, surface_applicable
from lab_control.application.config import config_from_record
from lab_control.application.controls import CATEGORY_LABELS, data_sources
from lab_control.domain.instruments import AcquisitionRequest, DeviceError
from lab_control.domain.readback import boolean_value
from lab_control.instruments.registry import DEVICE_DEFINITIONS
from lab_control.ui.controller import WorkspaceController
from lab_control.ui.pages.monitoring.channel_selection import (
    instrument_scan_channels,
    readable_power_channels,
    selected_input,
    single_input,
)
from lab_control.ui.pages.monitoring.dashboard_widgets import (
    CategoryGrid,
    DeviceCategoryGroup,
    RecordingDeviceCard,
    ResponsiveGrid,
)
from lab_control.ui.pages.monitoring.timing import monitoring_options, save_monitoring_interval

__all__ = [
    "CategoryGrid",
    "DeviceCategoryGroup",
    "MonitoringDashboard",
    "RecordingDeviceCard",
    "ResponsiveGrid",
    "scope_channels",
]


def scope_channels(controller, device_id: str, channels) -> tuple[int, ...]:
    """Use current confirmed OFF values; missing reads never imply a hardware write."""
    state = controller.states.get(device_id, {})
    frames = controller.runtime.sessions.readback_frames(device_id)
    result = []
    for ch in channels:
        frame = frames.get((ch, "channel_enabled"))
        if frame and (frame.session_id, frame.configuration_version) == (
            state.get("sessionId"),
            state.get("configurationVersion"),
        ):
            if boolean_value(frame.reading.value) is False:
                continue
        result.append(ch)
    return tuple(result)


class MonitoringDashboard(QWidget):
    open_card = Signal(object)

    def __init__(self, controller: WorkspaceController, parent=None) -> None:
        super().__init__(parent)
        self.controller, self.mode = controller, ""
        self.specs: list[dict[str, Any]] = []
        self.cards: dict[str, RecordingDeviceCard] = {}
        self.groups: dict[str, DeviceCategoryGroup] = {}
        self.preferences: dict[str, dict[str, Any]] = {}
        self.legacy_preferences: dict[str, dict[str, dict[str, Any]]] = {}
        self._timed_stop_timer = QTimer(self)
        self._timed_stop_timer.setSingleShot(True)
        self._timed_stop_timer.timeout.connect(self._stop_timed_sampling)
        self._timed_task_refs: dict[str, Any] = {}
        self._started_tasks: dict[str, Any] = {}
        self._hidden_state: tuple = ()
        self._timing_migrated: set[str] = set()
        self._slot_revision = -1
        self._slot_labels: dict[tuple[str, str], str] = {}
        self._checking_inputs = False
        self._preparation_generation = 0
        self._timed_duration = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)
        # Title and counts on the left, sampling controls on the right, like the instrument pages.
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        heading = QLabel("实时监测总览")
        heading.setObjectName("pageTitle")
        titles.addWidget(heading)
        self.hint = QLabel()
        self.hint.setObjectName("overviewNote")
        titles.addWidget(self.hint)
        toolbar.addLayout(titles)
        toolbar.addStretch()
        toolbar.addWidget(QLabel("定时停止"))
        self.duration_input = QLineEdit()
        self.duration_input.setObjectName("samplingDuration")
        self.duration_input.setPlaceholderText("留空不定时")
        self.duration_input.setFixedWidth(112)
        self.duration_input.setToolTip(
            "各设备从记录目录准备完成后分别计时。输入 1～2,147,483 秒，留空表示不定时。"
        )
        toolbar.addWidget(self.duration_input)
        toolbar.addWidget(QLabel("秒"))
        toolbar.addSpacing(8)
        self.sample_button = QPushButton("一键开始采样")
        self.sample_button.setObjectName("primaryButton")
        self.sample_button.clicked.connect(self.toggle_sampling)
        toolbar.addWidget(self.sample_button)
        layout.addLayout(toolbar)
        self.grid = ResponsiveGrid()
        layout.addWidget(self.grid, 1)
        controller.refreshed.connect(self._refresh_visible)
        controller.monitoring_interval_changed.connect(self._sync_interval_from_timing)
        self.refresh()

    def _slot_key(self, record: dict[str, Any]) -> str:
        mode = self._recording_mode(record)
        slot = record.get("slots", {}).get(mode, "")
        return f"slot:{mode}:{slot}" if slot else f"device:{record['id']}"

    def _recording_mode(self, record: dict[str, Any]) -> str:
        return "general"

    def _load_preferences(self) -> None:
        raw = self.controller.runtime.repository.load_workspace("monitor_overview/all", {})
        self.preferences = dict(raw) if isinstance(raw, dict) else {}
        self.legacy_preferences = {}
        for mode in ("general",):
            legacy = self.controller.runtime.repository.load_workspace(f"monitor_overview/{mode}", {})
            self.legacy_preferences[mode] = dict(legacy) if isinstance(legacy, dict) else {}

    def _persist(self) -> None:
        self.controller.runtime.repository.save_workspace("monitor_overview/all", self.preferences)

    def _channels(self, device_id: str, record: dict[str, Any]) -> tuple[int, ...]:
        scan = instrument_scan_channels(self.controller, device_id)
        if scan is not None:
            return scan
        category = instrument_category(record)
        if category == "electronic_load":
            return readable_power_channels(self.controller, device_id)
        if category not in {
            "oscilloscope",
            "power_supply",
            "optical_power_meter",
            "frequency_counter",
            "accelerometer",
        }:
            return (1,)
        try:
            channels = tuple(self.controller.capabilities(device_id).channels)
        except Exception:
            channels = (1,)
        if single_input(self.controller, device_id):
            return selected_input(self.controller, device_id, channels)
        return (
            scope_channels(self.controller, device_id, channels) if category == "oscilloscope" else channels
        )

    def _recording_sources(self, record: dict[str, Any]):
        sources = data_sources(config_from_record(record))
        category = instrument_category(record)
        return (
            sources
            if category
            in {
                "power_supply",
                "electronic_load",
                "network_analyzer",
                "phase_noise_analyzer",
                "frequency_counter",
            }
            else sources[:1]
        )

    def _saved_preference(self, record: dict[str, Any]) -> dict[str, Any]:
        key = self._slot_key(record)
        saved = self.preferences.get(key)
        if isinstance(saved, dict):
            return saved
        mode = self._recording_mode(record)
        legacy = self.legacy_preferences.get(mode, {})
        slot = record.get("slots", {}).get(mode, "")
        legacy_keys = (
            f"slot:{mode}:{slot}" if slot else "",
            f"slot:{slot}" if slot else "",
            slot,
            f"device:{record['id']}",
            record["id"],
        )
        for legacy_key in legacy_keys:
            if legacy_key and isinstance(legacy.get(legacy_key), dict):
                migrated = dict(legacy[legacy_key])
                self.preferences[key] = migrated
                return migrated
        saved = {}
        self.preferences[key] = saved
        return saved

    def _spec_for(self, record: dict[str, Any], task: dict | None = None) -> dict[str, Any] | None:
        if instrument_category(record) == "signal_generator" or not surface_applicable(record, "monitoring"):
            return None
        device_id = record["id"]
        try:
            sources = self._recording_sources(record)
        except Exception:
            return None
        if not sources:
            return None
        source = sources[0]
        saved = self._saved_preference(record)
        recording_mode = self._recording_mode(record)
        # Older versions stored the overview interval independently.  Use it
        # once when no device timing exists, then make the device timing key
        # canonical so both pages keep reading the same value afterwards.
        timing_key = f"monitor-timing/{recording_mode}/{device_id}"
        preferences = self.controller.runtime.monitoring_preferences
        if timing_key not in preferences:
            preferences[timing_key] = self.controller.runtime.repository.load_workspace(timing_key, {})
        stored = preferences[timing_key]
        has_timing = isinstance(stored, dict) and ("interval" in stored or stored.get("cadence") == "fastest")
        if (
            timing_key not in self._timing_migrated
            and not has_timing
            and ("interval" in saved or saved.get("cadence") == "fastest")
        ):
            try:
                save_monitoring_interval(
                    self.controller,
                    device_id,
                    recording_mode,
                    0.0 if saved.get("cadence") == "fastest" else float(saved["interval"]),
                    cadence="interval",
                    notify=False,
                )
            except (TypeError, ValueError, DeviceError):
                pass
        self._timing_migrated.add(timing_key)
        try:
            interval = float(
                monitoring_options(self.controller, device_id, recording_mode, task=task)["interval"]
            )
        except Exception:
            interval = 1.0
        # Once migrated, device timing is authoritative even when a slot's
        # old overview preference still contains a different interval.
        saved["interval"] = interval
        saved.setdefault("enabled", True)
        identity = record.get("identity") or {}
        maker = identity.get("manufacturer", "")
        model = identity.get("model", "")
        serial = identity.get("serial", "")
        details = " · ".join(value for value in (maker, model, serial) if value) or device_label(record)
        slot = record.get("slots", {}).get(recording_mode, "")
        slots = self.controller.runtime.repository.function_slots
        if slots.names_revision != self._slot_revision:
            self._slot_labels.clear()
            self._slot_revision = slots.names_revision
        slot_key = (recording_mode, slot)
        if slot_key not in self._slot_labels:
            self._slot_labels[slot_key] = slots.label(slot, recording_mode)
        category = instrument_category(record)
        category_label = CATEGORY_LABELS.get(category, category)
        clean_title = (
            category_label
            if model and "_" in model and model.islower()
            else model
            or (record.get("displayName") if "://" not in (record.get("displayName") or "") else "")
            or device_label(record)
        )
        return {
            "id": f"device:{device_id}",
            "device_id": device_id,
            "source": source.key,
            "sources": [item.key for item in sources],
            "channels": list(self._channels(device_id, record)),
            "title": clean_title,
            "category": category,
            "category_label": category_label,
            "identity": details,
            "slot": slot,
            "slot_label": self._slot_labels[slot_key],
            "enabled": bool(saved.get("enabled", True)),
            "interval": interval,
            "recording_mode": recording_mode,
        }

    def _sync_interval_from_timing(self, device_id: str, interval: float) -> None:
        """Reflect a device-page edit in the matching overview card."""
        card = self.cards.get(device_id)
        record = self.controller.records.get(device_id)
        if card is None or record is None:
            return
        interval = float(interval)
        if not card.interval.hasFocus():
            card.interval.blockSignals(True)
            card.interval.setValue(interval)
            card.interval.blockSignals(False)
        key = self._slot_key(record)
        preference = self.preferences.setdefault(key, {})
        preference["interval"] = interval
        for spec in self.specs:
            if spec.get("device_id") == device_id:
                spec["interval"] = interval
        self._persist()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _refresh_visible(self) -> None:
        tasks = self.controller.acquisition_tasks()
        if not self.isVisible():
            # Keep lifecycle changes current even when the overview is in a hidden stack.
            state = tuple(
                (
                    key,
                    value.get("connectionState"),
                    value.get("activeTask"),
                    tasks.get(key, {}).get("stopping"),
                )
                for key, value in self.controller.states.items()
            )
            if state == self._hidden_state:
                return
            self._hidden_state = state
        self.refresh(tasks)

    def refresh(self, tasks: dict | None = None) -> None:
        if tasks is None:
            tasks = self.controller.acquisition_tasks(fresh=True)
        if self.mode != self.controller.mode:
            self.mode = self.controller.mode
            self._load_preferences()
        specs = []
        connected = self.controller.connected_records()
        for record in connected:
            spec = self._spec_for(record, tasks.get(record["id"], {}))
            if spec is not None:
                specs.append(spec)
        active_ids = {spec["device_id"] for spec in specs}
        for device_id in set(self.cards) - active_ids:
            card = self.cards.pop(device_id)
            card.hide()
            card.deleteLater()
        self.specs = specs
        grouped: dict[str, list[RecordingDeviceCard]] = {}
        for spec in specs:
            existing_card = self.cards.get(spec["device_id"])
            if existing_card is None:
                card = RecordingDeviceCard(self.controller, spec, self.grid.body)
                card.changed.connect(self._persist_card)
                card.open_requested.connect(self._open_device)
                self.cards[spec["device_id"]] = card
            else:
                card = existing_card
                card.set_spec(spec)
            grouped.setdefault(spec["category"], []).append(card)
            card.refresh(tasks.get(spec["device_id"], {}))
        for category, group in list(self.groups.items()):
            if category not in grouped:
                group.hide()
                group.deleteLater()
                del self.groups[category]
        ordered_groups = []
        for category in CATEGORY_LABELS:
            if category not in grouped:
                continue
            existing_group = self.groups.get(category)
            if existing_group is None:
                group = DeviceCategoryGroup(CATEGORY_LABELS[category], self.grid.body)
                self.groups[category] = group
            else:
                group = existing_group
            group.set_cards(grouped[category])
            if group.isHidden():
                group.show()
            ordered_groups.append(group)
        for category, cards in grouped.items():
            if category in self.groups and self.groups[category] in ordered_groups:
                continue
            existing_group = self.groups.get(category)
            if existing_group is None:
                group = DeviceCategoryGroup(CATEGORY_LABELS.get(category, category), self.grid.body)
                self.groups[category] = group
            else:
                group = existing_group
            group.set_cards(cards)
            if group.isHidden():
                group.show()
            ordered_groups.append(group)
        self.grid.set_items(ordered_groups)
        self._update_button(tasks)
        self._update_counts()

    def _update_counts(self):
        connected = sum(
            s.get("connectionState") in {"connected", "busy"} for s in self.controller.states.values()
        )
        checked = sum(card.enabled.isChecked() for card in self.cards.values())
        self.hint.setText(f"已连接 {connected} 台 · 可参与采样 {len(self.cards)} 台 · 已勾选 {checked} 台")

    def _persist_card(self, changed_device: str = "", interval_edited: bool = False) -> None:
        for spec in self.specs:
            if changed_device and spec["device_id"] != changed_device:
                continue
            card = self.cards.get(spec["device_id"])
            if card is None:
                continue
            key = self._slot_key(self.controller.records[spec["device_id"]])
            interval = card.interval.value()
            if interval_edited:
                try:
                    save_monitoring_interval(
                        self.controller, spec["device_id"], spec["recording_mode"], interval
                    )
                except Exception as exc:
                    self.controller.message.emit(str(exc))
                    card.set_spec(spec)
                    return
            self.preferences[key] = {
                "enabled": card.enabled.isChecked(),
                "interval": interval,
            }
            spec["enabled"] = card.enabled.isChecked()
            spec["interval"] = interval
            # Editing timing or persisting the overview never revokes a device-page run.
            if changed_device and not interval_edited and not card.enabled.isChecked():
                monitoring = self.controller.runtime.monitoring
                if monitoring.snapshots().get(changed_device, {}).get("running"):
                    self.controller.watch(monitoring.stop(changed_device))
        self._persist()
        self._update_button()
        self._update_counts()

    def _open_device(self, device_id: str) -> None:
        record = self.controller.records.get(device_id)
        if not record:
            return
        spec = next((item for item in self.specs if item["device_id"] == device_id), None)
        target = dict(spec or {"device_id": device_id, "source": "", "channels": [1]})
        pinned = self.controller.runtime.repository.load_workspace(f"monitor_overview/view/{device_id}", {})
        if isinstance(pinned, dict) and self.controller.has_connected_session(device_id):
            available = self.controller.capabilities(device_id).channels
            channels = pinned.get("channels", ())
            if isinstance(channels, list) and (valid := [ch for ch in channels if ch in available]):
                target["channels"] = valid
            if pinned.get("source") in target.get("sources", ()):
                target["source"] = pinned["source"]
        self.controller.navigate.emit("仪器测控", instrument_category(record), device_id)
        self.open_card.emit(target)

    def add(
        self, device_id: str, source: str, channels: tuple[int, ...], title: str = "", view: str = ""
    ) -> None:
        """Compatibility entry for type pages; overview cards are automatic now."""
        self.refresh()
        card = self.cards.get(device_id)
        if card is None:
            return
        target = next((spec for spec in self.specs if spec["device_id"] == device_id), None)
        if target is not None:
            self.controller.runtime.repository.save_workspace(
                f"monitor_overview/view/{device_id}", {"source": source, "channels": list(channels)}
            )
            task = self.controller.runtime.monitoring.snapshots().get(device_id, {})
            if task.get("running") and task.get("interval") is not None:
                # Pinning from a live page must carry its current scheduler
                # setting into the overview preference before the card is
                # persisted.  This avoids reviving an older overview value on
                # the next stop/start cycle.
                target["interval"] = 0.0 if task.get("cadence") == "fastest" else float(task["interval"])
            target.update(
                source=source,
                channels=list(channels),
                title=title or target["title"],
                view=view,
            )
            card.set_spec(target)
            # A few integrations still inspect the legacy per-source view of
            # ``specs`` after pinning a page.  Keep source aliases transiently;
            # the next connected-device refresh rebuilds the canonical one-card
            # list, and requests are deduplicated below.
            if len(target.get("sources", ())) > 1:
                aliases = []
                for source_key in target["sources"]:
                    if source_key == target["source"]:
                        continue
                    alias = dict(target)
                    alias["id"] = f"{target['id']}:{source_key}"
                    alias["source"] = source_key
                    aliases.append(alias)
                self.specs.extend(aliases)
        self._persist_card()

    def card_action(self, action: str, card_id: str) -> None:
        device_id = card_id.removeprefix("device:")
        if action == "open" and device_id in self.controller.records:
            self._open_device(device_id)

    def _requests(self) -> list[tuple[str, tuple[AcquisitionRequest, ...], float, str]]:
        grouped = []
        seen_devices: set[str] = set()
        for spec in self.specs:
            card = self.cards.get(spec["device_id"])
            record = self.controller.records.get(spec["device_id"])
            if (
                not card
                or not record
                or instrument_category(record) == "signal_generator"
                or not card.enabled.isChecked()
                or not self.controller.has_connected_session(spec["device_id"])
            ):
                continue
            if spec["device_id"] in seen_devices:
                continue
            seen_devices.add(spec["device_id"])
            channels = tuple(spec["channels"])
            if instrument_category(record) == "oscilloscope":
                channels = tuple(self.controller.capabilities(spec["device_id"]).channels)
            elif (
                single_input(self.controller, spec["device_id"])
                or instrument_scan_channels(self.controller, spec["device_id"]) is not None
            ):
                channels = self._channels(spec["device_id"], record)
            if not channels:
                continue
            available_sources = self._recording_sources(record)
            wanted = set(spec.get("sources", (spec["source"],)))
            sources = [item for item in available_sources if item.key in wanted]
            if not sources:
                self.controller.message.emit(f"{spec['title']} 暂无可用数据源")
                continue
            definition = DEVICE_DEFINITIONS.get(record.get("adapterId", ""))
            initiate = bool(definition and definition.acquisition_initiate_default)
            # Clicking start authorizes sampling for the selected devices.
            confirmed = initiate or bool(definition and definition.acquisition_requires_confirmation)
            requests = tuple(
                source.request(channels, initiate=initiate, confirmed=confirmed) for source in sources
            )
            grouped.append((record["id"], requests, card.interval.value(), self._recording_mode(record)))
        return grouped

    def toggle_sampling(self) -> None:
        if self._checking_inputs:
            self.stop()
            return
        active, stopping = self._sampling_state()
        if active:
            self._cancel_timed_stop()
            self.stop()
            return
        if stopping:
            # Also guard queued clicks: never start just the faster-draining peers.
            self._update_button()
            self.controller.message.emit("上一批采集正在收尾，请等待勾选设备停止后再开始。")
            return
        try:
            duration = self._parse_duration()
        except ValueError:
            self.controller.message.emit("定时秒数请输入 1～2,147,483 的正整数，留空表示不定时。")
            return
        grouped = self._requests()
        if not grouped:
            self.controller.message.emit("请至少勾选一台已连接设备")
            return
        try:
            # Freeze one root, timestamp and batch ID for this start action.
            # Directory creation remains in each recorder's background worker.
            batch = self.controller.runtime.repository.new_batch_context() if len(grouped) > 1 else None
        except Exception as exc:
            self.controller.message.emit(f"创建采集批次失败：{exc}")
            return
        self._preparation_generation += 1
        generation = self._preparation_generation
        scopes = {
            key: self.controller.records[key]
            for key, *_ in grouped
            if instrument_category(self.controller.records[key]) == "oscilloscope"
        }
        if not scopes:
            self._begin_recordings(grouped, batch, duration)
            return
        self._checking_inputs = True
        self._update_button()
        ready_channels = {}
        pending = set(scopes)

        def session_version(key):
            state = self.controller.states.get(key, {})
            return (state.get("sessionId"), state.get("configurationVersion"))

        sessions = {key: session_version(key) for key in scopes}

        def finish(key, channels=(), error=""):
            if generation != self._preparation_generation:
                return
            ready_channels[key] = channels
            pending.remove(key)
            card = self.cards.get(key)
            if card:
                card.start_error = error
                card.refresh()
            if error:
                self.controller.message.emit(error)
            if pending:
                return
            self._checking_inputs = False
            ready = []
            for device_id, requests, interval, mode in grouped:
                if device_id in ready_channels:
                    if not ready_channels[device_id]:
                        continue
                    if session_version(device_id) != sessions[device_id]:
                        card = self.cards.get(device_id)
                        if card:
                            card.start_error = "读取通道期间会话或配置已变更，请重新开始采样。"
                            card.refresh()
                        continue
                    requests = tuple(
                        replace(request, channels=ready_channels[device_id], allow_setup=False)
                        for request in requests
                    )
                ready.append((device_id, requests, interval, mode))
            self._begin_recordings(ready, batch, duration)

        def checked(key, channels):
            label = self.cards[key].spec["title"] if key in self.cards else ""
            detail = "" if channels else f"{label} 当前会话没有已配置并启用的通道，请在设备页配置后重试。"
            finish(key, channels, detail)

        def read_status(key, selector, status):
            checked(key, selector(status.values))

        def read_failed(key, exc):
            finish(key, error=f"采集通道检查失败：{exc}")

        for key, record in scopes.items():
            definition = DEVICE_DEFINITIONS.get(record["adapterId"])
            selector = definition.recording_channels_from_status if definition else None
            if selector:
                try:
                    future = self.controller.runtime.sessions.submit(key, "status")
                    self.controller.watch(
                        future,
                        partial(read_status, key, selector),
                        partial(read_failed, key),
                    )
                except Exception as exc:
                    finish(key, error=f"采集通道检查失败：{exc}")
            else:
                self._read_enabled_inputs(
                    key,
                    partial(checked, key),
                    partial(read_failed, key),
                )

    def _read_enabled_inputs(self, key, ready, failed):
        """Read physical enable states on the existing per-device worker, without applying settings."""
        channels = iter(self.controller.capabilities(key).channels)
        enabled: list[int] = []
        generation = self._preparation_generation

        def read_next():
            if generation != self._preparation_generation:
                return
            channel = next(channels, None)
            if channel is None:
                ready(tuple(enabled))
                return

            def received(readings):
                reading = readings[0] if readings else None
                value = (
                    boolean_value(reading.value)
                    if reading and reading.quality in {"good", "simulated"}
                    else None
                )
                if value is None:
                    failed(DeviceError(f"无法确认 CH{channel} 是否启用"))
                    return
                if value:
                    enabled.append(channel)
                read_next()

            try:
                future = self.controller.runtime.sessions.submit(
                    key, "read_settings", (("channel_enabled",), channel)
                )
                self.controller.watch(future, received, failed)
            except Exception as exc:
                failed(exc)

        read_next()

    def _begin_recordings(self, grouped, batch, duration):
        started_tasks: dict[str, Any] = {}
        service = self.controller.runtime.monitoring
        tasks = service.snapshots()
        for device_id, requests, interval, recording_mode in grouped:
            try:
                record = self.controller.records[device_id]
                if not mode_applicable(record, recording_mode):
                    raise DeviceError("此设备没有可用的监测模式", "unsupported")
                options = monitoring_options(
                    self.controller, device_id, recording_mode, task=tasks.get(device_id, {})
                )
                options["interval"] = interval
                options["record_interval"] = None
                with service.lock:
                    existing = service.tasks.get(device_id)
                    if existing and existing.running and not existing.watch_owned:
                        raise DeviceError("已有独立监测任务，本次跳过", "task_busy")
                    self.controller.start_monitoring(
                        device_id,
                        requests,
                        **options,
                        mode=recording_mode,
                        recording=True,
                        batch=batch,
                    )
                    task = service.tasks.get(device_id)
                    if task is not None and task.running:
                        started_tasks[device_id] = task
            except Exception as exc:
                self.controller.message.emit(f"{self.controller.records[device_id]['adapterId']}：{exc}")
        self._started_tasks = started_tasks
        if duration is None:
            self._cancel_timed_stop()
        elif started_tasks:
            self._schedule_timed_stop(started_tasks, duration)
        else:
            self._cancel_timed_stop()
        self._update_button()

    def start(self) -> None:
        self.toggle_sampling()

    def stop(self) -> None:
        self._preparation_generation += 1
        self._checking_inputs = False
        self._cancel_timed_stop()
        service = self.controller.runtime.monitoring
        with service.lock:
            for device_id, expected in self._started_tasks.items():
                current = service.tasks.get(device_id)
                if current is not None and current is expected and current.running:
                    self.controller.watch(service.stop(device_id))
        self._started_tasks.clear()
        self._update_button()

    def _parse_duration(self) -> int | None:
        value = self.duration_input.text().strip()
        if not value:
            return None
        if not value.isascii() or not value.isdigit():
            raise ValueError
        duration = int(value)
        if not 1 <= duration <= 2_147_483:
            raise ValueError
        return duration

    def _schedule_timed_stop(self, tasks: dict[str, Any], duration: int) -> None:
        self._timed_task_refs = dict(tasks)
        self._timed_duration = duration
        self._timed_stop_timer.start(50)

    def _cancel_timed_stop(self) -> None:
        if self._timed_stop_timer.isActive():
            self._timed_stop_timer.stop()
        self._timed_task_refs.clear()
        self._timed_duration = 0

    def _stop_timed_sampling(self) -> None:
        tasks = self._timed_task_refs
        duration = self._timed_duration
        stopped = 0
        waiting = {}
        delay = float(duration)
        monitoring = self.controller.runtime.monitoring
        with monitoring.lock:
            for device_id, expected in tasks.items():
                current = monitoring.tasks.get(device_id)
                if current is None or current is not expected or not current.running:
                    continue
                if current.recording_preparation is not None:
                    remaining = 0.05
                elif current.recording and current.recording_started_at:
                    remaining = current.recording_started_at + duration - time.monotonic()
                else:
                    continue
                if remaining > 0:
                    waiting[device_id] = expected
                    delay = min(delay, remaining)
                else:
                    self.controller.watch(monitoring.stop(device_id))
                    stopped += 1
        self._timed_task_refs = waiting
        if waiting:
            self._timed_stop_timer.start(max(1, math.ceil(delay * 1000)))
        else:
            self._timed_duration = 0
        if stopped:
            self.controller.message.emit(f"已达到定时 {duration} 秒，已停止 {stopped} 台设备采样。")
        self._update_button()

    def _update_button(self, tasks: dict | None = None) -> None:
        if self._checking_inputs:
            self.sample_button.setText("取消通道检查")
            self.sample_button.setEnabled(True)
            self.sample_button.setToolTip("正在读取示波器当前会话的已配置通道")
            return
        active, stopping = self._sampling_state(tasks)
        self.sample_button.setText(
            "停止采样" if active else f"正在停止（{len(stopping)} 台）…" if stopping else "一键开始采样"
        )
        self.sample_button.setEnabled(active or not stopping)
        self.sample_button.setToolTip(
            "等待以下勾选设备完成在途读取和原始数据收尾：\n"
            + "\n".join(self.cards[device_id].spec["title"] for device_id in stopping)
            if stopping and not active
            else ""
        )

    def _sampling_state(self, tasks: dict | None = None) -> tuple[bool, list[str]]:
        if tasks is None:
            tasks = self.controller.acquisition_tasks(fresh=True)
        active = any(
            tasks.get(key, {}).get("running")
            and tasks[key].get("monitoring_context_id") == task.monitoring_context_id
            for key, task in self._started_tasks.items()
        )
        stopping = [
            device_id
            for device_id, card in self.cards.items()
            if card.enabled.isChecked() and tasks.get(device_id, {}).get("stopping")
        ]
        return active, stopping
