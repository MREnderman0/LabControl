"""Environment reports and proposed repairs; no repair executor is exposed."""

from __future__ import annotations

import copy
import importlib.metadata
import json
import os
import platform
import shutil
import struct
import sys
import tempfile
import threading
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from lab_control.application.config import ConnectionConfig
from lab_control.deployment import network_evidence
from lab_control.deployment.catalog import (
    cache_directories,
    load_manifest,
    payload_status,
    required_components,
    serial_drivers,
)
from lab_control.deployment.preflight import export_report as export_report
from lab_control.deployment.preflight import project_metadata

STATES = {"ok", "missing", "incompatible", "unknown", "not_required", "error"}


def _version_tuple(value: Any) -> tuple[int, ...] | None:
    """Parse Windows package versions without adding a runtime dependency."""
    if value is None:
        return None
    text = str(value).strip().lstrip("vV")
    parts = text.split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    return tuple(numbers + [0] * max(0, 4 - len(numbers)))


def plan_repair(report: dict) -> dict:
    actions = []
    for item in report.get("items", []):
        if item.get("deferred") or item["state"] in {"ok", "not_required"} or not item.get("required", True):
            continue
        actions.append(
            {
                "id": item["id"],
                "title": item["title"],
                "reason": item["reason"],
                "action": item["action"],
                "affected": item["affected"],
                "payload": item.get("payload", {"state": "not_applicable"}),
                "requires_admin": item.get("requires_admin", False),
                "reboot": item.get("reboot", "no"),
                "state": "needs_verification" if item["state"] in {"unknown", "error"} else "proposed",
            }
        )
    return {
        "schema_version": 1,
        "kind": "repair_plan",
        "executed": False,
        "executor_available": False,
        "inspection_complete": report.get("state") == "complete" and report.get("inspection_complete", True),
        "notice": "自动修复待安装维护组件接入",
        "actions": actions,
    }


def _storage(root: Path) -> tuple[str, str]:
    # A temporary write is the only mutation performed by environment inspection.
    if not root.is_dir():
        return "missing", "数据目录不存在；请检查目录设置"
    free = shutil.disk_usage(root).free
    with tempfile.TemporaryFile(dir=root) as stream:
        probe = b"LabControl storage check"
        stream.write(probe)
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        if stream.read() != probe:
            raise OSError("目录读写校验失败")
    if free < 1024**3:
        return "unknown", f"数据目录可写；剩余 {free / 1024**3:.2f} GiB，请确认采集所需容量"
    return "ok", f"数据目录可写；剩余 {free / 1024**3:.1f} GiB"


def expected_versions() -> dict[str, str]:
    bundled = Path(__file__).with_name("release-manifest.json")
    lock = Path(__file__).resolve().parents[3] / "uv.lock"
    if bundled.is_file():
        packages = json.loads(bundled.read_text(encoding="utf-8"))["packages"]
    elif lock.is_file():
        packages = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    else:
        return {}
    return {item["name"].lower(): item["version"] for item in packages}


def _inspect_sdk_routes(component: dict, configs, *, details=None) -> tuple[str, str]:
    from lab_control.application.environment import SDK_LIBRARIES, dependency_diagnostics

    kinds = tuple(
        sorted({c.transport for c in configs if c.transport in component["transports"]} or {component["sdk"]})
    )
    checks = dependency_diagnostics(configs, sdk_kinds=kinds)["sdk"]
    states, evidence = [], []
    problems: set[str] = set()
    for kind in kinds:
        detail = checks[kind]
        states.append(detail["state"])
        for route in detail.get("routes", detail["libraries"]):
            if route["state"] != "loadable":
                problems.update(
                    c.adapter
                    for c in configs
                    if c.transport == kind and c.adapter and c.resource == route.get("resource")
                )
            mode = "自动查找" if route.get("automatic") else "指定路径"
            evidence.append(
                f"{route.get('resource', '')} {kind} {mode} "
                f"{route.get('path', SDK_LIBRARIES[kind][0])}：{route.get('error') or route['state']}"
            )
        if not detail.get("routes") and not detail["libraries"]:
            evidence.append(f"{kind} {SDK_LIBRARIES[kind][0]}：{detail['state']}")
    state = "incompatible" if "error" in states else "missing" if "missing" in states else "ok"
    if details is not None and problems:
        details["problem_models"] = sorted(problems)
    return state, "；".join(evidence)


