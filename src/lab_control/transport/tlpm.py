"""Shared TLPMX enumeration ABI. Enumeration never initializes a device session."""

import ctypes as ct

from lab_control.domain.connections import ConnectionConfig, SdkResource
from lab_control.domain.instruments import DeviceError
from lab_control.transport.sdk import VendorLibrary


def enumerate_tlpmx(config: ConnectionConfig) -> tuple[SdkResource, ...]:
    sdk = VendorLibrary(config.sdk_path)
    u32, ptr = ct.c_uint32, ct.c_void_p
    try:
        count = u32()
        if sdk.function("TLPMX_findRsrc", [u32, ptr])(0, ct.byref(count)) < 0 or count.value > 1000:
            raise DeviceError("TLPMX enumeration failed", "sdk_error")
        resources = []
        for index in range(count.value):
            name, model, serial, manufacturer = [ct.create_string_buffer(1024) for _ in range(4)]
            available = ct.c_uint16()
            if sdk.function("TLPMX_getRsrcName", [u32, u32, ptr])(0, index, name) < 0:
                raise DeviceError("TLPMX resource lookup failed", "sdk_error")
            if (
                sdk.function("TLPMX_getRsrcInfo", [u32, u32, ptr, ptr, ptr, ptr])(
                    0, index, model, serial, manufacturer, ct.byref(available)
                )
                < 0
            ):
                raise DeviceError("TLPMX metadata lookup failed", "sdk_error")
            resources.append(
                SdkResource(
                    name.value.decode("ascii"),
                    manufacturer.value.decode("ascii"),
                    model.value.decode("ascii"),
                    serial.value.decode("ascii"),
                    bool(available.value),
                )
            )
        return tuple(resources)
    finally:
        sdk.close()
