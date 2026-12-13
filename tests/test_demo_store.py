"""Offline mode and connection-state examples kept after retiring the demo shell."""

from lab_control.demo.store import DemoStore
from lab_control.domain.models import ConnectionState, LabMode


def test_store_filters_devices_by_mode() -> None:
    store = DemoStore()
    electronic_ids = {device.device_id for device in store.visible_devices()}
    assert "PM-01" not in electronic_ids
    store.set_mode(LabMode.OPTICAL)
    optical_ids = {device.device_id for device in store.visible_devices()}
    assert "PM-01" in optical_ids
    assert "SA-01" not in optical_ids


def test_store_connection_demo_updates_state() -> None:
    store = DemoStore()
    before = next(device for device in store.visible_devices() if device.device_id == "SG-01")
    assert before.connection_state is ConnectionState.CONNECTED
    store.toggle_connection("SG-01")
    after = next(device for device in store.visible_devices() if device.device_id == "SG-01")
    assert after.connection_state is ConnectionState.DISCONNECTED
