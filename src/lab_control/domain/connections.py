"""Pure connection identity and validation, without storage or runtime access."""

from __future__ import annotations

import ipaddress
import math
import re
from dataclasses import dataclass, field

from lab_control.domain.instruments import ValidationError


@dataclass(frozen=True)
class SdkResource:
    """Enumeration metadata only; never a verified, opened device identity."""

    resource: str
    manufacturer: str
    model: str
    serial: str
    available: bool = True


@dataclass(frozen=True)
class ConnectionConfig:
    resource: str
    adapter: str = ""
    transport: str = "visa"
    baud_rate: int = 9600
    timeout: float = 3.0
    terminator: str = "\n"
    expected_serial: str = ""
    aliases: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    limits: dict[str, float] = field(default_factory=dict)
    sdk_path: str = ""
    identity_confirmed: bool = False
    data_resource: str = ""
    stream_format: str = ""
    stream_interval: float = 0.01
    usb_instance_id: str = ""
    server_path: str = ""
    source_address: str = ""

    def __post_init__(self) -> None:
        if self.transport not in {
            "visa",
            "serial",
            "tcp",
            "vicp",
            "tlpmx",
            "pm100d",
            "kinesis",
            "pico",
            "nidaqmx",
            "moku",
            "tserve",
            "kplusk",
            "mock",
        }:
            raise ValidationError("Unknown transport")
        if not self.resource or any(c in self.resource for c in "\r\n"):
            raise ValidationError("Invalid resource")
        if self.source_address:
            if self.transport != "tcp":
                raise ValidationError("本地网卡地址仅用于 TCP Socket 连接")
            try:
                source = ipaddress.ip_address(self.source_address)
            except (TypeError, ValueError) as exc:
                raise ValidationError("Invalid local source address") from exc
            if source.version != 4 or source.is_unspecified or source.is_loopback or source.is_multicast:
                raise ValidationError("Local source address must be a unicast IPv4 address")
        if not 0.1 <= self.timeout <= 60 or not 300 <= self.baud_rate <= 3_000_000:
            raise ValidationError("Invalid timeout or baud rate")
        if self.terminator not in {"\n", "\r", "\r\n"}:
            raise ValidationError("Terminator must be LF, CR or CRLF")
        if self.stream_format not in {"", "P", "F"} or not 1e-6 <= self.stream_interval <= 1000:
            raise ValidationError("Invalid TSERVE stream format or interval")
        if not isinstance(self.limits, dict) or any(
            isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value)
            for value in self.limits.values()
        ):
            raise ValidationError(
                "Limits must be finite numeric maxima (signed units such as dBm are allowed)"
            )


def canonical_resource(resource: str) -> str:
    value = resource.strip().upper()
    match = re.fullmatch(r"(?:COM|ASRL)(\d+)(?:::INSTR)?", value)
    if match:
        return f"SERIAL:{int(match[1])}"
    socket_resource = re.fullmatch(r"TCPIP\d*::(\[[^]]+\]|[^:]+)::(\d+)::SOCKET", value)
    direct_socket = re.fullmatch(r"TCP://(\[[^]]+\]|[^:/]+):(\d+)/?", value)
    match = socket_resource or direct_socket
    if match:
        return f"SOCKET:{match[1]}:{int(match[2])}"
    # VISA defaults are board 0, LAN device inst0 and resource class INSTR.
    instr = re.fullmatch(r"TCPIP(\d*)::(\[[^]]+\]|[^:]+)(?:::([^:]+))?(?:::INSTR)?", value)
    if instr and instr[3] != "SOCKET":
        device = "INST0" if instr[3] in (None, "INSTR") else instr[3]
        return f"TCPIP{instr[1] or '0'}::{instr[2]}::{device}::INSTR"
    return value


_HOST = r"\[[^\[\]\s]+\]|[A-Za-z0-9_.-]+"
_VISA_LAN = re.compile(rf"TCPIP\d*::(?P<host>{_HOST})(?:::[^:\s]+){{0,2}}", re.I)
_URL_LAN = re.compile(rf"(?:tcp|vicp|moku|kplusk)://(?P<host>{_HOST})(?::(?P<port>\d{{1,5}}))?/?", re.I)
_IP_LAN = re.compile(r"(?P<host>\d+(?:\.\d+){3})(?::(?P<port>\d{1,5}))?")


def _endpoint(value: str) -> re.Match[str] | None:
    # Splitting a VISA resource on "::" truncates bracketed IPv6 addresses.
    # Bare IPs are supported by some native drivers; serial/SDK names are not hosts.
    match = _VISA_LAN.fullmatch(value) or _URL_LAN.fullmatch(value) or _IP_LAN.fullmatch(value)
    if not match:
        return None
    port = match.groupdict().get("port")
    if port and not 1 <= int(port) <= 65535:
        return None
    try:
        if match["host"].startswith("["):
            literal = match["host"][1:-1]
            if "%" in literal and not re.fullmatch(r"[A-Za-z0-9_.-]+", literal.partition("%")[2]):
                return None
            ipaddress.IPv6Address(literal)
        elif match.re is _IP_LAN:
            ipaddress.IPv4Address(match["host"])
    except ValueError:
        return None
    return match


def network_host(resource: str) -> str:
    """Extract a LAN host without resolving names or dropping an IPv6 interface index."""
    match = _endpoint(resource.strip())
    return match["host"].strip("[]").lower() if match else ""


def replace_network_host(resource: str, host: str) -> str:
    """Change only the verified host, preserving the protocol, board, service and port."""
    value = resource.strip()
    match = _endpoint(value)
    if not match:
        raise ValidationError("无法确定原网络接口，请核对设备地址")
    if ":" in host:
        host = f"[{host}]"
    start, end = match.span("host")
    new = value[:start] + host + value[end:]
    parsed = _endpoint(new)
    if not parsed or parsed.re is not match.re or parsed["host"] != host:
        raise ValidationError("无效的设备网络地址")
    return new
