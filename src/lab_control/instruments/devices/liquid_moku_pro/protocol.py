"""MokuOS 4.4 REST. Direct, bounded, no redirects, proxy or write retries."""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

from lab_control.domain.instruments import DeviceError, DeviceIdentity, ValidationError

MODEL = "Moku:Pro"
ADAPTER = "liquid.moku_pro"
CHANNELS = (1, 2, 3, 4)
FOUR_SLOT_SESSION = "moku_four_slot_session"


def serial_id(value):
    if not re.fullmatch(r"[0-9]{1,12}", str(value)) or int(value) == 0:
        raise ValidationError("Moku:Pro 序列号无效")
    return str(int(value))


class Rest:
    def __init__(self, resource, timeout, trace=None, *, keep_alive=False):
        url = urlsplit(resource)
        if (
            url.scheme != "moku"
            or not url.hostname
            or url.username is not None
            or url.port is not None
            or url.path
            or url.query
            or url.fragment
        ):
            raise ValidationError("需要 moku://主机 地址（IPv6 使用方括号）")
        host = url.hostname
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.?", host):
                raise ValidationError("无效的 Moku 主机名") from None
        self.host, self.timeout, self.trace = host, timeout, trace
        self.last_response = 0.0
        self.key = None
        self.keep_alive = keep_alive
        self.connection: http.client.HTTPConnection | None = None
        self._identity: DeviceIdentity | None = None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def call(self, method, path, params=None):
        # HTTPConnection can open a new TCP socket after idle expiry or an HTTP
        # Connection: close. Never forward an ownership key (even for release)
        # or a control to the next tenant of a DHCP address without rechecking.
        try:
            if self.connection is not None and (
                self.connection.sock is None or time.monotonic() - self.last_response >= 45
            ):
                self.close()
            if self._identity is None:
                if self.key or method != "GET":
                    raise DeviceError("请先核验 Moku:Pro 实机身份", "identity_required")
            elif self.connection is None:
                self._verify(self._identity.serial)
                if self.connection is None or self.connection.sock is None:
                    self.close()
                    raise DeviceError("Moku 身份核验后连接已关闭，未发送操作", "disconnected")
            return self._request(method, path, params)
        finally:
            if not self.keep_alive:
                self.close()

    def _request(self, method, path, params=None, *, verifying=False):
        # Selecting a platform can load the FPGA. Ordinary reads keep the configured deadline.
        deploying = path == "moku/platform/4" or re.fullmatch(r"slot[1-4]/[a-z]+", path)
        timeout = max(60, self.timeout) if deploying or isinstance(params, bytes) else self.timeout
        conn = self.connection or http.client.HTTPConnection(self.host, 80, timeout=timeout)
        self.connection = conn
        headers = {"Content-Type": "application/json"}
        if "%" in self.host:
            # The interface index selects the local route, but isn't part of the HTTP authority.
            headers["Host"] = f"[{self.host.partition('%')[0]}]"
        if self.key and not verifying:
            headers["Moku-Client-Key"] = self.key
        try:
            if conn.timeout != timeout:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            body = params
            if isinstance(params, bytes):
                headers["Content-Type"] = "application/octet-stream"
            elif params is not None:
                body = json.dumps(params)
            conn.request(method, "/api/" + path, body, headers)
            response = conn.getresponse()
            limit = 4 * 1024 * 1024
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise DeviceError("Moku 响应过大")
            if self.trace is not None and path != "moku/claim_ownership":
                self.trace.append(
                    dict(method=method, path=path, status=response.status, body=raw.decode(errors="replace"))
                )
            if response.status != 200:
                raise DeviceError(f"{path}: HTTP {response.status}")
            self.last_response = time.monotonic()
            result = json.loads(raw)
            if path == "v2/bitstreams" and isinstance(result, list):
                return result
            if not isinstance(result, dict) or result.get("success") is not True or "data" not in result:
                code = result.get("code") if isinstance(result, dict) else "invalid response"
                messages = result.get("messages") if isinstance(result, dict) else None
                detail = (
                    " / ".join(m for m in messages if isinstance(m, str))
                    if isinstance(messages, list)
                    else ""
                )
                raise DeviceError(f"{path}: {code}" + (f" · {detail[:600]}" if detail else ""))
            if path == "moku/claim_ownership":
                self.key = response.getheader("Moku-Client-Key") or result["data"]
                if not isinstance(self.key, str) or not self.key:
                    raise DeviceError("未取得所有权密钥；设备占用状态未知")
            return result["data"]
        except (OSError, http.client.HTTPException) as exc:
            self.close()
            raise DeviceError(
                f"{path}: {exc}；请求不会重发", "timeout" if isinstance(exc, TimeoutError) else "disconnected"
            ) from exc
        except Exception:
            self.close()
            raise

    def identity(self, expected_serial):
        try:
            return self._verify(expected_serial)
        finally:
            if not self.keep_alive:
                self.close()

    def _verify(self, expected_serial):
        try:
            observed = self._read_identity(expected_serial)
            if self._identity and self._identity.key != observed.key:
                raise DeviceError("Moku:Pro 设备身份已改变", "identity_conflict")
            if self._identity and self._identity.firmware != observed.firmware:
                raise DeviceError("MokuOS 版本已改变，请重新连接", "qualification_stale")
            self._identity = observed
            return observed
        except Exception:
            self.close()
            raise

    def _read_identity(self, expected_serial):
        description = self._request("GET", "moku/describe", verifying=True)
        if (
            not isinstance(description, dict)
            or description.get("hardware") != MODEL
            or not re.fullmatch(r"4\.4(?:\.\d+)*", str(description.get("mokuOS")))
        ):
            raise DeviceError("非 Moku:Pro 或 MokuOS 不是 4.4，停止操作", "identity_conflict")
        if self.connection is None or self.connection.sock is None:
            raise DeviceError("Moku 身份核验中连接已关闭，未发送操作", "disconnected")
        serial = serial_id(self._request("GET", "moku/serial_number", verifying=True))
        if not expected_serial or serial != serial_id(expected_serial):
            raise DeviceError("未确认目标序列号或与实机不匹配", "identity_conflict")
        return DeviceIdentity("Liquid Instruments", MODEL, serial, description["mokuOS"])