def _network_routes(configs):
    from lab_control.domain.connections import network_host

    routes = []
    for config in configs:
        if config.transport == "mock":
            continue
        try:
            host = network_host(config.resource)
        except ValueError:
            host = ""
        if host and host not in {"localhost", "::1", "127.0.0.1"}:
            routes.append((host, config.source_address))
    return list(dict.fromkeys(routes))


def _network_status(network, routes):
    return network_evidence.network_status(network, routes)


def _inspect_storage(add, root, data_root):
    locations = [
        (
            "storage",
            "采集保存位置" if data_root is not None else "数据目录",
            data_root if data_root is not None else root,
        )
    ]
    if data_root is not None:
        locations.append(("inventory-storage", "库存与日志", root))
    for key, title, directory in locations:
        try:
            first_use = (
                key == "storage"
                and directory.absolute() == (root / "data").absolute()
                and not directory.exists()
            )
            state, reason = _storage(root if first_use else directory)
            if first_use:
                reason = "默认目录将在首次记录时创建，已检查上级目录。" + reason
        except OSError as exc:
            state, reason = "error", str(exc)
        action = (
            "请恢复盘符或更换采集保存位置，核对权限和可用空间"
            if key == "storage"
            else "核对运行目录的权限和可用空间"
        )
        add(key, title, state, f"{directory}：{reason}", action, path=str(directory))


def _selected_observations(entries, cancel, *, resolve_gpib=False, resolve_serial=False):
    from lab_control.deployment.windows import inspect_vc_runtime, inspect_windows

    sections = {"products", "drivers"} if resolve_gpib else set()
    if resolve_serial:
        sections.add("drivers")
    for component in entries:
        kind = component["detection"]["kind"]
        if kind == "registry":
            sections.add("vc_runtime")
        if kind == "windows_product":
            sections.add("products")
        if kind == "serial_driver" or component["id"] in {"ni-4882", "keysight-iolibs"}:
            sections.add("drivers")
        if kind == "dhcp_service":
            sections.add("services")
    if sections == {"vc_runtime"}:
        return inspect_vc_runtime()
    return inspect_windows(cancel, sections=sections) if sections else {}


def _inspect_platform(add):
    supported = (
        sys.platform == "win32"
        and struct.calcsize("P") == 8
        and platform.machine().lower() in {"amd64", "x86_64"}
    )
    if sys.platform == "win32":
        supported = (
            supported and sys.getwindowsversion().build >= 17763 and sys.getwindowsversion().product_type == 1
        )
    add(
        "platform",
        "操作系统与架构",
        "ok" if supported else "incompatible",
        platform.platform(),
        "使用已验证的 Windows 10/11 x64 安装包",
    )


def _inspect_python(add, manifest, cancel):
    add(**project_metadata())
    if cancel.is_set():
        return
    try:
        expected = expected_versions()
    except (OSError, ValueError, KeyError) as exc:
        expected = {}
        add("versions", "发行版本清单", "error", str(exc), "使用同版本安装包修复版本清单")
    for name, module in {**manifest["python_roots"], **manifest.get("python_transitive_roots", {})}.items():
        if cancel.is_set():
            return
        try:
            version = importlib.metadata.version(name)
            importlib.import_module(module)
            wanted = expected.get(name.lower())
            state = "ok" if version == wanted else "incompatible" if wanted else "unknown"
            add(
                "python:" + name,
                name,
                state,
                f"检测版本 {version}；发行要求 {wanted or '待核实'}",
                "使用同版本离线安装包修复应用运行库",
            )
        except importlib.metadata.PackageNotFoundError as exc:
            add(
                "python:" + name,
                name,
                "missing",
                f"运行包或版本元数据缺失：{exc}",
                "使用同版本离线安装包修复应用运行库",
            )
        except Exception as exc:
            add(
                "python:" + name,
                name,
                "error",
                f"导入 {module} 失败：{exc}",
                "使用同版本离线安装包修复应用运行库",
            )
    try:
        from PySide6.QtGui import QImageReader

        from lab_control.app import ICON_PATH, load_stylesheet
        from lab_control.instruments.devices.catalog import load_definitions

        if QImageReader(str(ICON_PATH)).read().isNull():
            raise ValueError("无法解码应用图标：" + str(ICON_PATH))
        if not load_definitions():
            raise ValueError("无法读取仪器型号注册")

        if not load_stylesheet().strip():
            raise ValueError("主题文件为空")
        add("resources", "应用资源", "ok", "主题、图标和型号注册可读取", "使用同版本离线安装包修复应用文件")
    except Exception as exc:
        add("resources", "应用资源", "error", str(exc), "使用同版本离线安装包修复应用文件")


