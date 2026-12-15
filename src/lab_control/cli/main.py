from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from lab_control.domain.workspace import GENERAL, WORKSPACE_MODES


def ApplicationRuntime(*args, **kwargs):
    """Keep the CLI runtime factory lazy so diagnostics can start without device dependencies."""
    from lab_control.application.runtime import ApplicationRuntime as Runtime

    return Runtime(*args, **kwargs)


def output(value: Any) -> None:
    from lab_control.domain.instruments import jsonable

    print(json.dumps(jsonable(value), ensure_ascii=False, indent=2, allow_nan=False))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description=(
            "Checks and set previews skip acquisition setup, automatic recording and control release. "
            "Explicit capture can configure acquisition mode. Capture and authorized writes may release "
            "control on exit."
        )
    )
    root.add_argument("--config", type=Path, help="UTF-8 TOML configuration")
    root.add_argument("--resource", help="Exact resource; always select explicitly for hardware tests")
    root.add_argument("--adapter", help="Exact registered model adapter ID")
    root.add_argument("--transport", default="visa")
    root.add_argument("--home", type=Path)
    root.add_argument(
        "--mock", action="store_true", help="Isolated simulation; never opens physical transports"
    )
    sub = root.add_subparsers(dest="action", required=True)
    analysis = sub.add_parser("export-analysis", help="Offline Excel/Origin export; no instrument access")
    analysis.add_argument("source", type=Path, help="Existing recording or snapshot directory")
    analysis.add_argument("--output", type=Path, required=True, help="Separate new output directory")
    environment = sub.add_parser("environment", help="Inspect environment without instrument access")
    environment.add_argument("--report", type=Path)
    environment.add_argument("--repair-plan", action="store_true")
    environment.add_argument("--config-only", action="store_true", help="Exclude saved inventory devices")
    environment.add_argument("--data-root", type=Path, help="Check a recording directory without saving it")
    components = sub.add_parser("components", help="Explicit component download/verification; never install")
    components.add_argument("component_action", choices=("list", "prepare", "verify"))
    components.add_argument("--component", action="append", default=[])
    components.add_argument("--model", action="append", default=[], help="Registered model adapter ID")
    components.add_argument("--common", action="store_true", help="Include common driver and tool materials")
    components.add_argument("--cache", type=Path)
    components.add_argument("--offline", action="store_true")
    components.add_argument("--report", type=Path)
    network = sub.add_parser("network", help="Read-only per-computer Ethernet/DHCP deployment planning")
    network.add_argument("network_action", choices=("inspect", "plan", "validate"))
    network.add_argument("--interface", default="")
    network.add_argument("--server-address", default="")
    network.add_argument("--pool-start", default="")
    network.add_argument("--pool-size", type=int, default=100)
    network.add_argument("--lease-minutes", type=int, default=1440)
    network.add_argument("--exclude", action="append", default=[])
    network.add_argument("--plan-file", type=Path, help="New plan destination or existing plan to validate")
    for name in (
        "doctor",
        "scan",
        "models",
        "identity",
        "capabilities",
        "refresh-capabilities",
        "status",
        "test",
    ):
        sub.add_parser(name)
    stress = sub.add_parser("scan-stress", help="Explicit multi-device scan/session preservation report")
    stress.add_argument("--resources", nargs="+", required=True)
    stress.add_argument("--repeats", type=int, default=3)
    stress.add_argument("--capture-resource", default="")
    stress.add_argument("--kind", default="waveform")
    stress.add_argument("--points", type=int, default=1000)
    stress.add_argument("--initiate", action="store_true")
    stress.add_argument("--confirm", action="store_true")
    readonly = sub.add_parser(
        "verify-readonly", help="Run the selected model's documented read-only acceptance"
    )
    readonly.add_argument("--folder", type=Path, required=True)
    readonly.add_argument("--duration", type=float, default=60)
    readonly.add_argument("--input-condition", default="未核对")
    apply = sub.add_parser("set")
    apply.add_argument("operation")
    apply.add_argument("--parameters", type=Path, required=True, help="UTF-8 JSON file of typed parameters")
    apply.add_argument("--channel", type=int, default=1)
    apply.add_argument("--write", action="store_true", help="Authorize the displayed configuration change")
    apply.add_argument("--confirm", action="store_true", help="Additional confirmation for outputs/triggers")
    for name in ("acquire", "stream"):
        capture = sub.add_parser(name)
        capture.add_argument("--kind", default="scalar")
        capture.add_argument("--quantity", default="")
        capture.add_argument("--channels", default="1")
        capture.add_argument("--points", type=int, default=1000)
        capture.add_argument("--initiate", action="store_true")
        capture.add_argument("--confirm", action="store_true")
        capture.add_argument("--mode", choices=WORKSPACE_MODES, default=GENERAL)
        if name == "stream":
            capture.add_argument("--count", type=int, default=10)
            capture.add_argument("--interval", type=float, default=0.5)
    return root


