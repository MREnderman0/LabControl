"""Bounded, read-only Windows observations; never install, scan or reconfigure."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from lab_control.deployment.network_evidence import FIREWALL_QUERY


def powershell(script: str, *, cancel=None, timeout: float = 20, target: Path | None = None) -> dict:
    if sys.platform != "win32":
        raise OSError("Windows inspection is unavailable on this platform")
    prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $ErrorActionPreference='Stop'; "
    environment = dict(os.environ)
    if target is not None:
        environment["LABCONTROL_SIGNATURE_TARGET"] = str(target.resolve())
    windows = Path(environment.get("WINDIR", r"C:\Windows"))
    # A PowerShell 7 parent can leak incompatible Core modules into Windows PowerShell 5.1.
    environment["PSModulePath"] = os.pathsep.join(
        map(
            str,
            (
                windows / "System32/WindowsPowerShell/v1.0/Modules",
                Path(environment.get("ProgramFiles", r"C:\Program Files")) / "WindowsPowerShell/Modules",
            ),
        )
    )
    process = subprocess.Popen(
        [
            str(windows / "System32/WindowsPowerShell/v1.0/powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            prefix + script,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8-sig",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=environment,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel and cancel.is_set():
                raise InterruptedError("检查已取消")
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows inspection timed out")
            try:
                stdout, stderr = process.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise OSError(stderr.strip() or f"Windows inspection exited {process.returncode}")
        return json.loads(stdout)
    finally:
        if process.poll() is None:
            process.terminate()  # Only this inspection's own child, never a vendor process.
            process.communicate()


def signature_status(path: Path) -> dict:
    try:
        return powershell(
            "$s=Get-AuthenticodeSignature -LiteralPath $env:LABCONTROL_SIGNATURE_TARGET; "
            "@{status=$s.Status.ToString();subject=$s.SignerCertificate.Subject}|ConvertTo-Json -Compress",
            target=path,
        )
    except (OSError, ValueError, TimeoutError) as exc:
        return {"status": "unknown", "error": str(exc)}


_QUERIES = {
    "drivers": r"""
try {
    $problems=@{}
    $ports=@{}
    Get-CimInstance Win32_PnPEntity -Filter "Present=True" -Property DeviceID,ConfigManagerErrorCode,PNPClass |
        ForEach-Object {
            $problems[$_.DeviceID]=$_.ConfigManagerErrorCode
            if ($_.PNPClass -eq 'Ports') {
                $key='HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Enum\'+$_.DeviceID+'\Device Parameters'
                try { $ports[$_.DeviceID]=[Microsoft.Win32.Registry]::GetValue($key,'PortName',$null) }
                catch { $ports[$_.DeviceID]=$null }
            }
        }
    $result.drivers=@(Get-CimInstance Win32_PnPSignedDriver | Where-Object {
    $_.DeviceClass -in @('PORTS','USB','GPIB','INSTRUMENT') -or
    $_.Manufacturer -match 'FTDI|Pico|Thorlabs|Keithley|National Instruments|Agilent|Keysight'
} | Select-Object DeviceName,DeviceID,HardwareID,Manufacturer,DriverVersion,InfName,IsSigned,
    @{Name='PortName';Expression={$ports[$_.DeviceID]}},
    @{Name='ConfigManagerErrorCode';Expression={$problems[$_.DeviceID]}}) }
catch { $result.drivers_error=$_.Exception.Message }
""",
    "services": r"""
try { $result.services=@(Get-CimInstance Win32_Service | Where-Object {
    $_.Name -match 'tftpd|tserve|labcontrol' -or $_.DisplayName -match 'tftpd|tserve|labcontrol'
} | ForEach-Object {
    $path=[Environment]::ExpandEnvironmentVariables($_.PathName)
    $version=$null; $binary=$null
    if ($path -match '^\s*"?(.+?\.exe)"?(?:\s|$)') {
        $binary=$Matches[1]
        if (Test-Path -LiteralPath $binary -PathType Leaf) {
            $version=(Get-Item -LiteralPath $binary).VersionInfo.FileVersion
        }
    }
        [pscustomobject]@{Name=$_.Name;State=$_.State;ProcessId=$_.ProcessId;PathName=$_.PathName;Binary=$binary;Version=$version}
}) }
catch { $result.services_error=$_.Exception.Message }
""",
    "products": r"""
