from dataclasses import replace

from lab_control.discovery.providers import VendorSdkDiscoveryProvider
from lab_control.domain.connections import ConnectionConfig, SdkResource
from lab_control.instruments.registry import DEVICE_DEFINITIONS


def test_sdk_enumerates_once_and_routes_exact_models(monkeypatch):
    calls = []

    def enumerate_resources(config):
        calls.append(config)
        return (
            SdkResource("USB0::1::2::D::INSTR", "Thorlabs", "PM100D", "D"),
            SdkResource("USB0::1::2::D2::INSTR", "Thorlabs", "PM100D2", "D2"),
            SdkResource("USB0::1::2::D3::INSTR", "Thorlabs", "PM100D3", "D3"),
        )

    for name in ("thorlabs.pm100d", "thorlabs.pm100d2"):
        monkeypatch.setitem(
            DEVICE_DEFINITIONS,
            name,
            replace(DEVICE_DEFINITIONS[name], discovery_enumerator=enumerate_resources),
        )
    configs = tuple(
        ConnectionConfig("ENUMERATION", name, "tlpmx", sdk_path="test-sdk.dll")
        for name in ("thorlabs.pm100d", "thorlabs.pm100d2")
    )
    results = VendorSdkDiscoveryProvider(configs).enumerate()
    assert len(calls) == 1
    assert [(c.config.adapter, c.config.expected_serial) for c in results] == [
        ("thorlabs.pm100d", "D"),
        ("thorlabs.pm100d2", "D2"),
    ]
    assert all(c.descriptor["model"] in {"PM100D", "PM100D2"} for c in results)