def _inspect_network(add, report, windows, cancel, routes, dhcp):
    try:
        from lab_control.application.network_setup import inspect_network

        network = inspect_network(cancel)
        report["observations"]["network"] = network
        network_evidence.inspect_evidence(add, network, windows, routes, dhcp)
    except InterruptedError:
        cancel.set()
        return
    except Exception as exc:
        add("network", "实验网络", "unknown", str(exc), "重试检查；核对当前实验网卡", requires_admin=True)
        add("firewall", "防火墙", "unknown", "未取得网络配置，无法核实规则范围", "重试完整诊断")


def _inspect_vc(component, windows):
    vc = windows.get("vc_runtime") or {}
    if vc.get("Installed") == 1:
        actual = _version_tuple(vc.get("Version"))
        minimum = _version_tuple(component.get("version") or component["detection"].get("minimum_version"))
        if actual and minimum:
            state = "ok" if actual >= minimum else "incompatible"
            comparator = "不低于" if state == "ok" else "低于"
            reason = f"检测到 VC++ {vc.get('Version')}；要求版本 {component.get('version')}，已安装版本{comparator}要求"
        else:
            state, reason = "unknown", f"检测到 VC++ {vc.get('Version')}；版本格式或目标约束待核实"
    elif vc:
        state, reason = "missing", vc.get("vc_runtime_error", "未检测到已安装的 VC++ x64 运行库")
    else:
        state, reason = "unknown", windows.get("vc_runtime_error", "无法核实 VC++ 运行库")
    return state, reason