try { $result.products=@(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match 'VISA|488\.2|IO Libraries|Moku' } |
    Select-Object DisplayName,DisplayVersion,InstallLocation,Publisher) }
catch { $result.products_error=$_.Exception.Message }
""",
    "firewall": FIREWALL_QUERY,
}


def inspect_vc_runtime() -> dict:
    """One local registry read, without starting PowerShell or querying other drivers."""
    if sys.platform != "win32":
        return {"vc_runtime_error": "仅支持 Windows"}
    import winreg

    path = r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64"
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
    except FileNotFoundError:
        return {"vc_runtime": {"Installed": 0}}
    except OSError as exc:
        return {"vc_runtime_error": str(exc)}
    try:
        with key:
            installed = winreg.QueryValueEx(key, "Installed")[0]
            version = winreg.QueryValueEx(key, "Version")[0] if installed == 1 else None
            return {"vc_runtime": {"Installed": installed, "Version": version}}
    except OSError as exc:
        return {"vc_runtime_error": str(exc)}


def inspect_windows(cancel=None, *, sections=None) -> dict:
    selected = set(_QUERIES) | {"vc_runtime"} if sections is None else set(sections)
    result = inspect_vc_runtime() if "vc_runtime" in selected else {}
    script = "".join(query for key, query in _QUERIES.items() if key in selected)
    if script:
        result.update(
            powershell(
                "$result=@{}\n" + script + "\n$result | ConvertTo-Json -Depth 6 -Compress",
                cancel=cancel,
            )
        )
    return result


def driver_packages(names: list[str]) -> dict[str, list[str]]:
    """Read the version from matching x64 DriverStore INFs without elevation."""
    root = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/DriverStore/FileRepository"
    if not root.is_dir():
        raise FileNotFoundError(root)
    packages: dict[str, list[str]] = {}
    for name in names:
        for path in root.glob(name + "_amd64_*/" + name):
            raw = path.read_bytes()
            encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            match = re.search(
                r"(?im)^\s*DriverVer\s*=\s*[^,\n]+,\s*([\d.]+)", raw.decode(encoding, "replace")
            )
            packages.setdefault(name, []).append(match[1] if match else "版本字段缺失")
    return packages


def _instance(value: str | None) -> str:
    return str(value or "").upper().replace("/", "\\").removeprefix("USB\\")


def _port(resource: str) -> str:
    from lab_control.domain.connections import canonical_resource

    canonical = canonical_resource(resource)
    return canonical if canonical.startswith("SERIAL:") else ""


def _current_ports(config, windows: dict) -> list[dict]:
    port = _port(config.resource)
    if not port:
        return []
    return [
        row for row in windows.get("drivers") or () if row.get("PortName") and _port(row["PortName"]) == port
    ]


def _serial_instance(config, windows: dict) -> str:
    """Use port assignment only as local driver evidence, never as a saved device identity."""
    if config.usb_instance_id:
        return _instance(config.usb_instance_id)
    rows = _current_ports(config, windows)
    return _instance(rows[0].get("DeviceID")) if len(rows) == 1 else ""


def serial_driver_for(config, windows: dict, catalog: dict) -> str:
    """A USB serial number, when registered, always takes precedence over COM port reuse."""
    from lab_control.deployment.catalog import drivers_for_instance

    if config.transport == "mock" or not _port(config.resource):
        return ""
    matches = drivers_for_instance(_serial_instance(config, windows), catalog)
    return matches[0] if len(matches) == 1 else ""


def _serial_binding_key(config) -> str:
    return f"{_port(config.resource)}|{_instance(config.usb_instance_id)}"


def _gpib_driver(row: dict) -> str:
    name = str(row.get("DeviceName") or "")
    if "GPIB" not in name.upper():
        return ""
    provider = str(row.get("Manufacturer") or "") + " " + name
    if re.search(r"\bNational Instruments\b|\bNI\b", provider, re.I):
        return "ni-4882"
    if re.search(r"\b(?:Keysight|Agilent)\b", provider, re.I):
        return "keysight-iolibs"
    return ""


def gpib_driver_for(config, windows: dict) -> str:
    """Resolve a saved GPIB controller only when the exact instance identifies its provider."""
    if (
        config.transport == "mock"
        or not config.resource.upper().startswith("GPIB")
        or not config.usb_instance_id
    ):
        return ""
    matches = {
        _gpib_driver(row)
        for row in windows.get("drivers") or ()
        if _instance(row.get("DeviceID")) == _instance(config.usb_instance_id)
    }
    return matches.pop() if len(matches) == 1 else ""


def summarize_interface(observations: list[dict]) -> dict:
    """Aggregate actual endpoint evidence, including a merged partial recheck."""
    rank = ("error", "incompatible", "missing", "unknown", "ok")
    ordered = sorted(observations, key=lambda row: rank.index(row["state"]))
    problems = [row for row in ordered if row["state"] != "ok"]
    covered = {row["component"] for row in problems}
    if not all(row["component"] and row["required"] for row in problems):
        covered.clear()
    return {
        "state": ordered[0]["state"] if ordered else "unknown",
        "reason": "；".join(row["reason"] for row in ordered)
        or "请按实际控制器选择驱动，组件安装情况不能替代接口绑定检查",
        "observations": ordered,
        "registered_models": sorted({row["adapter"] for row in ordered if row["adapter"]}),
        "problem_models": sorted({row["adapter"] for row in problems if row["adapter"]}),
        "covered_by": sorted(covered),
    }


def inspect_interface_group(component, members, windows, configs, catalog, *, details=None):
    """Aggregate only endpoints assigned to this group by required_components."""
    serial = component["id"] == "serial-interface"
    observations = []
    partial = False
    for config in configs:
        if config.transport == "mock":
            continue
        if serial:
            if config.transport != "serial" and not config.resource.upper().startswith("ASRL"):
                continue
            key = serial_driver_for(config, windows, catalog)
        else:
            if not config.resource.upper().startswith("GPIB"):
                continue
            key = gpib_driver_for(config, windows)
        if key and key not in members:
            # A sibling was not part of this recheck. It keeps its prior evidence.
            partial = True
            continue
        row = members.get(key, {})
        label = config.resource + (" " + config.usb_instance_id if config.usb_instance_id else "")
        status = row.get("state", "unknown")
        reason = "尚未核实控制器型号和绑定，请按实际接口选择驱动"
        if row:
            binding = row.get("bindings", {}).get(_serial_binding_key(config), {}) if serial else {}
            status = binding.get("state", status)
            reason = row["title"] + "，" + binding.get("reason", row["reason"])
        observations.append(
            {
                "component": key,
                "adapter": config.adapter,
                "resource": config.resource,
                "usb_instance_id": config.usb_instance_id,
                "state": status,
                "reason": label + "：" + reason,
                "required": row.get("required", False),
            }
        )
    summary = summarize_interface(observations)
    state, reason = summary.pop("state"), summary.pop("reason")
    if details is not None:
        details.update(summary, partial_group=partial)
    return state, reason


def inspect_serial(component: dict, windows: dict, configs=(), *, details=None) -> tuple[str, str]:
    from lab_control.deployment.catalog import serial_hardware_id

    detection = component["detection"]

    def version(value):
        return tuple(map(int, value.split("."))) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", str(value)) else ()

    allowed = {version(v) for v in detection.get("driver_versions", [component["version"]])} - {()}
    selected = {_serial_instance(c, windows) for c in configs} - {""}
    bound = []
    for row in windows.get("drivers") or []:
        instance = _instance(row.get("DeviceID"))
        if configs and instance not in selected:
            continue
        chip = serial_hardware_id(instance)
        if chip and chip in detection["hardware_ids"]:
            bound.append(row)
    try:
        packages = driver_packages(detection["infs"])
        store = ", ".join(f"{inf} {', '.join(versions)}" for inf, versions in packages.items())
    except OSError as exc:
        packages = {}
        store = str(exc)
    evidence = [f"DriverStore：{store or '未找到 ' + ', '.join(detection['infs'])}"]
    evidence.extend(f"{r.get('DeviceID')} → {r.get('InfName')} {r.get('DriverVersion')}" for r in bound)
    if not bound:
        evidence.append(
            windows.get("drivers_error")
            or "未取得匹配的硬件 ID 与已绑定驱动版本，仅核对包版本，芯片兼容性待实机确认"
        )
    unbound = selected - {_instance(r.get("DeviceID")) for r in bound}
    if unbound:
        evidence.append("未确认绑定：" + "、".join(sorted(unbound)))
    for row in bound:
        if row.get("ConfigManagerErrorCode", 0) != 0:
            evidence.append(
                f"{row.get('DeviceID')} 设备状态待核实，系统错误码 {row.get('ConfigManagerErrorCode')}"
            )

    def healthy(row):
        chip = serial_hardware_id(_instance(row["DeviceID"]))
        pinned = detection.get("bound_driver_versions", {}).get(chip)
        versions = {version(v) for v in pinned} - {()} if pinned else allowed
        return (
            row.get("IsSigned") is True
            and version(row.get("DriverVersion")) in versions
            and row.get("ConfigManagerErrorCode", 0) == 0
        )

    if configs:
        bindings = {}
        problems = set()
        for config in configs:
            instance = _serial_instance(config, windows)
            matches = [r for r in bound if instance and _instance(r.get("DeviceID")) == instance]
            port = _port(config.resource)
            assigned = _current_ports(config, windows)
            different_port = (
                len(assigned) > 1
                or any(_instance(r.get("DeviceID")) != instance for r in assigned)
                or any(r.get("PortName") and _port(r["PortName"]) != port for r in matches)
            )
            if len(matches) == 1 and healthy(matches[0]) and not different_port:
                status = "ok"
                note = f"已绑定签名驱动 {matches[0].get('DriverVersion')}"
                if not config.usb_instance_id:
                    note = f"{config.resource} 当前 {serial_hardware_id(instance)} {note}。仅核对端口，换口后须重新核实仪器身份"
                    evidence.append(note)
            else:
                status = "unknown" if bound or packages or store or "drivers" not in windows else "missing"
                note = "驱动包缺失" if status == "missing" else "未确认实例与兼容驱动的绑定"
                if not instance:
                    status = "unknown"
                    note = "当前串口未能唯一匹配转接器实例"
                elif different_port:
                    status = "unknown"
                    note = "已登记转接器当前所在端口与配置不符，请核对端口"
                elif not config.usb_instance_id and not matches:
                    status = "unknown"
                    note = "当前端口的芯片与所选驱动不匹配"
                elif matches:
                    note += "，请核对版本、签名及设备状态"
                evidence.append(f"{config.resource}：{note}")
                if config.adapter:
                    problems.add(config.adapter)
            bindings[_serial_binding_key(config)] = {"state": status, "reason": note}
        if details is not None:
            details.update(bindings=bindings, problem_models=sorted(problems))
        statuses = {binding["state"] for binding in bindings.values()}
        return min(statuses, key=("missing", "unknown", "ok").index), "；".join(evidence)
    elif bound and all(map(healthy, bound)):
        return "ok", "；".join(evidence)
    if not bound and packages:
        # FTDI needs both bus and port INFs. Prolific's alternative INF names vary by chipset.
        required = detection.get("required_infs", [])
        present = {inf for inf, versions in packages.items() if any(version(v) in allowed for v in versions)}
        if present and set(required).issubset(present):
            return "unknown", "；".join([*evidence, "驱动包已入库，尚未确认绑定"])
    if bound or packages or store or "drivers" not in windows:
        return "unknown", "；".join(evidence)
    return "missing", "；".join(evidence)


def inspect_product(component: dict, windows: dict) -> tuple[str, str]:
    detection = component["detection"]
    products = [
        r
        for r in windows.get("products") or []
        if re.search(detection["name_pattern"], r.get("DisplayName") or "")
    ]
    dll = detection.get("system_dll")
    path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / (dll or "")
    evidence = [f"{r['DisplayName']} {r.get('DisplayVersion') or '版本未知'}" for r in products]
    if dll:
        evidence.append(str(path) + (" 已找到" if path.is_file() else " 缺失"))
    if component["id"] == "rs-visa":
        from pyvisa.ctwrapper.highlevel import IVIVisaLibrary

        candidates = [str(candidate) for candidate in IVIVisaLibrary.get_library_paths()]
        if candidates:
            evidence.append("PyVISA 发现的后端：" + "、".join(candidates))
            if not products:
                return "unknown", "；".join([*evidence, "后端提供商及版本待核实"])
    if not products:
        evidence.append(windows.get("products_error") or "未取得匹配的已安装产品名称和版本")
    gpib = []
    if component["id"] in {"ni-4882", "keysight-iolibs"}:
        gpib = [r for r in windows.get("drivers") or [] if _gpib_driver(r) == component["id"]]
        evidence.extend(f"{r.get('DeviceName')} {r.get('DeviceID')} {r.get('DriverVersion')}" for r in gpib)
        if not gpib:
            evidence.append("控制器绑定情况待核实")
    match = re.match(r"[\d.]+", component["version"] or "")
    if not match:
        return "unknown", "；".join([*evidence, "台账缺少可比较的版本"])
    numeric = match[0]

    def normalized(value):
        parts = value.split(".")
        if not all(part.isdigit() for part in parts):
            return None
        return tuple(map(int, parts)) + (0,) * max(0, 4 - len(parts))

    versions = [normalized(r.get("DisplayVersion") or "") for r in products]
    required = normalized(numeric)
    if required and any(v and v > required for v in versions):
        return "unknown", "；".join(
            [*evidence, f"已装版本较新，台账版本 {numeric}。保留当前版本，兼容性待核实"]
        )
    compatible = bool(required and versions and all(v == required for v in versions))
    if compatible and (not dll or path.is_file()):
        if component["id"] in {"ni-4882", "keysight-iolibs"} and (
            not gpib
            or not all(
                r.get("IsSigned") is True
                and r.get("DriverVersion")
                and r.get("ConfigManagerErrorCode", 0) == 0
                for r in gpib
            )
        ):
            return "unknown", "；".join([*evidence, "已安装，驱动绑定待核实"])
        return "ok", "；".join(evidence)
    state = "unknown" if products or (dll and path.is_file()) or "products" not in windows else "missing"
    return state, "；".join(evidence)


def inspect_dhcp(component: dict, windows: dict) -> tuple[str, str]:
    rows = [
        r
        for r in windows.get("services") or []
        if "tftpd" in (str(r.get("Name")) + str(r.get("Binary"))).lower()
    ]
    if not rows:
        return (
            "missing" if "services" in windows else "unknown",
            windows.get("services_error") or "未取得 Tftpd64 服务注册、程序路径与版本",
        )
    evidence = "；".join(
        f"{r['Name']} {r.get('PathName')}，版本 {r.get('Version') or '未取得'}" for r in rows
    )
    for r in rows:
        if (
            Path(r.get("Binary") or "").name.lower()
            in {"tftpd64.exe", "tftpd64_svc.exe", "tftpd64-service.exe"}
            and (r.get("Version") or "").split(".")[:2] == component["version"].split(".")[:2]
        ):
            return "ok", evidence + "；实验网租约需现场验证"
    return "unknown", evidence