def _environment(args) -> int:
    from lab_control.deployment.preflight import check_core, export_report, failure_report

    failures = check_core()
    if failures:
        report = failure_report(failures)
    else:
        try:
            from lab_control.deployment.environment import inspect_environment, plan_repair
            from lab_control.deployment.inspection_scope import apply_scope, cli_scope
            from lab_control.discovery.lan import load_lan_settings
            from lab_control.storage.runtime import runtime_home

            home = args.home or runtime_home()
            configs, data_root, sources = cli_scope(
                home, args.config, config_only=args.config_only, data_root=args.data_root
            )
            report = inspect_environment(
                home, configs, lan=load_lan_settings(home).enabled, data_root=data_root, scope="full"
            )
            apply_scope(report, sources)
            report["repair_plan"] = plan_repair(report)
        except Exception as exc:
            report = failure_report([], error=f"{type(exc).__name__}: {exc}")
    if args.report:
        try:
            export_report(report, args.report)
        except OSError as exc:
            report["export_error"] = str(exc)
    if sys.stdout is not None:
        value = report["repair_plan"] if args.repair_plan and not report.get("export_error") else report
        print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if report.get("state") == "complete" and not report.get("export_error") else 2


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.action == "environment":
        return _environment(args)

    from lab_control.application.config import ConnectionConfig, load_config
    from lab_control.domain.instruments import DeviceError

    if args.action == "models":
        from lab_control.instruments.registry import PENDING, PROFILES, SDK_ADAPTERS

        output(
            {
                "models": {
                    key: {"models": p.models, "category": p.category, "operations": tuple(p.commands)}
                    for key, p in PROFILES.items()
                },
                "sdk": SDK_ADAPTERS,
                "pending": PENDING,
            }
        )
        return 0
    try:
        if args.action == "components":
            from lab_control.deployment.environment import export_report
            from lab_control.deployment.materials import components_cli

            report = components_cli(args)
            if args.report:
                export_report(report, args.report)
            output(report)
            return 0 if report.get("passed", True) else 2
        if args.action == "export-analysis":
            from lab_control.storage.analysis import export_analysis

            output({"folder": str(export_analysis(args.source, args.output))})
            return 0
        if args.action == "network":
            from lab_control.application.network_setup import inspect_network, plan_dhcp, validate_plan

            snapshot = inspect_network()
            if args.network_action == "inspect":
                output(snapshot)
            elif args.network_action == "validate":
                if not args.plan_file:
                    raise ValueError("Specify --plan-file for validation")
                plan = json.loads(args.plan_file.read_text(encoding="utf-8-sig"))
                validate_plan(plan, snapshot)
                output({"plan_matches_this_computer": True, "network_changed": False})
            else:
                plan = plan_dhcp(
                    snapshot,
                    args.interface,
                    server_address=args.server_address,
                    pool_start=args.pool_start,
                    pool_size=args.pool_size,
                    lease_minutes=args.lease_minutes,
                    exclusions=tuple(args.exclude),
                )
                if args.plan_file:
                    with args.plan_file.open("x", encoding="utf-8") as stream:
                        json.dump(plan, stream, ensure_ascii=False, indent=2)
                output(plan)
            return 0
        configs = load_config(args.config) if args.config else ()
        if args.resource and args.adapter:
            if not any(config.resource == args.resource for config in configs):
                configs += (
                    ConnectionConfig(args.resource, args.adapter, "mock" if args.mock else args.transport),
                )
        if args.mock:
            from dataclasses import replace

            configs = tuple(replace(config, transport="mock") for config in configs)
        if args.action == "verify-readonly":
            from lab_control.instruments.registry import DEVICE_DEFINITIONS

            if args.mock or not args.resource or not args.adapter:
                raise ValueError("Specify one explicit real --resource and --adapter")
            selected = [c for c in configs if c.resource == args.resource and c.adapter == args.adapter]
            definition = DEVICE_DEFINITIONS.get(args.adapter)
            if len(selected) != 1 or definition is None or definition.readonly_check is None:
                raise ValueError("The selected model has no registered read-only acceptance entry")
            if not 1 <= args.duration <= 3600:
                raise ValueError("Read-only duration must be 1..3600 seconds")
            report = definition.readonly_check(
                selected[0],
                args.folder,
                duration=args.duration,
                root=args.home,
                input_condition=args.input_condition,
            )
            output(report)
            return 0 if report.get("checks_passed") else 1
        app = ApplicationRuntime(configs, root=args.home, hardware=not args.mock)
        return _run_runtime(app, args, configs)
    except (DeviceError, ValueError, OSError, KeyError) as exc:
        output(_failure(args, exc))
        return 2
    except KeyboardInterrupt:
        return 130


