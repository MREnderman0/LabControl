"""USB/SDK discovery may expedite a pinned intent. Never use retained metadata as a sighting."""

from dataclasses import replace

import pytest

from lab_control.application import connection_retry
from lab_control.application.runtime import ApplicationRuntime
from lab_control.demo.instrument import SimulatedInstrument
from lab_control.discovery.presence import is_current, presence_label
from lab_control.discovery.providers import ConfiguredDiscoveryProvider, VendorSdkDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.devices.microchip_53100a import discovery
from lab_control.instruments.registry import DEVICE_DEFINITIONS


def register(app, cfg):
    identity = SimulatedInstrument(cfg).identify()
    row = app.inventory.merge(DiscoveryCandidate(cfg, "configured"), "prior", identity, cfg.adapter)
    return row["id"]


def test_usb_instance_rechecks_only_the_released_asset_with_an_intent(tmp_path, qtbot, monkeypatch):
    def config(serial):
        usb = rf"USB\VID_16D0&PID_05B8\SIM-{serial}"
        return ConnectionConfig(
            "USBPNP::" + usb, "microchip.53100a", "tserve", usb_instance_id=usb, expected_serial=serial
        )

    first, second = config("SIM-A"), config("SIM-B")
    devices = []
    monkeypatch.setattr(discovery, "enumerate_devices", lambda: tuple(devices))
    providers = ConfiguredDiscoveryProvider((first, second)), discovery.UsbDiscoveryProvider()
    opened = []
    busy = True

    def build(cfg):
        opened.append(cfg.expected_serial)
        if busy:
            raise DeviceError("owned by another application", "resource_busy")
        return SimulatedInstrument(cfg)

    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        key, other = register(app, first), register(app, second)
        app.sessions.factory = build
        app.discovery.probe = lambda *_: pytest.fail("enumeration must not open either endpoint")
        app.device_changes.enabled = True
        app.connections.discovery_exceptions[other] = second.adapter

        def scan(*configs, problem=0):
            devices[:] = [
                {"PNPDeviceID": cfg.usb_instance_id, "ConfigManagerErrorCode": problem} for cfg in configs
            ]
            return app.discovery.scan(providers).result(3)

        app.connections.discovered(scan(first, second))
        assert not app.connections.snapshots()
        with pytest.raises(DeviceError):
            app.connections.request(key, configure=False).result(3)
        assert app.connections.snapshots()[key]["phase"] == "blocked"
        assert "最近检查" in app.connections.snapshots()[key]["error"]
        app.connections.discovered(scan(second))
        app.connections.discovered(scan(first, problem=28))
        held = scan(first, second)
        app.leases.acquire("peer", (first.resource,), identified=True)
        try:
            app.connections.discovered(held)
            assert opened == ["SIM-A"] and app.leases.owner(first.resource) == "peer"
        finally:
            app.leases.release("peer")
        same = scan(first, second)
        app.connections.discovered(same)
        qtbot.waitUntil(lambda: len(opened) == 2 and not app.connections.snapshots()[key]["inFlight"])
        assert app.connections.snapshots()[key]["phase"] == "blocked"
        busy = False
        app.connections.discovered(same)
        assert not app.connections.snapshots()[key]["inFlight"]
        app.connections.discovered(scan(first, second))
        qtbot.waitUntil(lambda: app.connections.snapshots()[key]["phase"] == "online")
        assert opened == ["SIM-A"] * 3 and other not in app.sessions.sessions
        app.connections.disconnect(key).result(3)
        app.connections.discovered(scan(first, second))
        assert key not in app.connections.snapshots() and other not in app.connections.snapshots()


def test_sdk_history_does_not_count_as_a_current_serial(tmp_path, qtbot, monkeypatch):
    cfg = ConnectionConfig("PICO::SIM-A", "pico.6404e", "pico", sdk_path="mock.dll", expected_serial="SIM-A")
    resources = [cfg.resource]
    definition = replace(DEVICE_DEFINITIONS[cfg.adapter], discovery_enumerator=lambda _: tuple(resources))
    monkeypatch.setitem(DEVICE_DEFINITIONS, cfg.adapter, definition)
    monkeypatch.setattr(connection_retry, "retry_delay", lambda *args, **kwargs: 300)
    providers = ConfiguredDiscoveryProvider((cfg,)), VendorSdkDiscoveryProvider((cfg,))
    opened = []

    def build(config):
        opened.append(config.resource)
        if config.resource not in resources:
            raise DeviceError("SDK could not find the device", "device_not_present")
        return SimulatedInstrument(config)

    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        key = register(app, cfg)
        app.sessions.factory = build
        app.discovery.probe = lambda *_: pytest.fail("SDK enumeration attempted an open")
        old = app.discovery.scan(providers).result(3)
        resources.clear()
        with pytest.raises(DeviceError):
            app.connections.request(key, configure=False).result(3)
        intent = app.connections.intents[key]
        due = intent.due
        absent = app.discovery.scan(providers).result(3)
        app.connections.discovered(absent)
        app.connections.discovered(old)
        row = next(row for row in app.inventory.all() if row["id"] == key)
        assert not is_current(row) and presence_label(row) == "已配置，未枚举到"
        resources.append("PICO::SIM-B")
        app.connections.discovered(app.discovery.scan(providers).result(3))
        assert intent.due == due and opened == [cfg.resource]
        resources.append(cfg.resource)
        app.connections.discovered(app.discovery.scan(providers).result(3))
        qtbot.waitUntil(lambda: app.connections.snapshots()[key]["phase"] == "online")
        assert opened == [cfg.resource, cfg.resource]
        assert app.sessions.sessions[key].identity.serial == cfg.expected_serial
