import threading

import pytest

from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery.changes import Observations
from lab_control.discovery.service import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError, DeviceIdentity
from lab_control.transport.read_wait import acquisition_read_wait
from lab_control.transport.streams import SerialTransport


def test_diagnostics_distinguish_missing_provider_and_secondary_interface():
    from lab_control.ui.workspace.status import scan_notices

    notices, details = scan_notices(
        {
            "providers": {"sdk:tlpmx:hash": {"state": "error", "errorCode": "driver_missing"}},
            "items": [
                {"device_id": "a", "reason": "identified"},
                {"device_id": "a", "error": "late", "errorCode": "timeout"},
                {"device_id": "b", "error": "unreachable", "errorCode": "connection_failed"},
            ],
        }
    )
    assert "TLPMX" in notices[0].text and "备用接口" in notices[1].text
    assert "连接失败" in notices[2].text and "late" in details and "unreachable" in details


@pytest.mark.parametrize("fail_on", [1, 2])
def test_timeout_reconfigure_disconnect_is_recoverable(fail_on):
    class LostBridge:
        count = 0

        @property
        def timeout(self):
            return 3

        @timeout.setter
        def timeout(self, value):
            self.count += 1
            if self.count == fail_on:
                raise OSError("removed")

    wire = SerialTransport("COM20")
    wire.handle = LostBridge()
    with pytest.raises(DeviceError) as error, acquisition_read_wait(transport=wire):
        assert fail_on == 2
    assert error.value.code == "disconnected"


def test_startup_only_static_endpoint_reprobes_after_service_starts(tmp_path):
    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        cfg = ConnectionConfig("TCPIP0::192.0.2.10::1394::SOCKET", "keithley.2701")
        c = DiscoveryCandidate(cfg, "static_addresses", safe_scpi=True)
        app.discovery.providers = (Observations(c.source, (c,)),)
        app.discovery.on_enumeration = app.device_changes.observed
        app.discovery.on_complete = app.device_changes.resolved
        seen = []

        def probe(candidate):
            seen.append(candidate.config.resource)
            if len(seen) == 1:
                raise DeviceError("still starting", "timeout")
            return DeviceIdentity("KEITHLEY", "MODEL 2701", "TEST"), cfg.adapter

        app.discovery.probe = probe
        assert app.discovery.scan().result(5)["items"][0]["reason"] == "probe_failed"
        app.device_changes.poll()
        assert len(seen) == 1
        (endpoint,) = app.device_changes.retry_static
        app.device_changes.retry_static[endpoint] = (0, 0)
        app.device_changes.poll()
        assert seen == [cfg.resource, cfg.resource]
        assert not app.device_changes.retry_static


def test_slow_provider_cancel_and_no_duplicate_native_call(tmp_path):
    entered, release = threading.Event(), threading.Event()
    calls = []

    class Delayed:
        name = "delayed"

        def enumerate(self):
            calls.append(1)
            entered.set()
            release.wait(5)
            return ()

    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        delayed = Delayed()
        app.discovery.enumeration.timeout = 0.3
        try:
            scan = app.discovery.scan((delayed,))
            assert entered.wait(1)
            app.discovery.cancel()
            assert scan.result(1)["state"] == "cancelled"
            retry = app.discovery.scan((delayed, Observations("ok", ()))).result(2)
            assert retry["providers"]["ok"]["state"] == "success"
            assert retry["providers"]["delayed"]["errorCode"] in {"enumeration_timeout", "enumeration_busy"}
            assert calls == [1]
        finally:
            release.set()


def test_equivalent_instances_only_skipped_after_live_confirmation(tmp_path):
    identity = DeviceIdentity("KEYSIGHT TECHNOLOGIES", "E36313A", "TEST")
    descriptor = {"lxiIdentityKey": identity.key, "expectedIdentityKey": identity.key}
    candidates = tuple(
        DiscoveryCandidate(
            ConnectionConfig(f"TCPIP0::192.0.2.6::inst{i}::INSTR", "keysight.e36313a"),
            "lan",
            descriptor,
            safe_scpi=True,
        )
        for i in range(4)
    )
    calls = []

    def probe(c):
        calls.append(c.config.resource)
        if len(calls) == 5:
            raise DeviceError("instance busy", "timeout")
        return identity, c.config.adapter

    with ApplicationRuntime(root=tmp_path, hardware=False) as app:
        app.discovery.providers = (Observations("lan", candidates),)
        app.discovery.probe = probe
        app.discovery.scan().result(5)
        assert len(calls) == 4
        report = app.discovery.scan().result(5)
        assert len(calls) == 6
        assert sum(i["reason"] == "known_alias_skipped" for i in report["items"]) == 2
        (row,) = app.inventory.all()
        assert row["presenceState"] == "present"
        assert all(e["probeReason"] != "pending_probe" for e in row["candidates"].values())
