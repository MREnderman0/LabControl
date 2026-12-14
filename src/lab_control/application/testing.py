"""Explicit hardware acceptance helpers, also runnable with the isolated simulation runtime."""

from typing import Any

from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.instruments import AcquisitionRequest, DeviceError, ValidationError, utc_now
from lab_control.instruments.registry import DEVICE_DEFINITIONS


def connect_test_target(app, device_id, config, *, capture=None, write=False):
    """Only an explicit capture may prepare the model's acquisition mode."""
    definition = DEVICE_DEFINITIONS.get(config.adapter)
    readonly = capture is None and not write
    if capture is not None:
        capture.validate()
        if (
            app.hardware
            and definition
            and definition.acquisition_requires_confirmation
            and not capture.confirmed
        ):
            raise DeviceError("此型号采集前需要 --confirm", "confirmation_required")
    if readonly and definition and definition.discovery_enumeration_only:
        raise DeviceError("此型号识别前必须切换远程控制，无法纯只读连接", "readonly_unavailable")
    # A preview/check must neither auto-record nor send a panel-release command.
    opened = app.connect(device_id, configure_acquisition=capture is not None, allow_auto_record=False)
    with app.sessions.lock:
        app.sessions.sessions[device_id].cleanup_only = readonly
    return opened.result()


def scan_stress(
    app: ApplicationRuntime,
    resources: list[str],
    repeats: int = 3,
    capture_resource: str = "",
    request: AcquisitionRequest | None = None,
) -> dict[str, Any]:
    if not resources or len(set(resources)) != len(resources) or not 1 <= repeats <= 100:
        raise ValidationError("Choose unique resources and 1..100 scan repetitions")
    selected = [config for config in app.configurations if config.resource in resources]
    if len(selected) != len(resources) or (capture_resource and capture_resource not in resources):
        raise ValidationError("Every selected/capture resource must match one configuration")
    report: dict[str, Any] = {
        "timestamp": utc_now(),
        "connections": {},
        "scans": [],
        "hardware_accepted": False,
    }
    ids = {}
    for config in selected:
        device_id = app.add(config)
        ids[config.resource] = device_id
        try:
            identity = connect_test_target(
                app, device_id, config, capture=request if config.resource == capture_resource else None
            )
            report["connections"][config.resource] = {"identity": identity, "state": "connected"}
        except Exception as exc:
            report["connections"][config.resource] = {"state": "failed", "error": str(exc)}
    report["before"] = app.sessions.snapshots()
    stream = None
    capture_id = ids.get(capture_resource, "")
    try:
        if capture_id:
            if request is None:
                raise ValidationError("Supply a capture request")
            stream = app.sessions.start_acquisition(capture_id, request, interval=0.01)
        for _ in range(repeats):
            report["scans"].append(app.discovery.scan().result())
    except Exception as exc:
        report["error"] = str(exc)
    finally:
        if stream:
            app.sessions.stop_acquisition(capture_id)
            try:
                report["capture_paths"] = stream.result()
            except Exception as exc:
                report["capture_error"] = str(exc)
    report["after"] = app.sessions.snapshots()
    report["sessions_unchanged"] = {s["stableDeviceId"]: s["sessionId"] for s in report["before"]} == {
        s["stableDeviceId"]: s["sessionId"] for s in report["after"]
    }
    report["software_checks_passed"] = (
        report["sessions_unchanged"]
        and not report.get("error")
        and not report.get("capture_error")
        and (not capture_resource or bool(report.get("capture_paths")))
        and len(report["scans"]) == repeats
        and all(scan["state"] == "complete" for scan in report["scans"])
        and all(c["state"] == "connected" for c in report["connections"].values())
    )
    return report
