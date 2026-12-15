"""Protocol-level endpoint preservation for verified LAN relocation."""

from unittest.mock import MagicMock

import pytest

from lab_control.domain.connections import (
    ConnectionConfig,
    canonical_resource,
    network_host,
    replace_network_host,
)
from lab_control.domain.instruments import DeviceError, DeviceIdentity, ValidationError
from lab_control.instruments.registry import DEVICE_DEFINITIONS, build_scpi_adapter, default_transport_for


@pytest.mark.parametrize(
    ("resource", "host"),
    [
        ("TCPIP1::OLD.local::hislip0::INSTR", "old.local"),
        ("TCPIP::old.local", "old.local"),
        ("TCPIP0::192.0.2.8::inst1::INSTR", "192.0.2.8"),
        ("TCPIP0::192.0.2.8::1394::SOCKET", "192.0.2.8"),
        ("tcp://192.0.2.8:1394/", "192.0.2.8"),
        ("vicp://192.0.2.8:1861", "192.0.2.8"),
        ("kplusk://old.local:12000", "old.local"),
        ("192.0.2.8", "192.0.2.8"),
        ("192.0.2.8:12000", "192.0.2.8"),
        ("moku://[fe80::10%7]", "fe80::10%7"),
        ("TCPIP0::[fe80::10%7]::inst0::INSTR", "fe80::10%7"),
        ("TCPIP::[fe80::10%7]::5025::SOCKET", "fe80::10%7"),
    ],
)
def test_replacing_host_leaves_protocol_and_service_intact(resource, host):
    assert network_host(resource) == host
    changed = replace_network_host(resource, "192.0.2.21")
    assert network_host(changed) == "192.0.2.21"
    assert replace_network_host(changed, host).lower() == resource.lower()


@pytest.mark.parametrize(
    "value",
    [
        "COM10",
        "ASRL7::INSTR",
        "GPIB0::5::INSTR",
        "USB::1234::INSTR",
        "mock://192.0.2.1",
        "moku://[fe80::1",
        "tcp://admin@host:80",
        "vicp://host:70000",
        "tcp://foo/bar",
    ],
)
def test_no_host_migration_for_local_or_malformed_endpoints(value):
    assert not network_host(value)
    with pytest.raises(ValidationError):
        replace_network_host(value, "192.0.2.10")


@pytest.mark.parametrize("host", ["", "x:444", "other::inst0", "[bad]", "host/path", "host@peer"])
def test_replacement_cannot_smuggle_a_service_or_path(host):
    with pytest.raises(ValidationError):
        replace_network_host("tcp://192.0.2.1:5025", host)


def test_ipv6_socket_alias_and_transport_preserve_scope():
    address = "TCPIP::[fe80::10%7]::1394::SOCKET"
    assert canonical_resource(address) == canonical_resource("tcp://[fe80::10%7]:1394")
    wire = default_transport_for(ConnectionConfig(address, "keithley.2701", "tcp"), None)
    assert (wire.host, wire.port) == ("fe80::10%7", 1394)


def test_vicp_negotiation_never_drops_the_ipv6_scope():
    wire = MagicMock()
    wire.query.return_value = b"WARNING: CURRENT REMOTE CONTROL INTERFACE IS TCPIP."
    cfg = ConnectionConfig("TCPIP0::[fe80::11%7]::inst0::INSTR", "lecroy.9404m")
    adapter = build_scpi_adapter(cfg, wire)
    adapter.identity = DeviceIdentity("LECROY", "WAVERUNNER9404M", "TEST", "9.2.0")
    route = adapter.active_connection()
    assert route.resource == "vicp://[fe80::11%7]:1861" and route.expected_serial == "TEST"


@pytest.mark.parametrize(
    "key",
    [
        "gwinstek.gpd4303s",
        "ceyear.6362d",
        "pangu.kt616r",
        "microchip.53100a",
        "itech.it6322",
        "keithley.2231a",
        "keysight.3458a",
        "joinwit.jw8105",
    ],
)
def test_no_automatic_migration_of_authenticated_bridged_or_anonymous_assets(key):
    assert not DEVICE_DEFINITIONS[key].supports_network_relocation


def test_lan_eligible_models_only_use_read_only_identification():
    for d in DEVICE_DEFINITIONS.values():
        if d.supports_network_relocation:
            assert not d.discovery_enumeration_only and not d.discovery_connection_only_transports
            assert (
                d.discovery_lan_config
                or d.readonly_probe
                or (d.profile.identity_query == "*IDN?" and not d.adapter_type.connection_commands)
            )
    for key in ("ceyear.4959e", "liquid.moku_pro", "kplusk.fxe", "keithley.2701", "lecroy.9404m"):
        assert DEVICE_DEFINITIONS[key].supports_network_relocation


def test_a_stale_lan_endpoint_cannot_receive_serial_panel_preparation():
    wire = MagicMock()
    with pytest.raises(DeviceError) as exc:
        build_scpi_adapter(ConnectionConfig("TCPIP0::192.0.2.1::INSTR", "gwinstek.gpd4303s"), wire)
    assert exc.value.code == "invalid_parameter" and not wire.mock_calls
