"""Inspect the installed files and PnP evidence for each local USB endpoint."""

import hashlib
import os
from pathlib import Path

from lab_control.domain.instruments import DeviceError


def inspect_files_usb(detection: dict, configs=(), *, resolve_executable=None) -> tuple[str, str]:
    from lab_control.instruments.common.windows_usb import enumerate_usb

    def executable(explicit):
        if resolve_executable:
            return resolve_executable(explicit)
        candidates = [explicit] if explicit else detection["executables"]
        for value in candidates:
            path = Path(os.path.expandvars(value))
            if path.is_absolute() and path.is_file():
                return path
        raise FileNotFoundError(explicit or "未找到已登记的厂商服务程序")

    checked = {}
    rows = None

    def inspect_route(config):
        nonlocal rows
        explicit = config.server_path if config else ""
        instance = config.usb_instance_id if config else ""
        if config and not instance:
            if config.identity_confirmed:
                return "not_required", "外部服务，不依赖本机服务程序或 USB"
            return "unknown", "外部服务尚未确认独占使用，请核对连接配置"
        try:
            program = executable(explicit)
        except (FileNotFoundError, DeviceError) as exc:
            if explicit:
                return "unknown", f"指定程序路径无效，请修正配置：{explicit}"
            return "missing", str(exc)
        for file in detection["files"]:
            path = program.parent / file["name"]
            if not path.is_file():
                return "missing", "缺少厂商组件：" + str(path)
            if path not in checked:
                checked[path] = hashlib.sha256(path.read_bytes()).hexdigest()
            if checked[path] != file["sha256"]:
                return "unknown", "厂商文件与登记版本哈希不一致，保留现有版本待核对：" + str(path)
        if rows is None:
            rows = enumerate_usb(detection["usb_vendor"], detection["usb_product"])
        matching = [r for r in rows if not instance or r["PNPDeviceID"].upper() == instance.upper()]
        if not matching:
            return "unknown", "厂商程序哈希匹配；未枚举到所选 USB，驱动/设备状态待核对"
        if any(r.get("ConfigManagerErrorCode") is None for r in matching):
            return "unknown", "缺少 USB 驱动状态"
        codes = {r["ConfigManagerErrorCode"] for r in matching}
        if codes != {0}:
            return "missing", f"厂商程序哈希匹配；USB 驱动未就绪，系统错误码 {sorted(codes)}"
        return "ok", f"{program} 哈希匹配、USB 驱动状态正常；未启动服务、通信或测量，硬件身份仍须核验"

    results = []
    for config in configs or (None,):
        state, reason = inspect_route(config)
        label = (config.usb_instance_id or config.resource) + "：" if config else ""
        results.append((state, label + reason))
    priority = ("error", "unknown", "missing", "ok", "not_required")
    status = min((state for state, _ in results), key=priority.index)
    return status, "；".join(reason for _, reason in results)
