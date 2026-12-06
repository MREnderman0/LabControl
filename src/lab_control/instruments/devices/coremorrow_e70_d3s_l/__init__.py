"""Independent E70.D3S-L piezo controller package."""

from pathlib import Path

from lab_control.instruments.common.coremorrow_transport import create_transport
from lab_control.instruments.devices.definition import DeviceDefinition, DeviceDocumentation

from .adapter import E70Adapter
from .profile import capability_schema, channel_capability_schema, profile


def management_page(controller, device_id, category):
    from lab_control.ui.pages.device_control.power_supply import PowerSupplyPage

    page = PowerSupplyPage(controller, surface="management")
    page.selector.select(device_id)
    return page


DEFINITION = DeviceDefinition(
    profile(),
    E70Adapter,
    DeviceDocumentation(
        "芯明天 E70.D3S-L 压电控制器",
        "power-supplies/coremorrow-e70-d3s-l",
        "USB 串口 / VISA ASRL，9600 baud、8N1",
        "复用串口驱动；运行不依赖厂家 DLL",
    ),
    Path(__file__).parent,
    deployment_components=("serial-interface",),
    transport_factory=create_transport,
    capability_schema=capability_schema,
    channel_capability_schema=channel_capability_schema,
    identity_requires_adapter=True,
    # Conservative candidate fingerprint only, followed by model 78 + pairing 82.
    # E00 also reports sensor R; that byte alone must never route an E00 to E70.
    discovery_config_match=lambda p: (
        len(p) == 55 and p[1] == 3 and p[15] == ord("R") and p[5] == 0x17 and p[52] == 1
    ),
    management_surface=True,
    monitoring_surface=False,
    manual_usb_id=(0x0483, 0x0002),
    serial_autoconnect="protocol",
    role_categories=("power_supply",),
    role_page_factory=management_page,
)

__all__ = ["DEFINITION", "E70Adapter"]
