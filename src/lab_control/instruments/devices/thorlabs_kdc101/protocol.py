"""Kinesis 1.14 C API ABI. No default-settings load or driver mutation."""

from __future__ import annotations

import ctypes as ct
import time
from collections import deque
from typing import Any

from lab_control.domain.connections import ConnectionConfig, SdkResource
from lab_control.domain.instruments import DeviceError, utc_now
from lab_control.transport.sdk import VendorLibrary

I16, U16, I32, U32, F64, PTR = ct.c_int16, ct.c_uint16, ct.c_int32, ct.c_uint32, ct.c_double, ct.c_void_p


class DeviceInfo(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("type_id", U32),
        ("description", ct.c_char * 65),
        ("serial", ct.c_char * 16),
        ("pid", U32),
        ("known", ct.c_bool),
        ("motor_type", I32),
        ("piezo", ct.c_bool),
        ("laser", ct.c_bool),
        ("custom", ct.c_bool),
        ("rack", ct.c_bool),
        ("channels", I16),
    ]


class HardwareInfo(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("serial", U32),
        ("model", ct.c_char * 8),
        ("type", U16),
        ("firmware", U32),
        ("notes", ct.c_char * 48),
        ("device_data", ct.c_uint8 * 12),
        ("hardware", U16),
        ("modification", U16),
        ("channels", I16),
    ]


class HomingParameters(ct.Structure):
    _pack_ = 1
    _fields_ = [("direction", I16), ("limit_switch", I16), ("velocity", U32), ("offset", U32)]


def enumerate_kinesis(config: ConnectionConfig) -> tuple[SdkResource, ...]:
    sdk = VendorLibrary(config.sdk_path, cdecl=True)
    try:
        if sdk.function("TLI_BuildDeviceList", [], I16)() != 0:
            raise DeviceError("Kinesis enumeration failed", "sdk_error")
        serials = ct.create_string_buffer(8192)
        if sdk.function("TLI_GetDeviceListExt", [PTR, U32], I16)(serials, len(serials)) != 0:
            raise DeviceError("Kinesis resource list failed", "sdk_error")
        result = []
        for serial in filter(None, serials.value.decode("ascii").split(",")):
            info = DeviceInfo()
            if (
                sdk.function("TLI_GetDeviceInfo", [ct.c_char_p, PTR], I16)(serial.encode(), ct.byref(info))
                != 1
            ):
                raise DeviceError("Kinesis resource metadata failed", "sdk_error")
            if info.type_id == 27 and info.known and info.serial.decode() == serial:
                result.append(SdkResource("KINESIS::" + serial, "Thorlabs", "KDC101", serial))
        return tuple(result)
    finally:
        sdk.close()


class Kinesis:
    """A serial-addressed handle, called exclusively by its owning session worker."""

    def __init__(self, config: ConnectionConfig, library: Any = None):
        self.sdk = VendorLibrary(config.sdk_path, library, cdecl=True)
        self.serial = config.resource.removeprefix("KINESIS::").encode("ascii")
        self.timeout = min(config.timeout, 1.0)
        self.io_trace: deque[dict[str, Any]] = deque(maxlen=4096)
        self.sequence = 0
        self.opened = False
        try:
            if self.sdk.function("TLI_BuildDeviceList", [], I16)() != 0:
                raise DeviceError("Kinesis enumeration failed", "sdk_error")
            self.call("Open")
            self.opened = True
            # Host-side receive timer; does not enable a motor or change its settings.
            self.call("EnableLastMsgTimer", [ct.c_bool, I32], True, 1000, result=None, check=False)
        except Exception:
            if self.opened:
                self.call("Close", result=None, check=False)
            self.sdk.close()
            raise

    def call(
        self, name: str, types: list[Any] | tuple = (), *args: Any, result: Any = I16, check: bool = True
    ) -> Any:
        record: dict[str, Any] = {"at": utc_now(), "serial": self.serial.decode(), "call": "CC_" + name}
        record["sequence"] = self.sequence
        self.sequence += 1
        try:
            value = self.sdk.function("CC_" + name, [ct.c_char_p, *types], result)(self.serial, *args)
            record["result"] = value
            record["arguments"] = [self._trace_value(a) for a in args]
            if check and value != 0:
                raise DeviceError(f"CC_{name}: {value}", "sdk_error")
            return value
        except Exception as exc:
            record["error"] = str(exc)
            raise
        finally:
            self.io_trace.append(record)

    @staticmethod
    def _trace_value(arg: Any) -> Any:
        obj = getattr(arg, "_obj", arg)
        if isinstance(obj, ct.Structure):
            return {field[0]: Kinesis._trace_value(getattr(obj, field[0])) for field in obj._fields_}
        if isinstance(obj, ct.Array) and obj._type_ != ct.c_char:
            return list(obj)
        value = getattr(obj, "value", obj)
        return value.decode("ascii", errors="replace") if isinstance(value, bytes) else value

    def request(self, name: str) -> None:
        """Require a post-request USB response, including unchanged-value responses.

        Kinesis change events alone do NOT prove freshness: stationary replies emit
        no change event. Polling is deliberately off and requests are serialized.
        Timer resolution is allowed for with a short minimum read-settle interval.
        """
        age_before = ct.c_int64()
        self.call("TimeSinceLastMsgReceived", [PTR], ct.byref(age_before), result=ct.c_bool, check=False)
        started = time.perf_counter()
        self.call(name)
        fresh = False
        while time.perf_counter() - started < self.timeout:
            age = ct.c_int64()
            enabled = self.call(
                "TimeSinceLastMsgReceived", [PTR], ct.byref(age), result=ct.c_bool, check=False
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            fresh |= bool(enabled and 0 <= age.value < age_before.value + elapsed_ms - 5)
            if fresh and elapsed_ms >= 40:
                return
            time.sleep(0.01)
        raise DeviceError(f"No fresh reply to CC_{name}", "timeout")

    def events(self) -> list[tuple[int, int, int]]:
        result: list[tuple[int, int, int]] = []
        for _ in range(256):
            kind, event, data = U16(), U16(), U32()
            if not self.call(
                "GetNextMessage",
                [PTR] * 3,
                ct.byref(kind),
                ct.byref(event),
                ct.byref(data),
                result=ct.c_bool,
                check=False,
            ):
                return result
            result.append((kind.value, event.value, data.value))
        raise DeviceError("Kinesis message queue overflow", "sdk_error")

    def close(self) -> None:
        try:
            if self.opened:
                self.call("Close", result=None, check=False)
                self.opened = False
        finally:
            self.sdk.close()
