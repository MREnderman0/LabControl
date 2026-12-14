from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lab_control.discovery.inventory import Inventory

from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig, SdkResource, canonical_resource
from lab_control.transport.visa import VisaRuntime


class VisaDiscoveryProvider:
    name = "visa"

    def __init__(self, runtime: VisaRuntime) -> None:
        self.runtime = runtime

    def enumerate(self) -> tuple[DiscoveryCandidate, ...]:
        # USB instrument manufacturers with documented IEEE 488.2 identity support.
        allowlist = {0x1AB1, 0xF4EC, 0x0699, 0x0AAD, 0x0957, 0x2A8D, 0x05FF}
        candidates = []
        for resource in self.runtime.enumerate():
            parts = resource.split("::")
            safe = False
            if resource.upper().startswith("USB") and resource.upper().endswith("::INSTR"):
                try:
                    safe = int(parts[1], 0) in allowlist
                except (ValueError, IndexError):
                    pass
            descriptor = {"visa_resource": resource}
            if safe and len(parts) >= 5:
                from lab_control.domain.instruments import readable_serial

                if readable_serial(parts[3]):
                    descriptor["usbInstrumentSerial"] = parts[3]
                    descriptor["usbManufacturer"] = {
                        0x1AB1: "rigol",
                        0xF4EC: "siglent",
                        0x0699: "tektronix",
                        0x0AAD: "rohde",
                        0x0957: "agilent",
                        0x2A8D: "keysight",
                        0x05FF: "lecroy",
                    }[int(parts[1], 0)]
            candidates.append(DiscoveryCandidate(ConnectionConfig(resource), self.name, descriptor, safe))
        return tuple(candidates)


class SerialDiscoveryProvider:
    name = "serial"

    def enumerate(self) -> tuple[DiscoveryCandidate, ...]:
        from serial.tools.list_ports import comports

        def usb_instance_id(port) -> str:
            # USB-serial bridges usually keep this value when Windows assigns a
            # different COM number after reinsertion.  Do not fall back to the
            # port location: a changed socket is exactly the case we want to
            # support.
            if port.serial_number and port.vid is not None and port.pid is not None:
                return f"VID_{port.vid:04X}&PID_{port.pid:04X}\\{port.serial_number}"
            return ""

        return tuple(
            DiscoveryCandidate(
                ConnectionConfig(
                    port.device,
                    transport="serial",
                    usb_instance_id=usb_instance_id(port),
                ),
                self.name,
                {
                    "description": port.description,
                    "hwid": getattr(port, "hwid", ""),
                    "vid": port.vid,
                    "pid": port.pid,
                    "usb_serial": port.serial_number,
                    "usb_instance_id": usb_instance_id(port),
                    "location": port.location,
                },
            )
            for port in comports()
        )


class VendorSdkDiscoveryProvider:
    name = "sdk"

    def __init__(self, configurations: tuple[ConnectionConfig, ...]) -> None:
        self.configurations = configurations
        if configurations:
            self.name = (
                "sdk:"
                + configurations[0].transport
                + ":"
                + hashlib.sha256(configurations[0].sdk_path.encode()).hexdigest()[:8]
            )

    def enumerate(self) -> tuple[DiscoveryCandidate, ...]:
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        result = []
        seen = set()
        for config in self.configurations:
            if not config.sdk_path:
                from lab_control.application.environment import SDK_LIBRARIES, find_sdk
                from lab_control.domain.instruments import DeviceError

                config = replace(config, sdk_path=find_sdk(config.transport))
                if not config.sdk_path:
                    filename = SDK_LIBRARIES[config.transport][0]
                    raise DeviceError(
                        f"{config.transport} 未找到兼容的 {filename}，请在环境与修复中核对 SDK 路径",
                        "driver_missing",
                    )
            key = config.transport, config.sdk_path
            if key in seen:
                continue
            seen.add(key)
            definition = DEVICE_DEFINITIONS.get(config.adapter)
            enumerate_resources = (
                definition.discovery_enumerator
                if definition and config.transport in definition.discovery_transports
                else None
            )
            if enumerate_resources:
                for item in enumerate_resources(config):
                    descriptor: dict[str, object] = {"enumeration": "vendor SDK metadata; no open"}
                    adapter = config.adapter
                    if isinstance(item, SdkResource):
                        matches = [
                            key
                            for key, definition in DEVICE_DEFINITIONS.items()
                            if config.transport in definition.discovery_transports
                            and definition.model is not None
                            and item.model.upper() in {m.upper() for m in definition.model.models}
                            and item.manufacturer.upper()
                            in {m.upper() for m in definition.model.manufacturer}
                        ]
                        if len(matches) != 1:
                            continue
                        adapter = matches[0]
                        resource, serial = item.resource, item.serial
                        descriptor.update(
                            model=item.model, serial=item.serial, manufacturer=item.manufacturer
                        )
                    else:
                        resource = item
                    parts = resource.split("::")
                    serial = (
                        item.serial
                        if isinstance(item, SdkResource)
                        else (
                            parts[3]
                            if len(parts) >= 5 and parts[0].upper().startswith("USB")
                            else (parts[1] if len(parts) == 2 and parts[0].upper() == "PICO" else "")
                        )
                    )
                    # Preserve the enumerated serial separately from any saved
                    # expected_serial copied into the selected configuration.
                    descriptor.update(adapter=adapter, transport=config.transport, serial=serial)
                    if isinstance(item, SdkResource) and not item.available:
                        descriptor["available"] = False
                    result.append(
                        DiscoveryCandidate(
                            config
                            if config.adapter == adapter
                            and canonical_resource(config.resource) == canonical_resource(resource)
                            else ConnectionConfig(
                                resource,
                                adapter,
                                config.transport,
                                timeout=config.timeout,
                                sdk_path=config.sdk_path,
                                expected_serial=serial,
                            ),
                            self.name,
                            descriptor,
                        )
                    )
        return tuple(result)


class ConfiguredDiscoveryProvider:
    name = "configured"

    def __init__(
        self, configurations: tuple[ConnectionConfig, ...], inventory: Inventory | None = None
    ) -> None:
        self.configurations = configurations
        self.inventory = inventory

    def enumerate(self) -> tuple[DiscoveryCandidate, ...]:
        following = set()
        serial_ports = {}
        if self.inventory is not None:
            for record in self.inventory.all():
                if (
                    record.get("serialPortVerified")
                    and record.get("identityKey")
                    and not record.get("identityConflict")
                ):
                    cfg = record["config"]
                    serial_ports[(record["adapterId"], record["identity"]["serial"])] = cfg["resource"]
                if (
                    record.get("identityKey")
                    and record.get("dhcpBinding", {}).get("identityKey") == record["identityKey"]
                    and not record.get("primaryResourceExplicit")
                ):
                    following.add((record.get("adapterId"), record.get("identity", {}).get("serial")))
        return tuple(
            DiscoveryCandidate(
                replace(
                    config,
                    resource=serial_ports.get((config.adapter, config.expected_serial), config.resource),
                ),
                self.name,
                {"configured": True},
            )
            for config in self.configurations
            if (config.adapter, config.expected_serial) not in following
        )
