"""NI-DAQmx reconnection uses the module enumerator without opening another channel."""

import pytest

from lab_control.application import connection_retry
from lab_control.application.acquisition_recovery import require_present
from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError

from .. import adapter


def test_waits_for_original_module_and_never_opens_a_different_one(tmp_path, monkeypatch, qtbot):
    cfg = ConnectionConfig("NIDAQMX::00000001", adapter.ID, "nidaqmx", expected_serial="00000001")
    present = {}
    observations = []
    opens = []

    class Driver:
        def modules(self):
            observations.append(tuple(present))
            return dict(present)

    def connect(config):
        opens.append(config.resource)
        return adapter.Adapter(config)

    monkeypatch.setattr(adapter, "Driver", Driver)
    monkeypatch.setattr(connection_retry, "retry_delay", lambda *args, **kwargs: 0.05)
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.sessions.factory = connect
        key = app.inventory.merge(DiscoveryCandidate(cfg, "configured"), "initial", adapter=cfg.adapter)["id"]
        with pytest.raises(DeviceError) as missing:
            app.connections.request(key, configure=False).result(3)
        assert missing.value.code == "device_not_present"
        present["00000002"] = "Other"
        qtbot.waitUntil(lambda: observations.count(("00000002",)) >= 2)
        assert app.connections.snapshots()[key]["phase"] == "waiting"
        assert opens == [cfg.resource]
        present["00000001"] = "Original"
        qtbot.waitUntil(lambda: app.connections.snapshots()[key]["phase"] == "online")
        assert app.sessions.sessions[key].identity.serial == cfg.expected_serial
        assert opens == [cfg.resource, cfg.resource]


def test_missing_driver_is_not_misreported_as_offline(monkeypatch):
    def missing():
        raise DeviceError("DAQmx unavailable", "driver_missing")

    monkeypatch.setattr(adapter, "Driver", missing)
    assert adapter.Discovery().enumerate() == ()
    with pytest.raises(DeviceError) as error:
        require_present(ConnectionConfig("NIDAQMX::00000001", adapter.ID, "nidaqmx"))
    assert error.value.code == "driver_missing"
