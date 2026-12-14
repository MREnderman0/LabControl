"""Shared experiment facade. All physical I/O stays in the existing session workers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from typing import Any
from uuid import uuid4

from lab_control.application.agents import artifacts, frame_image, single_frame, task_tracking
from lab_control.application.agents.policy import AgentPolicy, fail
from lab_control.application.record_on_connect import automatic_task_id
from lab_control.domain.instruments import (
    AcquisitionRequest,
    DeviceCommand,
    DeviceError,
    MeasurementBatch,
    ValidationError,
    jsonable,
    readable_serial,
    utc_now,
)
from lab_control.domain.workspace import CATEGORY_LABELS, GENERAL, WORKSPACE_MODES
from lab_control.storage.agent_ledger import ACTIVE, AgentLedger


class AgentService:
    def __init__(self, runtime) -> None:
        self.runtime, self.repository = runtime, runtime.repository
        self.lock = threading.RLock()
        self.frame_archive_lock = threading.Lock()
        self.policy = AgentPolicy(self.repository, self.identity)
        self.desktop_grant_enabled = False
        self.ledger = AgentLedger(self.repository)
        self.previews: dict[str, dict] = {}
        self.active: dict[str, dict] = {}
        self.unjournaled: dict[str, dict] = {}
        self.recent_stops: dict[tuple[str, str], dict] = {}
        self.cancelled_starts: dict[str, dict] = {}
        self.local_recordings: SimpleQueue = SimpleQueue()
        self.worker = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agent-task")
        from lab_control.application.agents.metrics import MetricTasks

        self.metrics = MetricTasks(self)
        self.closing = False
        self.server: Any = None
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._watch, name="agent-tracking", daemon=True)
        self.thread.start()

    def identity(self, device_id: str) -> dict:
        with self.runtime.sessions.lock:
            record = self.runtime.inventory.by_id(device_id)
            session = self.runtime.sessions.sessions.get(device_id)
            state = (
                {"identity": jsonable(session.identity), "resource": session.config.resource}
                if session
                else {}
            )
        return self._record_identity(record, state)

    @staticmethod
    def _record_identity(record, state) -> dict:
        if record is None or record.get("identityConflict") or record.get("discoveryState") == "conflict":
            fail("设备不存在或身份存在冲突", "identity_conflict")
        value = state.get("identity") or record.get("identity") or {}
        serial = readable_serial(value.get("serial", ""))
        resource = record["config"]["resource"]
        if not serial and state.get("resource", resource) != resource:
            fail("设备会话与库存连接地址不符", "identity_conflict")
        return {
            "manufacturer": value.get("manufacturer", ""),
            "model": value.get("model", ""),
            "serial": value["serial"] if serial else "",
            "adapter": record.get("adapterId", ""),
            # A serial-less instrument cannot be silently followed to a new endpoint.
            "resource": "" if serial else resource,
        }

    def _check(self, client: str, grant: str, device: str, action: str, **kwargs) -> dict:
        if self.closing or self.runtime.closed:
            fail("软件正在退出", "runtime_closing")
        return self.policy.check(client, grant, device, action, **kwargs)

    def _state(self, device: str) -> dict:
        return next(iter(self.runtime.sessions.snapshots(device)), {})

    def _connected_session(self, device, expected=None):
        """Use one session for request validation, save metadata and actual I/O."""
        sessions = self.runtime.sessions
        with sessions.lock:
            session = sessions.sessions.get(device)
            if session is None or session.closing or session.state not in {"connected", "busy"}:
                fail("设备会话已断开或不可用，请通过 connect_device 重新连接后再采集", "disconnected")
            if expected is not None and session is not expected:
                fail("设备会话已切换，请重新核对状态后再采集", "configuration_conflict")
            return session

    def _public_state(self, device: str, grant=None) -> dict:
        state = self._state(device)
        # Legacy status dictionaries may mix values from several channels.
        # Readbacks/measurements use their explicit, authorized channel APIs.
        state.pop("lastStatus", None)
        if grant and not grant.get("full_device_access"):
            # These aggregates can include channels outside a restricted grant.
            for field in ("capabilityDetails", "recordingState", "acquisitionPreparation"):
                state.pop(field, None)
        return state

    def get_server_info(self, client: str) -> dict:
        self.policy.require_client(client)
        self.refresh_desktop_grant()
        grants = [g for g in self.policy.snapshot()["grants"] if g["client_id"] == client and g["enabled"]]
        return {
            "name": "LabControl",
            "api_version": 1,
            "simulation": not self.runtime.hardware,
            "grants": grants,
            "output_on_stop": "unchanged_or_unknown",
        }

    def _grant_identities(self, template=None):
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        if self.closing or self.runtime.closed:
            fail("软件正在退出", "runtime_closing")
        expected = template["devices"] if template is not None else None
        with self.runtime.sessions.lock, self.runtime.inventory.lock:
            records = self.runtime.inventory.all()
            states = {s["stableDeviceId"]: s for s in self.runtime.sessions.snapshots()}
            identities = {}
            for record in records:
                device = record["id"]
                if record.get("adapterId") not in DEVICE_DEFINITIONS or (
                    expected is not None and device not in expected
                ):
                    continue
                try:
                    identity = self._record_identity(record, states.get(device, {}))
                except DeviceError as exc:
                    if exc.code != "identity_conflict":
                        raise
                    continue
                if (
                    not identity["manufacturer"].strip()
                    or not identity["model"].strip()
                    or not (identity["serial"] or identity["resource"].strip())
                    or (expected is not None and identity != expected[device])
                ):
                    continue
                identities[device] = identity
        total = len(records) if expected is None else len(expected)
        return identities, total

    def grant_all_devices(self, template: dict | None = None) -> tuple[str, int, int]:
        identities, total = self._grant_identities(template)
        grant_id = self.policy.create_full_grant(identities)
        return grant_id, len(identities), total - len(identities)

    def refresh_desktop_grant(self):
        if self.desktop_grant_enabled:
            with self.runtime.sessions.lock, self.runtime.inventory.lock:
                identities, _ = self._grant_identities()
                self.policy.sync_desktop_grant(identities)

    def get_processing_capabilities(self, client, grant_id, device_id):
        return self.metrics.capabilities(client, grant_id, device_id)

    def list_recordings(self, client, grant_id, device_id="", recording_id="", limit=50, offset=0):
        return self.metrics.list_recordings(client, grant_id, device_id, recording_id, limit, offset)

    def start_processing(
        self,
        client,
        grant_id,
        device_id,
        request_id,
        recording_id,
        profile_id,
        parameters=None,
        allow_partial=False,
        force=False,
    ):
        return self.metrics.start(
            client,
            grant_id,
            device_id,
            request_id,
            profile_id,
            parameters or {},
            recording_id=recording_id,
            allow_partial=allow_partial,
            force=force,
        )

    def start_experiment(
        self,
        client,
        grant_id,
        device_id,
        request_id,
        profile_id,
        capture_parameters=None,
        parameters=None,
        recording_ids=None,
    ):
        if recording_ids is not None and capture_parameters is not None:
            raise ValidationError("recording_ids 与 capture_parameters 只能选一种")
        return self.metrics.start(
            client,
            grant_id,
            device_id,
            request_id,
            profile_id,
            parameters or {},
            capture_parameters=(capture_parameters or {}) if recording_ids is None else None,
            recording_ids=recording_ids,
        )

    def list_processing_results(self, client, grant_id, device_id="", recording_id="", profile_id=""):
        return self.metrics.list_results(client, grant_id, device_id, recording_id, profile_id)

    def get_processing_result(self, client, grant_id, result_id):
        return self.metrics.get_result(client, grant_id, result_id)

    def _view_scope(self, client, grant_id):
        if self.closing or self.runtime.closed:
            fail("软件正在退出", "runtime_closing")
        scope = self.policy.require_grant(client, grant_id)
        for device, expected in scope["devices"].items():
            if self.identity(device) != expected:
                fail("设备身份或资产映射已变化，请重新核对授权", "identity_conflict")
        return scope

    def list_devices(self, client: str, grant_id: str) -> list[dict]:
        scope = self._view_scope(client, grant_id)
        return [
            {"device_id": device, "identity": identity, "state": self._public_state(device, scope)}
            for device, identity in scope["devices"].items()
        ]

    def list_slots(
        self, client: str, grant_id: str, category: str | None = None, workspace: str = GENERAL
    ) -> list[dict]:
        """Read logical bindings without discovering, connecting or querying hardware."""
        if workspace not in WORKSPACE_MODES or (category is not None and category not in CATEGORY_LABELS):
            raise ValidationError("未知设备类别或工作区")
        if self.closing or self.runtime.closed:
            fail("软件正在退出", "runtime_closing")
        # Match bind_slot's lock order. Definitions, identity and binding must
        # describe one snapshot; keep revocation serialized until it is built.
        with self.runtime.sessions.lock, self.runtime.inventory.lock, self.policy.lock:
            grant = self.policy.require_grant(client, grant_id)
            result = []
            for record in self.runtime.inventory.all():
                device = record["id"]
                slot = record.get("slots", {}).get(workspace, "")
                slot_category = slot.partition(":")[0]
                if device not in grant["devices"] or not slot or (category and slot_category != category):
                    continue
                if slot_category not in CATEGORY_LABELS:
                    continue
                definitions = self.repository.function_slots.definitions(slot_category, workspace)
                if slot not in definitions:
                    continue
                self._check(client, grant_id, device, "view")
                identity = self.identity(device)
                binding = {
                    "workspace": workspace,
                    "slot_id": slot,
                    "device_id": device,
                    "identity": identity,
                }
                fingerprint = hashlib.sha256(
                    json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                        "utf-8"
                    )
                ).hexdigest()
                result.append(
                    {
                        **binding,
                        "category": slot_category,
                        "label": definitions[slot],
                        "state": self._public_state(device, grant),
                        "cached": True,
                        "binding_fingerprint": fingerprint,
                    }
                )
            return sorted(result, key=lambda item: (item["category"], item["slot_id"]))

    def resolve_slot(self, client: str, grant_id: str, slot_id: str, workspace: str = GENERAL) -> dict:
        # An absent, unbound or unauthorized slot has the same public result.
        for slot in self.list_slots(client, grant_id, workspace=workspace):
            if slot["slot_id"] == slot_id:
                return slot
        fail("槽位不可用，请刷新并核对设备绑定与授权", "slot_unavailable")

    def get_device_state(self, client: str, grant_id: str, device_id: str) -> dict:
        scope = self._check(client, grant_id, device_id, "view")
        return self._device_state(scope, device_id)

    def _device_state(self, scope, device_id):
        monitor = self.runtime.monitoring.snapshots(only_device=device_id).get(device_id, {})
        if not self.policy.channels_allowed(scope, monitor.get("channels", ())):
            monitor = {}
        return {
            "device_id": device_id,
            "identity": scope["devices"][device_id],
            "session": self._public_state(device_id, scope),
            "monitoring": monitor,
            "cached": True,
        }

    def get_live_state(self, client, grant_id):
        scope = self._view_scope(client, grant_id)
        return {
            "devices": [self._device_state(scope, device) for device in scope["devices"]],
            "tasks": self._visible_tasks(scope, history_limit=0),
        }

    def get_capabilities(self, client: str, grant_id: str, device_id: str) -> dict:
        from lab_control.application.controls import data_sources
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        grant = self._check(client, grant_id, device_id, "view")
        with self.runtime.sessions.lock:
            session = self._connected_session(device_id)
            snapshot = self._remote_snapshot(device_id, grant)
            if snapshot is None:
                fail("请先连接设备以获取通道与实际范围", "disconnected")
            config = session.config
            recorded_kinds = getattr(session.adapter, "recorded_run_kinds", ())
        definition = DEVICE_DEFINITIONS[config.adapter]
        sources = [
            jsonable(source)
            for source in data_sources(config)
            if source.request_defaults.get("duration") is None or source.kind in recorded_kinds
        ]
        for source in sources:
            source["request_defaults"].pop("confirmed", None)
            channels = sorted(
                ch for ch in snapshot.channels if grant.get("full_device_access") or ch in grant["channels"]
            )
            source["sample_form"] = (
                "scalar"
                if source["kind"] == "scalar"
                else "curve"
                if source["kind"] in {"waveform", "spectrum", "trace", "timed_phase"}
                else "other"
            )
            source["frame_modes"] = single_frame.supported_modes(source, grant, definition)
            multiple = (
                definition.acquisition_channel_selection == "multiple"
                and source["key"] in definition.multi_channel_sources
            )
            source["channel_selection"] = {
                "channels": channels,
                "max_count": len(channels) if multiple else 1,
            }
        return {
            "snapshot": jsonable(snapshot),
            "data_sources": sources,
            "acquisition_defaults": {
                "initiate": definition.acquisition_initiate_default,
                "requires_output_authority": definition.acquisition_requires_confirmation,
            },
            "effects": {
                str(channel): {
                    c.name: {
                        "read": "device_io" if c.readable else "unsupported",
                        "write": "output_trigger"
                        if c.requires_confirmation
                        else "acquisition"
                        if c.name == frame_image.OPERATION
                        else "configuration",
                    }
                    for c in caps.operations
                }
                for channel, caps in snapshot.channels.items()
            },
            "acquisition_effect": "device_operation_unless_model_verified",
        }

    def _remote_snapshot(self, device, grant):
        snapshot = self.runtime.sessions.capability_snapshot(device)
        if snapshot is None or not {"apply", "acquire", "process", "results"} <= set(grant["actions"]):
            return snapshot
        full = grant.get("full_device_access")
        if not full and frame_image.OPERATION not in grant["operations"]:
            return snapshot
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        definition = DEVICE_DEFINITIONS[self._connected_session(device).config.adapter]
        cap = frame_image.capability(definition)
        if cap.requires_confirmation and "output_trigger" not in grant["actions"]:
            return snapshot
        channels = dict(snapshot.channels)
        for channel, caps in channels.items():
            if caps.category in frame_image.KINDS and (full or channel in grant["channels"]):
                channels[channel] = replace(caps, operations=(*caps.operations, cap))
        return replace(snapshot, channels=channels)

    def _capability(self, device: str, operation: str, channel: int, grant=None):
        snapshot = (
            self._remote_snapshot(device, grant)
            if operation == frame_image.OPERATION and grant
            else self.runtime.sessions.capability_snapshot(device)
        )
        if snapshot is None or channel not in snapshot.channels:
            fail("设备能力不可用或已过期，请在软件内刷新", "capability_stale")
        cap = snapshot.channels[channel].get(operation)
        if snapshot.stale and not cap.safe_stop:
            fail("设备能力不可用或已过期，请在软件内刷新", "capability_stale")
        return cap

    def _guard(self, client, grant, device, action, *, expected=None, **scope):
        def guard(session) -> None:
            self._check(client, grant, device, action, **scope)
            safe_stop = action == "apply" and self.runtime.sessions.is_safe_stop(
                session,
                "apply",
                DeviceCommand(
                    scope.get("operation", ""), scope.get("parameters", {}), scope.get("channels", (1,))[0]
                ),
            )
            if session.control_group and not safe_stop:
                fail("本地界面正在应用一组参数，请等待完成", "task_busy")
            if expected is not None and (
                session.session_id != expected[0]
                or (not safe_stop and session.configuration_version != expected[1])
            ):
                fail("会话或参数版本已变化，请重新读取并预览", "configuration_conflict")

        return guard

    def _task(
        self, client, grant, device, action, request_id, payload, start, *, fingerprint_payload=None
    ) -> dict:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValidationError("request_id 必须为 1..128 字符的唯一标识")
        fingerprint = self.ledger.fingerprint([grant, device, action, fingerprint_payload or payload])
        with self.lock:
            self._check(client, grant, device, action)
            # stop_task already performed the replay check under this same lock.
            previous = None if action == "stop" else self.ledger.find_request(client, request_id, fingerprint)
            if previous:
                return self._lookup_task(previous["id"])
            if any(
                c["task"]["client_id"] == client and c["task"]["request_id"] == request_id
                for c in (*self.active.values(), *self.unjournaled.values())
            ):
                fail("request_id 已用于不同请求", "request_conflict")
            if action != "stop" and (
                len(self.active) >= 128
                or (
                    action != "process"
                    and sum(
                        ctx["task"]["device_id"] == device
                        and ctx["task"]["action"] not in {"monitor", "record", "stop", "process"}
                        for ctx in self.active.values()
                    )
                    >= 4
                )
            ):
                fail("活动任务已达上限", "task_busy")
            request = payload.get("request", payload)
            channels = request.get("channels", [1]) if action in {"acquire", "monitor", "record"} else []
            require_full_scope = False
            if action == "apply":
                channels = [self.previews.get(payload["preview_id"], {}).get("channel", 1)]
            if action == "stop":
                target = self._lookup_task(payload["task_id"])
                channels = target.get("channels", [])
                require_full_scope = target.get("require_full_scope", False)
            self._check(
                client, grant, device, action, channels=tuple(channels), require_full_scope=require_full_scope
            )
            task = {
                "id": uuid4().hex,
                "client_id": client,
                "grant_id": grant,
                "device_id": device,
                "action": action,
                "request_id": request_id,
                "state": "accepted",
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "result": {},
                "error": "",
                "code": "",
                "channels": channels,
            }
            if require_full_scope:
                task["require_full_scope"] = True
            if action == "stop":
                task["target_task_id"] = payload["task_id"]
            if fingerprint_payload is not None:
                # The original preview may have expired by the time the client retries.
                task["original_request_fingerprint"] = self.ledger.fingerprint(
                    [grant, device, action, payload]
                )
            audit = self.repository.audit_sink.try_record if action == "stop" else self.repository.audit
            audit(
                "agent_request_accepted",
                task=task,
                parameters=payload,
                identity=self.identity(device),
                before=self._state(device),
            )
            try:
                self.ledger.insert(task, fingerprint)
            except sqlite3.IntegrityError as exc:
                raise DeviceError("request_id 已用于不同请求", "request_conflict") from exc
            except Exception as exc:
                if action != "stop":
                    raise
                # Journal failure must never prevent an authorized cleanup.
                task["persistence_error"] = str(exc)
            context = {
                "task": task,
                "future": None,
                "monitor": None,
                "stop": None,
                "fingerprint": fingerprint,
            }
            self.active[task["id"]] = context
            try:
                start(context)
                task["state"] = "running"
            except Exception as exc:
                self._finish(context, exc=exc)
            else:
                self._persist(context)
            self.wake.set()
            return deepcopy(task)

    def connect_device(self, client, grant_id, device_id, request_id, configure_acquisition=False):
        def start(ctx):
            scope = self._check(client, grant_id, device_id, "connect")
            if configure_acquisition:
                self._check(client, grant_id, device_id, "acquisition_setup")
            state = self._state(device_id)
            if state:
                if state.get("connectionState") not in {"connected", "busy"}:
                    fail("已有会话不可用，请显式断开后重连", "disconnected")
                session = self._connected_session(device_id)
                if configure_acquisition and not session.acquisition_setup_enabled:
                    fail("现有只读会话未启用采集初始化，请先断开后重新连接", "acquisition_setup_required")
                future: Future = Future()
                future.set_result({"reused": True, "session": self._public_state(device_id, scope)})
                ctx["future"] = future
            else:

                def admission(identity):
                    grant = self._check(client, grant_id, device_id, "connect")
                    if configure_acquisition:
                        self._check(client, grant_id, device_id, "acquisition_setup")
                    if identity is not None:
                        expected = grant["devices"][device_id]
                        if (
                            any(
                                getattr(identity, key).strip().casefold() != expected[key].strip().casefold()
                                for key in ("manufacturer", "model")
                            )
                            or readable_serial(identity.serial).casefold()
                            != expected["serial"].strip().casefold()
                        ):
                            fail("连接身份与实验授权不符", "identity_conflict")

                if self.runtime.connections.pending_intent(device_id):
                    fail("已有连接任务，请等待完成", "task_busy")
                opened = self.runtime.connect(
                    device_id, configure_acquisition=configure_acquisition, admission=admission
                )
                published: Future = Future()

                def adopt(completed):
                    try:
                        identity = completed.result()
                        with self.runtime.sessions.lock:
                            current = self.runtime.sessions.sessions.get(device_id)
                            if not current or current.identity is not identity:
                                fail("设备会话已切换，请重新核对状态", "configuration_conflict")
                            session_id = current.session_id
                        self.runtime.connections.adopt_explicit(device_id, session_id, admission)
                        published.set_result(identity)
                    except Exception as exc:
                        published.set_exception(exc)

                ctx["future"] = published
                opened.add_done_callback(adopt)

        return self._task(
            client,
            grant_id,
            device_id,
            "connect",
            request_id,
            {"configure_acquisition": configure_acquisition},
            start,
        )

    def disconnect_device(self, client, grant_id, device_id, request_id):
        def run():
            self._check(client, grant_id, device_id, "disconnect")
            self.runtime.connections.disconnect(device_id).result()
            return {"disconnected": True, "output_state": "unchanged_or_unknown"}

        return self._task(
            client,
            grant_id,
            device_id,
            "disconnect",
            request_id,
            {},
            lambda ctx: ctx.update(future=self.worker.submit(run)),
        )

    def _connection_result(self, task, value):
        """Report workstation policy and activity without starting or replacing a writer."""
        device = task["device_id"]
        configured = self.runtime.record_on_connect.get(device)
        policy = bool(configured and configured == self.identity(device)["adapter"])
        status = {"enabled": policy, "active": False, "state": "inactive"}
        result = {**jsonable(value), "record_on_connect": status}
        with self.runtime.monitoring.lock, self.runtime.sessions.lock:
            monitor = self.runtime.monitoring.tasks.get(device)
            session = self.runtime.sessions.sessions.get(device)
            reference = self._pending_start(device)
            if reference:
                status.update(state=reference["phase"], pending=True)
            elif monitor and monitor.running and (monitor.recording_preparation or monitor.recording):
                preparing = monitor.recording_preparation is not None
                status.update(active=True, state="preparing" if preparing else "recording")
                reference = next(
                    (
                        ctx["task"]
                        for ctx in self.active.values()
                        if ctx["monitor"] is monitor
                        and ctx["task"]["action"] == "record"
                        and not task_tracking.recording_detached(ctx)
                    ),
                    None,
                ) or self._gui_task(device, monitor)
            elif session and session.auto_record_error:
                status.update(state="failed", code="record_on_connect_failed")
                return result
            elif monitor and monitor.recorder and monitor.recorder.pause_reason:
                status.update(state="paused")
                reference = self._gui_task(device, monitor)
            else:
                return result
            try:
                self._check_task_view(task["client_id"], task["grant_id"], reference)
            except DeviceError:
                return result
            # Subsequent queries from a narrower grant must not disclose this association.
            task["channels"] = list(reference["channels"])
            if reference.get("require_full_scope"):
                task["require_full_scope"] = True
            status.update(origin=reference.get("origin", "agent"), task_id=reference["id"])
        return result

    def read_parameters(self, client, grant_id, device_id, operations, channel=1):
        self._check(client, grant_id, device_id, "read_parameters", channels=(channel,))
        if not operations or len(operations) > 32:
            raise ValidationError("每次读取 1..32 项参数")
        for operation in operations:
            if not self._capability(device_id, operation, channel).readable:
                fail("参数不支持读回", "unsupported")
        if self._state(device_id).get("pending", 0) >= 4:
            fail("设备正在处理请求，请稍后读取", "task_busy")
        future = self.runtime.sessions.submit(
            device_id,
            "read_settings",
            (tuple(operations), channel),
            before_io=self._guard(client, grant_id, device_id, "read_parameters", channels=(channel,)),
        )
        return future

    def preview_change(self, client, grant_id, device_id, operation, parameters, channel=1, partial=False):
        grant = self._check(client, grant_id, device_id, "apply", channels=(channel,), operation=operation)
        cap = self._capability(device_id, operation, channel, grant)
        if not cap.writable:
            fail("参数只读", "unsupported")
        missing = [key for key, spec in cap.parameters.items() if spec.required and key not in parameters]
        baseline = None
        if partial and cap.partial_update == "none" and set(parameters) != set(cap.parameters):
            raise ValidationError(
                "无法保留未填字段：" + ", ".join(sorted(set(cap.parameters) - set(parameters)))
            )
        if partial and not parameters:
            raise ValidationError("局部修改至少需要一个字段")
        if partial and cap.partial_update == "read_merge" and set(parameters) != set(cap.parameters):
            readings = self.read_parameters(client, grant_id, device_id, [operation], channel).result()
            baseline = self._merge_baseline(readings, operation, channel, cap)
            parameters = cap.merge_update(baseline, parameters)
        elif missing and not (partial and cap.partial_update == "native"):
            raise ValidationError("缺少必填字段：" + ", ".join(missing))
        values = cap.validate(parameters)
        self._check(
            client, grant_id, device_id, "apply", channels=(channel,), operation=operation, parameters=values
        )
        if cap.requires_confirmation:
            self._check(client, grant_id, device_id, "output_trigger")
        state = self._state(device_id)
        preview = {
            "id": uuid4().hex,
            "client_id": client,
            "grant_id": grant_id,
            "device_id": device_id,
            "operation": operation,
            "parameters": values,
            "channel": channel,
            "session_id": state["sessionId"],
            "configuration_version": state["configurationVersion"],
            "requires_output_authority": cap.requires_confirmation,
            "expires_at": time.time() + 300,
            **({"baseline": baseline} if baseline is not None else {}),
        }
        with self.lock:
            self.previews = {k: p for k, p in self.previews.items() if p["expires_at"] > time.time()}
            if len(self.previews) >= 256:
                fail("未执行预览过多，请等待预览过期", "task_busy")
            self.previews[preview["id"]] = preview
        return deepcopy(preview)

    def _merge_baseline(self, readings, operation, channel, cap):
        matches = [
            r
            for r in readings
            if r.operation == operation
            and r.channel == channel
            and (r.quality == "good" or (not self.runtime.hardware and r.quality == "simulated"))
        ]
        if (
            len(matches) != 1
            or not isinstance(matches[0].value, dict)
            or set(matches[0].value) != set(cap.parameters)
        ):
            raise ValidationError("无法可靠读回组合参数：" + operation)
        try:
            return cap.validate(matches[0].value)
        except ValidationError as exc:
            raise ValidationError(f"{operation} 无法保留当前模式下的字段：{exc}") from exc

    def apply_change(self, client, grant_id, device_id, preview_id, request_id):
        fingerprint_payload = None
        with self.lock:
            preview = self.previews.get(preview_id, {})
            if (
                preview.get("operation") == frame_image.OPERATION
                and preview["client_id"] == client
                and preview["grant_id"] == grant_id
                and preview["device_id"] == device_id
            ):
                fingerprint_payload = {"operation": frame_image.OPERATION, "channel": preview["channel"]}

        def start(ctx):
            preview = self.previews.get(preview_id)
            if (
                preview is None
                or preview["client_id"] != client
                or preview["grant_id"] != grant_id
                or preview["device_id"] != device_id
                or preview["expires_at"] <= time.time()
            ):
                fail("预览不存在或已过期，请重新预览", "preview_expired")
            scope = dict(
                channels=(preview["channel"],),
                operation=preview["operation"],
                parameters=preview["parameters"],
            )
            check = self._guard(
                client,
                grant_id,
                device_id,
                "apply",
                expected=(preview["session_id"], preview["configuration_version"]),
                **scope,
            )

            def guard(session):
                check(session)
                image_grant = (
                    self.policy.require_grant(client, grant_id)
                    if preview["operation"] == frame_image.OPERATION
                    else None
                )
                cap = self._capability(device_id, preview["operation"], preview["channel"], image_grant)
                if cap.requires_confirmation:
                    self._check(client, grant_id, device_id, "output_trigger")
                if "baseline" in preview:
                    self._check(
                        client, grant_id, device_id, "read_parameters", channels=(preview["channel"],)
                    )
                    readings = session.adapter.read_settings((preview["operation"],), preview["channel"])
                    if (
                        self._merge_baseline(readings, preview["operation"], preview["channel"], cap)
                        != preview["baseline"]
                    ):
                        fail(f"{cap.name} 读回基准已变化，请重新预览", "preview_expired")
                self.repository.audit(
                    "agent_write_started",
                    task_id=ctx["task"]["id"],
                    client_id=client,
                    grant_id=grant_id,
                    preview=preview,
                    before=jsonable(session.settings.get((preview["channel"], preview["operation"]))),
                )

            if preview["operation"] == frame_image.OPERATION:
                self._start_frame_image(ctx, client, grant_id, device_id, preview["channel"], guard)
                return
            ctx["future"] = self.runtime.sessions.submit(
                device_id,
                "apply",
                DeviceCommand(
                    preview["operation"], preview["parameters"], preview["channel"], confirmed=True
                ),
                before_io=guard,
            )

        return self._task(
            client,
            grant_id,
            device_id,
            "apply",
            request_id,
            {"preview_id": preview_id},
            start,
            fingerprint_payload=fingerprint_payload,
        )

    def _start_frame_image(self, ctx, client, grant, device, channel, guard):
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        job = frame_image.FrameImage()
        ctx.update(frame_image=job, cancel=job.cancel)
        with self.runtime.sessions.lock:
            session = self._connected_session(device)
            category = self.runtime.sessions.capability_snapshot(device).channels[channel].category
        kind = frame_image.KINDS[category]
        request = {"kind": kind, "channels": [channel]}
        acquisition = self._request(client, grant, device, "acquire", request, expected=session)
        definition = DEVICE_DEFINITIONS[session.config.adapter]
        context = self.repository.new_save_context(GENERAL, "single_frame", device_id=device)

        def authorize():
            self._check(client, grant, device, "apply", channels=(channel,), operation=frame_image.OPERATION)
            for action in ("acquire", "process", "results"):
                self._check(client, grant, device, action, channels=(channel,))

        def before_io(current):
            job.checkpoint()
            guard(current)
            authorize()

        if kind == "waveform":
            # The queued operation and the renderer still have bounded deadlines.
            # During acquisition the native Single worker owns the physical timeout.
            def arm(current):
                before_io(current)
                job.deadline = float("inf")

            with self.runtime.sessions.lock:
                self._connected_session(device, session)
                read = self._single_read(client, grant, device, acquisition, job.cancel, arm)
        else:
            with self.runtime.sessions.lock:
                self._connected_session(device, session)
                read = self.runtime.sessions.submit(device, "acquire", acquisition, before_io=before_io)

        def save():
            try:
                batch = (
                    read.result()
                    if kind == "waveform"
                    else read.result(timeout=max(0, job.deadline - time.monotonic()))
                )
                if kind == "waveform":
                    job.deadline = time.monotonic() + frame_image.TIME_BUDGET
            except TimeoutError:
                if not read.done():
                    raise frame_image.timeout_error() from None
                raise
            return job.save(batch, kind, channel, context.slot_label, definition, authorize)

        ctx["future"] = self.worker.submit(save)

    def _request(self, client, grant, device, action, value, *, expected=None):
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        allowed = {
            "kind",
            "channels",
            "points",
            "quantity",
            "initiate",
            "waveform_extent",
            "duration",
            "sample_rate",
        }
        if not isinstance(value, dict) or value.keys() - allowed:
            raise ValidationError("采集请求含未知字段；确认权限由服务器管理")
        session = self._connected_session(device, expected)
        definition = DEVICE_DEFINITIONS[session.config.adapter]
        request = AcquisitionRequest(
            **{
                "initiate": definition.acquisition_initiate_default,
                **value,
                "channels": tuple(value.get("channels", [1])),
                "confirmed": True,
            }
        )
        request.validate()
        if request.kind == "status":
            from lab_control.application.controls import data_sources

            if len(request.channels) != 1 or not any(
                source.kind == "status" and source.quantity == request.quantity
                for source in data_sources(session.config)
            ):
                raise ValidationError("请选择该设备公布的单通道参数读回数据源")
            self._check(client, grant, device, "read_parameters", channels=request.channels)
        if len(request.channels) > 1:
            from lab_control.application.controls import data_sources

            if definition.acquisition_channel_selection == "single":
                raise ValidationError("该型号每轮只支持一个通道")
            supported = any(
                source.kind == request.kind
                and (not request.quantity or source.quantity == request.quantity)
                and source.key in definition.multi_channel_sources
                for source in data_sources(session.config)
            )
            if not supported:
                raise ValidationError(f"数据源 {request.kind}/{request.quantity} 每轮只支持一个通道")
        scope = self._check(client, grant, device, action, channels=request.channels)
        if (
            request.initiate
            or request.waveform_extent == "memory"
            or definition.acquisition_requires_confirmation
        ):
            self._check(client, grant, device, "output_trigger")
        setup_authorized = "acquisition_setup" in scope["actions"]
        return replace(request, allow_setup=setup_authorized, prepare_session=setup_authorized)

    def _single_read(self, client, grant, device, acquisition, cancel, guard):
        from lab_control.instruments.scope_single import SingleCapture

        def before_io(session):
            guard(session)
            self._check(client, grant, device, "output_trigger")

        self._check(client, grant, device, "output_trigger")
        return self.runtime.sessions.submit_single(
            device, SingleCapture(acquisition, cancel=cancel), before_io=before_io
        )

    @staticmethod
    def _scope_waveform(session, request):
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        return (
            request.kind == "waveform"
            and DEVICE_DEFINITIONS[session.config.adapter].category == "oscilloscope"
        )

    def _submit_frame(self, ctx, client, grant, device, expected, request, guard):
        with self.runtime.sessions.lock:
            self._connected_session(device, expected)
            if self._scope_waveform(expected, request):
                cancel = ctx.setdefault("cancel", threading.Event())
                return self._single_read(client, grant, device, request, cancel, guard)
            return self.runtime.sessions.submit(
                device, "observe" if request.kind == "status" else "acquire", request, before_io=guard
            )

    def save_frame(
        self, client, grant_id, device_id, source, channel, mode, destination, stem, request_id, directory=""
    ):
        payload = dict(
            source=source,
            channels=[channel],
            mode=mode,
            destination=destination,
            stem=stem,
            directory=directory,
        )
        return self._task(
            client,
            grant_id,
            device_id,
            "acquire",
            request_id,
            payload,
            lambda ctx: single_frame.start_frame(self, ctx, client, grant_id, device_id, payload),
        )

    def acquire_once(self, client, grant_id, device_id, request, request_id):
        def start(ctx):
            expected = self._connected_session(device_id)
            acquisition = self._request(client, grant_id, device_id, "acquire", request, expected=expected)
            if acquisition.duration is not None:
                raise ValidationError("定时采集请使用 start_recording")
            context = self.repository.new_save_context(
                GENERAL,
                "single_frame",
                device_id=device_id,
                identity=expected.identity,
                resource=expected.config.resource,
                channels=acquisition.channels,
            )

            def guard(session):
                self._request(client, grant_id, device_id, "acquire", request, expected=expected)
                self.repository.audit("agent_acquisition_started", task_id=ctx["task"]["id"])

            read = self._submit_frame(ctx, client, grant_id, device_id, expected, acquisition, guard)

            def save():
                batch = read.result()
                self.runtime.monitoring._validate_saved_batch(batch)
                folder = self.repository.export(batch, GENERAL, context=context)
                ctx["folder"] = str(folder)
                return self._batch_summary(batch)

            ctx["future"] = self.worker.submit(save)

        return self._task(client, grant_id, device_id, "acquire", request_id, request, start)

    def start_monitoring(
        self, client, grant_id, device_id, request, request_id, interval=0.5, recording=False
    ):
        action = "record" if recording else "monitor"

        def start(ctx):
            expected = self._connected_session(device_id)
            acquisition = self._request(client, grant_id, device_id, action, request, expected=expected)
            if acquisition.duration is not None:
                if not recording:
                    raise ValidationError("定时采集请使用 start_recording")
                self._start_finite_recording(ctx, client, grant_id, device_id, acquisition, request, expected)
                return
            monitoring = self.runtime.monitoring
            # Atomic with GUI starts. Never merge/replace another experiment implicitly.
            with monitoring.lock, self.runtime.sessions.lock:
                self._connected_session(device_id, expected)
                existing = monitoring.tasks.get(device_id)
                if existing and (
                    existing.running
                    or existing.pending
                    or existing.write_pending
                    or existing.recording_preparation
                    or (existing.recorder and not existing.recorder.binary_done)
                ):
                    fail("设备已有监测或记录；请查看任务并明确停止后再启动", "task_conflict")
                ctx["future"] = monitoring.start(
                    device_id,
                    (acquisition,),
                    interval=interval,
                    record_interval=None,
                    mode=GENERAL,
                    recording=recording,
                    background=True,
                )
                ctx["monitor"] = monitoring.tasks[device_id]
                if not recording:
                    task_tracking.observe_recordings(self, ctx)
                if recording and ctx["future"] is not None:
                    # Bind this writer at preparation completion, even between watcher ticks.
                    ctx["future"].add_done_callback(lambda _future: task_tracking.tracked_recorder(ctx))

                def before_acquire(session, current):
                    from lab_control.instruments.registry import DEVICE_DEFINITIONS

                    self._guard(client, grant_id, device_id, action, channels=current.channels)(session)
                    if (
                        current.initiate
                        or current.waveform_extent == "memory"
                        or DEVICE_DEFINITIONS[session.config.adapter].acquisition_requires_confirmation
                    ):
                        self._check(client, grant_id, device_id, "output_trigger")
                    if current.kind == "status":
                        self._check(client, grant_id, device_id, "read_parameters", channels=current.channels)
                    if current.allow_setup:
                        self._check(client, grant_id, device_id, "acquisition_setup")

                ctx["monitor"].before_acquire = before_acquire
                ctx["task"]["monitoring_context_id"] = ctx["monitor"].monitoring_context_id

        return self._task(
            client, grant_id, device_id, action, request_id, {"request": request, "interval": interval}, start
        )

    def start_recording(self, client, grant_id, device_id, request, request_id, interval=0.5):
        return self.start_monitoring(client, grant_id, device_id, request, request_id, interval, True)

    def _start_finite_recording(self, ctx, client, grant, device, acquisition, request, expected):
        from lab_control.storage.recording import read_frames

        sessions = self.runtime.sessions
        with sessions.lock:
            session = self._connected_session(device, expected)
            if acquisition.kind not in getattr(session.adapter, "recorded_run_kinds", ()):
                raise DeviceError("型号未提供此定时采集入口", "capture_unsupported")

            def guard(_session):
                self._request(client, grant, device, "record", request, expected=expected)
                if acquisition.allow_setup:
                    self._check(client, grant, device, "acquisition_setup")

            future = sessions.start_acquisition(device, acquisition, before_io=guard)
            recorder = session.direct_recording
            ctx.update(cancel=threading.Event(), direct_recording=recorder, folder=str(recorder.folder))

        def finish():
            paths = future.result()
            if ctx["cancel"].is_set():
                from lab_control.storage.processing import ProcessingCancelled

                raise ProcessingCancelled("定时采集已停止")
            if paths and recorder.committed:
                tail = list(read_frames(Path(paths[-1]), after=recorder.committed - 1))
                if len(tail) == 1 and tail[0]["sequence"] == recorder.committed:
                    config = tail[0]["configuration"]
                    if config.get("final") is True and config.get("complete") is True:
                        evidence = recorder.snapshot()
                        return {**evidence, "frames": recorder.committed}
            raise DeviceError("定时采集缺少完整的结束帧", "incomplete_recording")

        published: Future = Future()
        ctx["future"] = published

        def completed(_future):
            try:
                published.set_result(finish())
            except Exception as exc:
                published.set_exception(exc)

        future.add_done_callback(completed)

    def get_latest_measurement(self, client, grant_id, device_id, kind="scalar", quantity="", channel=1):
        self._check(client, grant_id, device_id, "view", channels=(channel,))
        monitoring = self.runtime.monitoring
        with monitoring.lock:
            monitor = monitoring.tasks.get(device_id)
            if monitor is None:
                return {"available": False, "code": "not_sampled"}
            if not monitor.running or monitor.recovery is not None:
                return {"available": False, "code": "stale"}
            frame = monitoring.latest(device_id, kind, quantity, channel)
            if frame is None:
                key = (kind, quantity + (f":{channel}" if kind == "status" else ""))
                return {"available": False, "code": "stale" if key in monitor.frames else "not_sampled"}
        selected = tuple(m for m in frame.batch.measurements if m.channel == channel)
        if not selected:
            return {"available": False, "code": "not_sampled"}
        overloaded = all(m.channel_overload for m in selected)
        return {
            "available": not overloaded,
            "code": "overload" if overloaded else "",
            "sequence": frame.sequence,
            "session_id": frame.session_id,
            "configuration_version": frame.configuration_version,
            "age_seconds": time.perf_counter() - frame.received_at,
            **self._batch_summary(replace(frame.batch, measurements=selected)),
        }

    @staticmethod
    def _batch_summary(batch: MeasurementBatch) -> dict:
        import numpy as np

        from lab_control.domain.recording import CaptureIntegrity, capture_warning

        integrity = CaptureIntegrity()
        integrity.frame(batch)
        evidence = integrity.snapshot()
        usable = sorted(
            {m.channel for m in batch.measurements if not m.channel_overload and np.size(m.values)}
        )
        return {
            "complete": bool(usable) and not capture_warning(evidence),
            "overload_counts": evidence["overload_counts"],
            "available_channels": usable,
            "timestamp": batch.timestamp,
            "time_basis": batch.time_basis,
            "validation": batch.validation,
            "single_completed": batch.performance.get("single_completed") is True,
            "measurements": [
                {
                    "quantity": m.quantity,
                    "unit": m.unit,
                    "channel": m.channel,
                    "quality": str(m.quality),
                    "points": int(np.size(m.values)),
                    "preview": jsonable(np.asarray(m.values).reshape(-1)[:16]),
                }
                for m in batch.measurements
            ],
        }

    def _check_task_view(self, client, grant_id, task):
        self._check(
            client,
            grant_id,
            task["device_id"],
            "view",
            channels=tuple(task.get("channels", [])),
            require_full_scope=task.get("require_full_scope", False),
        )

    def get_task_status(self, client, grant_id, task_id):
        task = self._lookup_task(task_id)
        self._check_task_view(client, grant_id, task)
        with self.lock:
            ctx = self.active.get(task_id)
            recorder = task_tracking.tracked_recorder(ctx) if ctx else None
            if recorder is not None:
                task["recording"] = recorder.snapshot()
        return task

    def _recent_tasks(self, *, history_limit=200, history_offset=0):
        with self.lock:
            task_tracking.collect_recordings(self)
            # The history limit must not evict long-running or unjournaled tasks.
            live = {key: deepcopy(ctx["task"]) for key, ctx in self.active.items()}
            if not history_limit:
                return list(live.values())
            live.update({key: deepcopy(ctx["task"]) for key, ctx in self.unjournaled.items()})
            try:
                history = self.ledger.tasks(history_only=True, limit=history_limit, offset=history_offset)
            except (sqlite3.Error, OSError) as exc:
                self.repository.audit_sink.try_record("agent_history_unavailable", error=str(exc))
                history = []
            return [*live.values(), *(t for t in history if t["id"] not in live)]

    def list_tasks(self, client, grant_id, history_limit=200, history_offset=0):
        if not 0 <= history_limit <= 200 or history_offset < 0:
            raise ValidationError("历史任务分页超出范围")
        return self._visible_tasks(self._view_scope(client, grant_id), history_limit, history_offset)

    def _visible_tasks(self, scope, history_limit, history_offset=0):
        devices = scope["devices"]
        with self.lock:
            recent = self._recent_tasks(history_limit=history_limit, history_offset=history_offset)
            tasks = [t for t in recent if t["device_id"] in devices]
            with self.runtime.monitoring.lock:
                contexts = {
                    ctx["task"].get("monitoring_context_id")
                    for ctx in self.active.values()
                    if ctx["monitor"] is not None and not task_tracking.recording_detached(ctx)
                }
                for device, monitor in self.runtime.monitoring.tasks.items():
                    if device in devices and monitor.monitoring_context_id not in contexts:
                        local = self._gui_task(device, monitor)
                        if local["state"] in ACTIVE:
                            tasks.append(local)
                for device in devices:
                    pending = self._pending_start(device)
                    if pending:
                        tasks.append(pending)
        return [
            task
            for task in tasks
            if self.policy.channels_allowed(
                scope, task.get("channels", ()), task.get("require_full_scope", False)
            )
        ]

    def _pending_start(self, device):
        """Caller owns the monitor lock, shared with the deferred start callback."""
        with self.runtime.sessions.lock:
            session = self.runtime.sessions.sessions.get(device)
            revision = self.runtime.monitoring.stop_revision(device)
            if not session or session.closing or session.pending_record_revision != revision:
                return None
            return {
                "id": automatic_task_id(session, revision),
                "device_id": device,
                "origin": "local_ui",
                "state": "running",
                "action": "record",
                "phase": "waiting_for_inputs" if session.state == "connected" else "waiting_for_connection",
                "channels": [],
                # No verified input list yet. A subset grant cannot cancel or see this task.
                "require_full_scope": True,
            }

    @staticmethod
    def _gui_task(device, monitor):
        recorder = monitor.recorder
        writing = recorder is not None and not recorder.finished.done()
        recording = (
            monitor.recording
            or monitor.recording_preparation is not None
            or (not monitor.running and writing)
        )
        task = {
            "id": monitor.auto_record_id or "gui-" + monitor.monitoring_context_id,
            "device_id": device,
            "origin": "local_ui",
            "state": "running",
            "action": "record" if recording else "monitor",
            "monitoring_context_id": monitor.monitoring_context_id,
            "recording": recorder.snapshot() if recorder else {},
            "channels": sorted({channel for request in monitor.requests for channel in request.channels}),
        }
        if monitor.recording_preparation:
            task["phase"] = "preparing"
        elif monitor.recording:
            task["phase"] = "recording"
        elif recorder and recorder.pause_reason:
            task["phase"] = "paused"
        if not monitor.running:
            stop = monitor.stop_future
            if monitor.stopping:
                task["state"] = "stopping"
            elif writing:
                task["state"] = "converting"
            elif stop is not None and not stop.done():
                task["state"] = "stopping"
            else:
                task["state"] = "completed"
                task_tracking.monitor_outcome(task, monitor, task["recording"])
        return task

    def _lookup_task(self, task_id):
        with self.lock:
            if task_id in self.active:
                return deepcopy(self.active[task_id]["task"])
            if task_id in self.unjournaled:
                return deepcopy(self.unjournaled[task_id]["task"])
            if task_id in self.cancelled_starts:
                return deepcopy(self.cancelled_starts[task_id])
        if task_id.startswith("gui-"):
            with self.runtime.monitoring.lock, self.runtime.sessions.lock:
                for device, monitor in self.runtime.monitoring.tasks.items():
                    if (monitor.auto_record_id or "gui-" + monitor.monitoring_context_id) == task_id:
                        return self._gui_task(device, monitor)
                for device, session in self.runtime.sessions.sessions.items():
                    pending = self._pending_start(device)
                    if pending and pending["id"] == task_id:
                        return pending
                    revision = self.runtime.monitoring.stop_revision(device)
                    if session.auto_record_error and automatic_task_id(session, revision) == task_id:
                        return {
                            "id": task_id,
                            "device_id": device,
                            "origin": "local_ui",
                            "state": "failed",
                            "action": "record",
                            "require_full_scope": True,
                            "code": "record_on_connect_failed",
                            "error": session.auto_record_error,
                        }
            fail("本地任务已结束或被替换", "task_not_found")
        return self.ledger.get(task_id)

    def stop_task(self, client, grant_id, task_id, request_id):
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValidationError("request_id 必须为 1..128 字符的唯一标识")
        with self.lock:
            previous = self.recent_stops.get((client, request_id))
            if previous and (previous["target_task_id"] != task_id or previous["grant_id"] != grant_id):
                fail("request_id 已用于不同请求", "request_conflict")
            for ctx in (*self.active.values(), *self.unjournaled.values()):
                task = ctx["task"]
                if task["client_id"] == client and task["request_id"] == request_id:
                    if task.get("target_task_id") != task_id or task["grant_id"] != grant_id:
                        fail("request_id 已用于不同请求", "request_conflict")
                    previous = task
                    break
            if previous is None:
                try:
                    previous = self.ledger.find_stop(client, request_id, grant_id, task_id)
                except (sqlite3.Error, OSError, ValueError) as exc:
                    # Never reinterpret an unreadable historic command as a new
                    # operation. Only a known active target can be cleaned up.
                    if task_id not in self.active and not task_id.startswith("gui-"):
                        raise DeviceError("任务记录暂不可用", "task_persistence_failed") from exc
                    self.repository.audit_sink.try_record(
                        "agent_journal_failed", task_id=task_id, error=str(exc)
                    )
            if previous is not None:
                self._check_task_view(client, grant_id, previous)
                self._check(client, grant_id, previous["device_id"], "stop")
                return deepcopy(previous)
            return self._start_stop(client, grant_id, task_id, request_id)

    def _start_stop(self, client, grant_id, task_id, request_id):
        target = self._lookup_task(task_id)
        device = target["device_id"]

        def start(ctx):
            with self.lock:
                original = self.active.get(task_id)
                if original:
                    self._stop(original, requested=True)
                    ctx["target"] = task_id
                    ctx["stop"] = original.get("stop")
                else:
                    with self.runtime.monitoring.lock, self.runtime.sessions.lock:
                        monitor = self.runtime.monitoring.tasks.get(device)
                        pending = self._pending_start(device)
                        if pending and pending["id"] == task_id:
                            from lab_control.application.runtime import _WAITING_FOR_INPUTS

                            session = self.runtime.sessions.sessions[device]
                            session.pending_record_revision = None
                            if session.last_error == _WAITING_FOR_INPUTS:
                                session.last_error = ""
                            if len(self.cancelled_starts) >= 128:
                                self.cancelled_starts.pop(next(iter(self.cancelled_starts)))
                            self.cancelled_starts[task_id] = dict(
                                pending, state="cancelled", phase="cancelled"
                            )
                            cancelled: Future = Future()
                            cancelled.set_result({"stopped_task": task_id, "cancelled_pending_start": True})
                            ctx["future"] = cancelled
                        elif (
                            task_id.startswith("gui-")
                            and monitor
                            and (monitor.auto_record_id or "gui-" + monitor.monitoring_context_id) == task_id
                            and self._gui_task(device, monitor)["state"] in ACTIVE
                        ):
                            self._check_task_view(client, grant_id, self._gui_task(device, monitor))
                            ctx["future"] = self.runtime.monitoring.stop(device)
                        else:
                            done: Future = Future()
                            done.set_result({"already_finished": True, "task_id": task_id})
                            ctx["future"] = done

        return self._task(client, grant_id, device, "stop", request_id, {"task_id": task_id}, start)

    def _stop(self, ctx, *, requested=False):
        if ctx.get("terminal"):
            return
        if requested:
            ctx["stop_requested"] = True
        task = ctx["task"]
        if task["state"] == "stopping":
            return
        if "cancel" in ctx:
            ctx["cancel"].set()
            if ctx.get("release_job") and ctx["future"].cancel():
                # A cancelled Future never runs its worker's finally block.
                ctx["release_job"](ctx)
                self._finish(ctx, exc=DeviceError("已取消排队的指标任务", "cancelled"))
                return
            with self.runtime.sessions.lock:
                session = self.runtime.sessions.sessions.get(task["device_id"])
                recorder = ctx.get("direct_recording")
                if (
                    recorder is not None
                    and not recorder.binary_done
                    and session is not None
                    and session.direct_recording is recorder
                ):
                    self.runtime.sessions.stop_acquisition(task["device_id"])
        monitor = ctx.get("monitor")
        if monitor is not None:
            with self.runtime.monitoring.lock:
                # A stale user stop addresses the old recording. Grant revocation
                # still stops the monitor that uses that grant for every read.
                if requested and task_tracking.recording_detached(ctx):
                    return
                if self.runtime.monitoring.tasks.get(task["device_id"]) is monitor:
                    if ctx.get("local_batch"):
                        if monitor.running and monitor.recording:
                            self.runtime.monitoring.set_recording(task["device_id"], False)
                    else:
                        ctx["stop"] = self.runtime.monitoring.stop(task["device_id"])
        # Single accepted commands are not cancellable; continue tracking completion.
        task["state"] = "stopping"
        self._persist(ctx)

    def _persist(self, ctx):
        return task_tracking.persist(self, ctx)

    def _finish(self, ctx, result=None, exc=None):
        task_tracking.finish(self, ctx, result, exc)

    def _register_artifacts(self, task, folder):
        artifacts.register_artifacts(self, task, folder)

    def list_artifacts(self, client, grant_id, task_id=""):
        return artifacts.list_artifacts(self, client, grant_id, task_id)

    def get_artifact(self, client, grant_id, artifact_id):
        return artifacts.get_artifact(self, client, grant_id, artifact_id)

    def artifact_path(self, client, grant_id, artifact_id):
        return artifacts.artifact_path(self, client, grant_id, artifact_id)

    def _tick(self):
        task_tracking.tick(self)

    def _watch(self):
        while not self.closing:
            self.wake.wait(0.1)
            self.wake.clear()
            try:
                self._tick()
            except Exception as exc:
                self.repository.audit_sink.try_record("agent_tracking_failed", error=str(exc))

    def snapshot(self, *, active_only=False):
        self.refresh_desktop_grant()
        if active_only:
            with self.lock:
                task_tracking.collect_recordings(self)
                tasks = []
                for ctx in self.active.values():
                    task = deepcopy(ctx["task"])
                    if task["state"] not in ACTIVE:
                        continue
                    recorder = task_tracking.tracked_recorder(ctx)
                    if recorder:
                        task["recorded_frames"] = recorder.snapshot()["committed"]
                    tasks.append(task)
        else:
            tasks = self._recent_tasks()
        return {
            **self.policy.snapshot(),
            "tasks": tasks,
            "server": self.server.snapshot() if self.server else {"running": False},
        }

    def stop_local(self, task_id):
        """Local operator can always request cleanup, even after revocation."""
        with self.lock:
            ctx = self.active.get(task_id)
            if ctx:
                self._stop(ctx, requested=True)
        self.wake.set()

    def close(self):
        self.closing = True
        errors = []
        if self.server:
            try:
                self.server.close()
            except Exception as exc:
                errors.append(exc)
        self.wake.set()
        self.thread.join()
        with self.lock:
            for ctx in list(self.active.values()):
                try:
                    self._stop(ctx)
                except Exception as exc:
                    errors.append(exc)
        self.worker.shutdown(wait=True)
        self.metrics.close()
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(str(secondary))
            raise errors[0]
        # Runtime closes monitoring next. Persist incomplete state now; finalize
        # after its drain, before repository closure, through finalize_close().

    def finalize_close(self):
        self._tick()
        with self.lock:
            for ctx in list(self.active.values()):
                self._finish(ctx, exc=DeviceError("退出后最终状态未确认", "outcome_unknown"))
            task_tracking.retry_journal(self)