def inspect_environment(
    root: Path,
    configs: tuple[ConnectionConfig, ...] = (),
    *,
    lan: bool = False,
    dhcp: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[dict], None] | None = None,
    caches: tuple[Path, ...] | None = None,
    selected_components: tuple[str, ...] = (),
    data_root: Path | None = None,
    scope: str = "full",
) -> dict:
    """Inspect the whole workstation, required startup evidence, or specific components."""
    from lab_control.deployment.materials import component_closure
    from lab_control.deployment.windows import inspect_vc_runtime, inspect_windows

    if scope not in {"full", "quick", "selected"}:
        raise ValueError("Unknown inspection scope: " + scope)
    cancel = cancel or threading.Event()
    selected = scope == "selected"
    quick = scope == "quick"
    report: dict[str, Any] = {
        "schema_version": 1,
        "kind": "environment_inspection",
        "state": "running",
        "scope": scope,
        "selected_components": list(selected_components),
        "inspection_complete": False,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "root": str(root),
        "data_root": str(data_root or root),
        "hardware_accessed": False,
        "settings_changed": False,
        "executor_available": False,
        "items": [],
        "observations": {},
    }

    def add(key, title, state, reason, action, affected=(), **extra):
        assert state in STATES
        report["items"].append(
            {
                "id": key,
                "title": title,
                "state": state,
                "reason": reason,
                "action": action,
                "affected": list(affected),
                "checked_at": datetime.now(timezone.utc).isoformat(),
                **extra,
            }
        )
        if progress:
            progress(copy.deepcopy(report))

    def finish(error=""):
        if not error:
            error = next(
                (
                    row["reason"]
                    for row in report["items"]
                    if row["state"] == "error" and row.get("required", True)
                ),
                "",
            )
        if cancel.is_set():
            report["state"] = "cancelled"
        elif error:
            report.update(state="error", error=error)
        else:
            report.update(state="complete", inspection_complete=True)
        report["repair_plan"] = plan_repair(report)
        return report

    if cancel.is_set():
        return finish()
    if not selected:
        _inspect_platform(add)
    if cancel.is_set():
        return finish()
    try:
        manifest = load_manifest()
        catalog = {c["id"]: c for c in manifest["components"]}
        groups = {key: c["members"] for key, c in catalog.items() if c.get("members")}
        component_routes: dict[str, list[ConnectionConfig]] = {}
        if not selected or configs:
            needed = required_components(
                configs, lan=lan, dhcp=dhcp, manifest=manifest, routes=component_routes
            )
        else:
            needed = set()
        # Interface families express alternatives, never an instruction to install
        # every driver. An explicit member limits this recheck to that choice.
        families = set(selected_components).intersection(groups)
        concrete = set(selected_components) - families
        infer = {key for key in families if not concrete.intersection(groups[key])}
        if "serial-interface" in infer:
            for config in component_routes.get("serial-interface", ()):
                matches = serial_drivers(config, catalog)
                if len(matches) == 1:
                    concrete.add(matches[0])
        resolve_serial = "serial-interface" in infer and any(
            not c.usb_instance_id for c in component_routes.get("serial-interface", ())
        )
        resolve_gpib = "gpib-interface" in infer and any(
            c.transport != "mock" and c.usb_instance_id and c.resource.upper().startswith("GPIB")
            for c in configs
        )
        requested = families | {c["id"] for c in component_closure(concrete, manifest)}
        needed.update(requested)
        if selected:
            if not requested:
                raise ValueError("请指定需要检查的组件")
            include = requested | {
                key for key, members in groups.items() if key in needed and requested.intersection(members)
            }
        else:
            include = needed if quick else set(catalog)
            add("manifest", "组件台账", "ok", "组件清单已加载", "使用同版本离线安装包修复程序文件")
        entries = [c for key, c in catalog.items() if key in include]
        definitions = {}
        if not selected or configs or any(c["scope"] == "model" for c in entries):
            from lab_control.instruments.devices.catalog import load_definitions

            definitions = load_definitions()
    except Exception as exc:
        add("manifest", "组件台账", "error", str(exc), "使用同版本离线安装包修复程序文件")
        return finish(str(exc) or "组件清单加载失败")

    if scope == "full" and not cancel.is_set():
        _inspect_python(add, manifest, cancel)
    if not selected and not cancel.is_set():
        _inspect_storage(add, root, data_root)
    if cancel.is_set():
        return finish()
    windows = {}
    try:
        if quick:
            windows = inspect_vc_runtime()
        elif selected:
            windows = _selected_observations(
                entries, cancel, resolve_gpib=resolve_gpib, resolve_serial=resolve_serial
            )
        else:
            windows = inspect_windows(cancel)
        report["observations"]["windows"] = windows
    except InterruptedError:
        return finish("Windows 检查中断")
    except Exception as exc:
        add("windows", "Windows 组件检查", "error", str(exc), "重试检查并导出报告", requires_admin=False)
    if cancel.is_set():
        return finish()
    if "serial-interface" in include and not quick:
        from lab_control.deployment.windows import serial_driver_for

        detected = set()
        for config in component_routes.get("serial-interface", ()):
            if config.usb_instance_id:
                continue
            driver = serial_driver_for(config, windows, catalog)
            if driver in groups["serial-interface"]:
                detected.add(driver)
                assigned_serial = component_routes.setdefault(driver, [])
                if config not in assigned_serial:
                    assigned_serial.append(config)
        needed.update(detected)
        if selected and resolve_serial:
            entries.extend(catalog[key] for key in sorted(detected - include))
    if "gpib-interface" in include and not quick:
        from lab_control.deployment.windows import gpib_driver_for

        bound = set()
        for config in component_routes.get("gpib-interface", ()):
            driver = gpib_driver_for(config, windows)
            if driver in groups["gpib-interface"]:
                bound.add(driver)
                component_routes.setdefault(driver, []).append(config)
        needed.update(bound)
        if selected and resolve_gpib:
            entries.extend(catalog[key] for key in sorted(bound - include))
    routes = [] if selected else _network_routes(configs)
    if not selected and (lan or dhcp or routes):
        if quick:
            add("network", "实验网络", "unknown", "快速检查未采集网络状态", "运行完整环境检查", deferred=True)
        else:
            _inspect_network(add, report, windows, cancel, routes, dhcp)
    elif not selected and not quick:
        add(
            "network",
            "实验网络 / DHCP / 防火墙",
            "not_required",
            "当前连接未启用实验网络",
            "按实际设备路线启用",
        )

    from lab_control.deployment.file_components import inspect_files_usb
    from lab_control.deployment.windows import (
        inspect_dhcp,
        inspect_interface_group,
        inspect_product,
        inspect_serial,
    )

    folders = (caches if caches is not None else cache_directories()) if scope == "full" else ()
    items: dict[str, dict] = {}
    for component in sorted(entries, key=lambda c: bool(c.get("members"))):
        if cancel.is_set():
            return finish()
        key = component["id"]
        kind = component["detection"]["kind"]
        assigned = component_routes.get(key, [])
        details: dict[str, Any] = {}
        aliases = {group for group, members in groups.items() if key in members}
        applicable = {
            d.adapter_id
            for d in definitions.values()
            if aliases.union({key}).intersection(d.deployment_components)
        }
        applicable.update(component["adapters"])
        if kind == "model_runtime":
            applicable.add(component["detection"]["adapter"])
        affected = sorted(applicable)
        state, reason = "unknown", "缺少可核验的安装信息"
        deferred = quick and key != "msvc-runtime"
        if deferred:
            reason = "快速检查未加载厂商库或枚举设备，请运行完整环境检查"
        elif key == "msvc-runtime":
            state, reason = _inspect_vc(component, windows)
        else:
            try:
                if kind == "interface_group":
                    state, reason = inspect_interface_group(
                        component, items, windows, assigned, catalog, details=details
                    )
                    if details.get("partial_group") and not details.get("observations"):
                        deferred = True
                elif kind == "model_runtime":
                    model = definitions.get(component["detection"]["adapter"])
                    if model and model.inspect_component:
                        state, reason = model.inspect_component(component)
                    else:
                        reason = "缺少已登记型号的运行库检测入口"
                elif kind == "files_usb":
                    local_configs = tuple(
                        c
                        for c in configs
                        if c.adapter in applicable and c.transport in component["transports"]
                    )
                    resolver = next(
                        (
                            definitions[a].component_executable
                            for a in applicable
                            if a in definitions and definitions[a].component_executable
                        ),
                        None,
                    )
                    state, reason = inspect_files_usb(
                        component["detection"], local_configs, resolve_executable=resolver
                    )
                elif kind == "serial_driver":
                    state, reason = inspect_serial(component, windows, assigned, details=details)
                elif kind == "windows_product":
                    state, reason = inspect_product(component, windows)
                elif kind == "dhcp_service":
                    state, reason = inspect_dhcp(component, windows)
                elif kind == "sdk":
                    state, reason = _inspect_sdk_routes(component, configs, details=details)
            except Exception as exc:
                state, reason = "error", str(exc)
        if key in groups:
            payload = {"state": "not_applicable"}
        elif scope == "full":
            payload = payload_status(component, folders, cancel)
        else:
            payload = {"state": "not_checked"}
        if cancel.is_set():
            return finish()
        action = component.get("manual_steps") or "在组件准备页勾选实际使用的驱动，安装后重新检查"
        requires_admin = component["installation"]["requires_admin"]
        reboot = component["installation"]["reboot"]
        if key == "msvc-runtime" and state == "ok":
            action = "已安装不低于要求版本；跳过安装并禁止降级"
        elif key == "msvc-runtime" and state == "incompatible":
            action = (
                "扫描和自动连接会照常调度。可在“准备设备组件”中选择 VC++ 并准备更新包。"
                "请在维护时退出程序，由管理员使用已核验的 "
                f"VC++ x64 {component['version']} 或更高版本更新共享运行库，然后重新检查。"
            )
            requires_admin = False
            reboot = "no"
        details.setdefault("registered_models", sorted({c.adapter for c in assigned if c.adapter}))
        details.setdefault(
            "problem_models",
            details["registered_models"] if state not in {"ok", "not_required"} and not deferred else [],
        )
        add(
            key,
            component["name"],
            state,
            reason,
            action,
            affected,
            required=key in needed,
            deferred=deferred,
            scope=component["scope"],
            **details,
            payload=payload,
            requires_admin=requires_admin,
            reboot=reboot,
        )
        items[key] = report["items"][-1]
    return finish()