def _failure(args, exc):
    from lab_control.domain.instruments import utc_now

    return {
        "error": str(exc),
        "code": getattr(exc, "code", "invalid_input"),
        "resource": args.resource,
        "action": args.action,
        "timestamp": utc_now(),
        "hardware_accepted": False,
    }


def _run_runtime(app, args, configs):
    """Publish one response and one report after every cleanup attempt."""
    from lab_control.domain.instruments import DeviceError

    report: dict[str, Any] = {}
    status = 0
    cleanup: list[str] = []
    try:
        try:
            response, status = _execute(app, args, configs, report)
        except (DeviceError, ValueError, OSError, KeyError) as exc:
            response = _failure(args, exc)
            if "preview" in report:
                response["preview"] = report["preview"]
            if "recording_status" in report:
                response.update(report)
                response.update(_failure(args, exc))
            if args.action in {"test", "set", "acquire", "stream", "scan-stress"}:
                report.update(response)
            cleanup.extend(getattr(exc, "__notes__", ()))
            status = 2
    finally:
        try:
            app.close()
        except Exception as exc:
            cleanup.extend([str(exc), *getattr(exc, "__notes__", ())])
    if cleanup:
        if status == 0:
            response = {"code": "cleanup_failed", "error": "设备清理失败，请核实设备最终状态"}
        response.update(cleanup_errors=cleanup, device_final_state="unknown")
        report.update(response, action=args.action, resource=args.resource, hardware_accepted=False)
        status = 2
    if report:
        response["report"] = str(app.repository.report(report))
    output(response)
    return status


