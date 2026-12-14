"""Optional per-installation recording of scalar scan devices after identity verification."""

import json

from lab_control.application.monitor_timing import workspace_timing
from lab_control.domain.instruments import AcquisitionRequest, DeviceError


def load_devices(repository):
    path = repository.root / "config" / "record-on-connect.json"
    try:
        devices = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(devices, dict) or not all(
            isinstance(key, str) and isinstance(adapter, str) and adapter for key, adapter in devices.items()
        ):
            raise ValueError("Expected an object mapping device IDs to adapter IDs")
        return devices
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        repository.audit("record_on_connect_config_error", error=str(exc))
        return {}


def automatic_task_id(session, revision):
    return f"gui-auto-{session.session_id}-{revision}"


def start_recording(runtime, device_id, adapter):
    if runtime.record_on_connect.get(device_id) != adapter:
        return
    session = runtime.sessions.sessions.get(device_id)
    if session is None or session.closing:
        return

    def failed(exc):
        message = f"已连接，自动记录启动失败：{exc}"
        with runtime.sessions.lock:
            if runtime.sessions.sessions.get(device_id) is session:
                session.last_error = message
                session.auto_record_error = message
        runtime.sessions.audit.try_record("record_on_connect_failed", device_id=device_id, error=message)
        runtime.sessions.emit("error", device_id, error=message)

    def finished(future):
        try:
            future.result()
        except Exception as exc:
            failed(exc)

    try:
        state = runtime.monitoring.snapshots(only_device=device_id).get(device_id, {})
        if state.get("recording"):
            return
        if state.get("running"):
            future = runtime.monitoring.set_recording(device_id, True, background=True)
        else:
            caps = runtime.sessions.capability_snapshot(device_id)
            if not caps or caps.stale:
                raise DeviceError("没有已核验的采集通道", "acquisition_unavailable")
            policy = getattr(runtime, "auto_record_policies", {}).get(device_id)
            if policy:
                from lab_control.instruments.registry import DEVICE_DEFINITIONS

                make_request = DEVICE_DEFINITIONS[adapter].auto_record_plan
                if not make_request:
                    raise DeviceError("此型号缺少自动记录策略", "acquisition_unavailable")
                request = make_request(runtime, device_id, session, caps, policy)
            else:
                channels = tuple(caps.details.get("acquisition_channels", ()))
                if not channels:
                    raise DeviceError("没有已核验的采集通道", "acquisition_unavailable")
                request = AcquisitionRequest(
                    channels=channels, confirmed=True, allow_setup=False, prepare_session=True
                )
            timing = workspace_timing(
                runtime, device_id, "general", {"adapterId": adapter}, state, fallback=0.5
            )
            future = runtime.monitoring.start(
                device_id,
                (request,),
                **timing,
                recording=True,
                background=True,
            )
            # The pending ID follows only this auto-start, never a later manual run.
            runtime.monitoring.tasks[device_id].auto_record_id = automatic_task_id(
                session, runtime.monitoring.stop_revision(device_id)
            )
        if future is not None:
            future.add_done_callback(finished)
    except Exception as exc:
        failed(exc)
