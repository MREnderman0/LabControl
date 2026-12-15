"""Chinese operator notices; scan reports and diagnostic details retain the original errors."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QLabel


@dataclass(frozen=True)
class Notice:
    text: str
    component: str = ""
    optional: bool = False


VISA_MISSING = Notice("缺少 VISA 驱动，部分仪器无法扫描", "rs-visa")
PROVIDERS = {
    "visa": "VISA 接口",
    "lan": "局域网",
    "serial": "串口",
    "sdk": "厂商驱动",
    "static_addresses": "地址列表",
    "remembered_lan": "已登记网络设备",
    "dhcp_leases": "DHCP 租约",
    "configured": "已配置设备",
    "usb_pnp": "USB 设备",
}
ERRORS = {
    "timeout": "设备响应超时，请检查连接后重试",
    "disconnected": "设备连接已断开，请重新连接",
    "connection_failed": "设备连接失败，请检查设备和接口",
    "resource_busy": "设备或接口正在使用，请稍后重试",
    "permission_denied": "访问被拒绝，请检查权限和接口占用",
    "driver_missing": "缺少设备驱动，请在环境与修复中检查",
    "sdk_load_failed": "厂商驱动加载失败，请检查驱动版本和位数",
    "identity_conflict": "设备身份与登记信息不一致，请核对型号和序列号",
    "invalid_parameter": "参数无效，请检查输入值和范围",
    "unsupported": "当前设备或驱动不支持此操作",
    "cleanup_failed": "释放设备资源失败，请检查连接状态",
    "task_busy": "设备正忙，请等待当前任务完成",
    "scan_busy": "正在扫描，请等待当前扫描完成",
    "enumeration_timeout": "部分来源枚举超时，其余扫描结果仍可使用",
    "enumeration_busy": "上一轮枚举尚未结束，已跳过该来源",
    "device_not_present": "系统尚未枚举到已配置的设备，等待接入",
    "remote_interface_mismatch": "当前远程接口不匹配，请核对仪器接口与连接协议",
    "maintenance_busy": "设备正在使用，请结束采集或连接后再维护",
    "parse_error": "无法解析仪器返回的数据，请检查型号和通信设置",
    "readback_mismatch": "仪器读回值与设置不符，请核对当前参数",
    "identity_required": "请先核对设备身份再继续",
    "recording_failed": "记录写入失败，请检查保存目录和磁盘空间",
    "acquisition_failed": "采集失败，请检查仪器状态和采集设置",
    "configuration_changed": "仪器配置已变化，请核对当前参数",
    "write_uncertain": "写入结果未确认，请先读回仪器设置",
    "restoration_failed": "恢复原设置失败，请核对设备或接口设置",
}
# Some backends and older scan reports only supply free text.
ERROR_TERMS = (
    ("permission_denied", ("permission denied", "access is denied", "access denied", "vi_error_npermission")),
    (
        "resource_busy",
        (
            "resource busy",
            "resource is busy",
            "resource locked",
            "vi_error_rsrc_busy",
            "vi_error_rsrc_locked",
        ),
    ),
    ("timeout", ("timeout", "timed out", "vi_error_tmo")),
    ("disconnected", ("disconnected", "connection lost", "connection reset", "vi_error_conn_lost")),
    ("connection_failed", ("offline", "connection refused", "could not open port", "vi_error_rsrc_nfound")),
)


def explain(detail: str, code: str = "", provider: str = "") -> Notice:
    lower = detail.casefold()
    if "could not locate a visa implementation" in lower:
        return VISA_MISSING
    if "visa runtime unavailable" in lower:
        return Notice("VISA 驱动无法加载，请检查安装和位数", "rs-visa")
    if "no r&s lan discovery extension" in lower:
        return Notice("当前 VISA 驱动不支持局域网扫描", "rs-visa")
    if code == "driver_missing" and provider == "visa":
        return VISA_MISSING
    if code == "driver_missing" and provider.startswith("sdk:"):
        sdk = provider.split(":")[1]
        if re.fullmatch("[a-zA-Z0-9_]{1,24}", sdk):
            return Notice(f"{sdk.upper()} 发现功能不可用，请在环境与修复中核对 SDK")
    if code == "unsupported" and detail.startswith("已启用多通道导出"):
        return Notice(detail)
    if detail.startswith(("原始数据已保存", "读数已保存")):
        return Notice(detail)
    if detail.startswith("关闭期间发生错误"):
        return Notice("关闭期间发生错误，请查看详细信息")
    if detail.startswith("记录未完整完成"):
        return Notice("记录未完整完成，请查看详细信息和记录目录")
    if code in ERRORS:
        return Notice(ERRORS[code])
    for key, terms in ERROR_TERMS:
        if any(term in lower for term in terms):
            return Notice(ERRORS[key])
    # Windows exceptions often contain Chinese folder names inside otherwise English errors.
    # Preserve localized guidance and identifiers, but keep paths and vendor prose in the details.
    prose = re.sub(r"(?:[A-Za-z]:[\\/]|\\\\)[^\n]*", "", detail)
    cjk = r"[\u3400-\u9fff]"
    if re.search(cjk, prose):
        prefix, separator, tail = prose.partition("：")
        if separator and any(word in prefix for word in ("失败", "异常", "错误")):
            if not re.search(cjk, tail) or re.search(r"[a-zA-Z]+(?: [a-zA-Z]+){2,}", tail):
                return Notice(prefix + "，请查看详细信息")
        if not re.match(r"[A-Za-z]+(?:Error|Exception)\b|[A-Za-z]+(?: [A-Za-z]+){1,}\b", prose):
            return Notice(detail)
    if provider:
        return Notice(PROVIDERS.get(provider.split(":")[0], "设备") + "扫描失败，请查看详细信息")
    return Notice("操作失败，请查看详细信息")


def scan_notices(report: dict, *, routes: set[str] | None = None) -> tuple[list[Notice], str]:
    problems, details = [], []
    responding = {
        item["device_id"]
        for item in report.get("items", ())
        if item.get("device_id") and item.get("reason") == "identified"
    }
    for name, data in sorted(report.get("providers", {}).items()):
        if data["state"] == "error":
            raw = str(data.get("error") or "")
            notice = explain(raw, data.get("errorCode", ""), name)
            if (
                routes is not None
                and name.startswith("sdk:")
                and data.get("errorCode") == "driver_missing"
                and name.split(":")[1] not in routes
            ):
                notice = Notice(notice.text, optional=True)
            problems.append(notice)
            details.append(f"{name} · {raw}")
    for item in report.get("items", ()):
        if raw := item.get("error"):
            code = item.get("errorCode", "")
            if item.get("device_id") in responding and code in {"connection_failed", "timeout"}:
                problems.append(Notice("已识别设备，部分备用接口未响应"))
            else:
                problems.append(explain(raw, code, "设备"))
            details.append(f"{item.get('resource', '')} · {raw}")
    unique = list(dict.fromkeys(problems))
    unique.sort(key=lambda notice: (notice.optional, not bool(notice.component)))
    return unique, "\n".join(details)


class StatusMessage(QLabel):
    """Only locally constructed repair links are interactive; all external text is escaped."""

    def setText(self, text: str) -> None:  # noqa: N802
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("")
        self.setProperty("kind", "")
        self.notices: list[Notice] = []
        self.identified: int | None = None
        self.raw_detail = ""
        super().setText(text)
        self.style().unpolish(self)
        self.style().polish(self)

    def present(self, notices: list[Notice], detail: str, *, identified: int | None = None) -> None:
        first = notices[0]
        if first.optional:
            text = f"已识别 {identified or 0} 台 · 其他设备支持 {len(notices)} 项"
        else:
            text = first.text
        self.setText(text)
        self.notices = list(notices)
        self.identified = identified
        self.raw_detail = detail
        self.setProperty("kind", "" if first.optional else "err")
        self.style().unpolish(self)
        self.style().polish(self)
        if first.component or identified is not None:
            self.setTextFormat(Qt.TextFormat.RichText)
            self.setTextInteractionFlags(
                Qt.TextInteractionFlag.LinksAccessibleByMouse
                | Qt.TextInteractionFlag.LinksAccessibleByKeyboard
            )
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            color = self.palette().color(QPalette.ColorRole.WindowText).name()

            def link(target, caption):
                return f'<a style="color:{color}" href="{escape(target)}">{escape(caption)}</a>'

            rich = link(first.component or "scan-notices", text)
            if len(notices) > 1 and not first.optional:
                rich += link("scan-notices", f"（另有 {len(notices) - 1} 项提示）")
            super().setText(rich)
        lines = [n.text for n in notices]
        if first.component:
            lines.append("点击进入环境与修复，准备对应组件")
        if identified is not None and (len(notices) > 1 or not first.component):
            lines.append("点击提示可查看全部扫描结果")
        if detail and detail != first.text:
            lines.extend(("技术详情", detail))
        self.setToolTip("<p>" + "<br>".join(escape(line).replace("\n", "<br>") for line in lines) + "</p>")
