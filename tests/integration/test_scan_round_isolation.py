"""Enumeration lifetime and scan identifiers, with no driver calls."""

import sys
import tempfile
import threading
import time

import pytest

from lab_control.application.acquisition_recovery import require_present
from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery import native_worker
from lab_control.discovery.enumeration import Enumeration
from lab_control.discovery.providers import VendorSdkDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError


class Delayed:
    name = "delayed"

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def enumerate(self):
        self.calls += 1
        self.entered.set()
        self.release.wait(5)
        return (DiscoveryCandidate(ConnectionConfig("mock://late", transport="mock"), "configured"),)


def test_cancel_respects_current_id_and_never_adopts_cancelled_result(tmp_path):
    with ApplicationRuntime(hardware=False, root=tmp_path) as app:
        first = app.discovery.scan(()).result(2)
        driver = Delayed()
        try:
            scan = app.discovery.scan((driver,))
            current = app.discovery.progress["id"]
            assert current != first["id"] and driver.entered.wait(1)
            app.discovery.cancel(first["id"])
            assert not app.discovery.cancelled.is_set()
            app.discovery.cancel(current)
            assert scan.result(2)["state"] == "cancelled"
            retry = app.discovery.scan((driver,)).result(2)
            assert not retry["items"] and not app.inventory.all() and driver.calls == 1
            assert retry["providers"][driver.name]["errorCode"] == "enumeration_busy"
            assert retry["pendingEnumerations"] == [driver.name]
        finally:
            driver.release.set()
        deadline = time.monotonic() + 2
        while app.discovery.enumeration_active() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert app.discovery.scan((driver,)).result(2)["state"] == "complete"
        assert driver.calls == 2


def test_timeout_blocks_maintenance_but_not_shutdown(tmp_path):
    app = ApplicationRuntime(hardware=False, root=tmp_path)
    driver = Delayed()
    try:
        app.discovery.enumeration.timeout = 0.05
        report = app.discovery.scan((driver,)).result(2)
        assert report["providers"][driver.name]["errorCode"] == "enumeration_timeout"
        with pytest.raises(DeviceError) as exc:
            app.begin_maintenance()
        assert exc.value.code == "maintenance_busy"
        started = time.monotonic()
        app.close()
        assert time.monotonic() - started < 2.5
        assert app.discovery.enumeration_active()
    finally:
        driver.release.set()
        app.close()


def test_background_enumeration_prohibited_during_maintenance(tmp_path):
    with ApplicationRuntime(hardware=False, root=tmp_path) as app:
        app.begin_maintenance()
        driver = Delayed()
        try:
            ((_, _, error),) = app.discovery.enumeration.collect((driver,), threading.Event())
            assert error.code == "maintenance_busy" and not driver.calls
        finally:
            app.end_maintenance()


def test_native_metadata_worker_roundtrip_uses_no_devices(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    enumeration = Enumeration(1, isolate_native=True)
    try:
        sdk = VendorSdkDiscoveryProvider(())
        ((_, result, error),) = enumeration.collect((sdk,), threading.Event())
        assert error is None and result == ()
        assert not list(tmp_path.iterdir())
    finally:
        enumeration.close()


def test_stuck_native_metadata_worker_is_reaped_before_release(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    interpreter = native_worker.worker_command()[0]
    monkeypatch.setattr(
        native_worker, "worker_command", lambda: [interpreter, "-c", "import time;time.sleep(60)"]
    )
    enumeration = Enumeration(1, isolate_native=True)
    enumeration.timeout = 0.2
    try:
        ((_, _, error),) = enumeration.collect((VendorSdkDiscoveryProvider(()),), threading.Event())
        assert error.code == "enumeration_timeout"
    finally:
        enumeration.close()
    assert not enumeration.busy()
    assert not list(tmp_path.iterdir())


def test_frozen_worker_command_uses_dedicated_entry_without_source_reentry(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert native_worker.worker_command() == [sys.executable, "--enumeration-worker"]
    monkeypatch.delenv("LAB_CONTROL_ENUMERATION_DIR", raising=False)
    assert native_worker.main() == 2


def test_targeted_reconnect_runs_native_metadata_through_same_isolation(monkeypatch):
    config = ConnectionConfig("PICO::TEST", "pico.6404e", "pico", sdk_path="mock.dll", expected_serial="TEST")
    enumeration = Enumeration(1, isolate_native=True)
    attempts = []

    def isolated(request, stop, deadline):
        attempts.append(request)
        if len(attempts) == 1:
            raise DeviceError("timeout", "enumeration_timeout")
        return (DiscoveryCandidate(config, "sdk"),)

    monkeypatch.setattr(native_worker, "run_isolated", isolated)
    monkeypatch.setattr(
        VendorSdkDiscoveryProvider, "enumerate", lambda *_: pytest.fail("in-process driver call")
    )
    try:
        with pytest.raises(DeviceError) as exc:
            require_present(config, enumeration=enumeration)
        assert exc.value.code == "device_not_present"
        require_present(config, enumeration=enumeration)
        assert len(attempts) == 2 and all(r["recovery"] and r["kind"] == "sdk" for r in attempts)
    finally:
        enumeration.close()