def _execute(app, args, configs, report):
    from lab_control.application.testing import connect_test_target, scan_stress
    from lab_control.domain.instruments import (
        AcquisitionRequest,
        DeviceCommand,
        DeviceError,
        jsonable,
        utc_now,
    )

    if args.action == "doctor":
        return app.diagnostics(), 0
    if args.action == "scan":
        return {"scan": app.discovery.scan().result(), "devices": app.inventory.all()}, 0
    if args.action == "scan-stress":
        report.update(
            scan_stress(
                app,
                args.resources,
                args.repeats,
                args.capture_resource,
                AcquisitionRequest(
                    args.kind, points=args.points, initiate=args.initiate, confirmed=args.confirm
                ),
            )
        )
        passed = report["software_checks_passed"]
        return {"checks_passed": passed}, 0 if passed else 2
    if not args.resource:
        raise DeviceError(
            "Specify --resource explicitly; a single configured device is not auto-selected",
            "device_required",
        )
    selected = [config for config in configs if config.resource == args.resource]
    if len(selected) != 1:
        raise DeviceError("Select one unique resource from --config or supply --adapter", "device_required")
    if args.action in {"test", "status"}:
        from lab_control.instruments.registry import PROFILES

        profile = PROFILES.get(selected[0].adapter)
        # A channel selector such as INST:NSEL is an instrument write even when
        # the following operation is a query. It belongs to explicit monitoring.
        if profile and any(profile.commands[key].select for key in profile.status):
            raise DeviceError(
                "读取完整状态需要切换仪器所选通道，纯只读检查已跳过。可单独查询身份或明确启动监测。",
                "readonly_unavailable",
            )
    device_id = app.add(selected[0])
    sessions = app.sessions
    request = None
    if args.action in {"acquire", "stream"}:
        request = AcquisitionRequest(
            args.kind,
            tuple(int(c) for c in args.channels.split(",")),
            args.points,
            args.quantity,
            args.initiate,
            args.confirm,
        )
        if args.action == "stream":
            from lab_control.application.acquisition_pipeline import validate_cadence

            validate_cadence(args.interval, None, minimum=0.01)
            if args.count < 1:
                raise ValueError("Choose a positive frame count")
    write = args.action == "set" and args.write
    identity = connect_test_target(app, device_id, selected[0], capture=request, write=write)
    if args.action == "identity":
        return jsonable(identity), 0
    if args.action in {"capabilities", "status", "refresh-capabilities"}:
        return jsonable(sessions.submit(device_id, args.action.replace("-", "_")).result()), 0

    report.update(
        timestamp=utc_now(),
        identity=identity,
        resource=args.resource,
        hardware_accepted=False,
        acquisition_setup_allowed=request is not None,
        auto_record_allowed=False,
        release_control_allowed=write or request is not None,
    )
    if args.action == "set":
        parameters = json.loads(args.parameters.read_text(encoding="utf-8-sig"))
        preview = {
            "target": identity,
            "resource": args.resource,
            "operation": args.operation,
            "channel": args.channel,
            "parameters": parameters,
        }
        report.update(preview=preview, command=args.operation, parameters=parameters)
        if not args.write:
            raise DeviceError("Preview only: add --write to authorize this change", "confirmation_required")
        result = sessions.submit(
            device_id, "apply", DeviceCommand(args.operation, parameters, args.channel, args.confirm)
        ).result()
        report["result"] = result
        return {"preview": preview, "result": result}, 0 if result.outcome == "success" else 2
    if request is not None:
        report["request"] = request
        if args.action == "stream":
            with sessions.lock:
                future = sessions.start_acquisition(
                    device_id, request, interval=args.interval, count=args.count, mode=args.mode
                )
                recorder = sessions.sessions[device_id].direct_recording
            try:
                paths = future.result()
            finally:
                state = recorder.snapshot()
                report.update(state, paths=recorder.outcome().paths)
            report["paths"] = paths
            return {"paths": paths, **state}, 0 if state["complete"] else 2
        context = app.repository.new_save_context(
            args.mode, "single_frame", device_id=device_id, identity=identity
        )
        batch = sessions.submit(device_id, "acquire", request).result()
        path = app.repository.export(batch, args.mode, context=context)
        quality = [m.quality for m in batch.measurements]
        report.update(data_path=str(path), quality=quality)
        return {"path": str(path), "timestamp": batch.timestamp, "quality": quality}, (
            0 if all(q in {"good", "simulated"} for q in quality) else 2
        )
    report.update(
        capabilities=sessions.submit(device_id, "capabilities").result(),
        capability_snapshot=sessions.capability_snapshot(device_id),
        status=sessions.submit(device_id, "status").result(),
        test_scope="identity/capabilities/status only, acquisition setup and automatic recording disabled",
    )
    return {}, 0


if __name__ == "__main__":
    sys.exit(main())
