import pytest

from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.common.coremorrow_discovery import identify_serial_family
from lab_control.instruments.devices.coremorrow_e70_d3s_l.profile import ADAPTER_ID
from lab_control.instruments.devices.coremorrow_e70_d3s_l.tests.peer import Peer
from lab_control.instruments.devices.coremorrow_xmt.adapter import CoreMorrowXmtAdapter
from lab_control.instruments.devices.coremorrow_xmt.profile import profile as xmt_profile


def test_family_candidate_resolves_exact_model_without_writes(tmp_path, monkeypatch):
    p = Peer()
    config = ConnectionConfig("COM99", "coremorrow.xmt", "serial")
    identity = identify_serial_family(p, config)
    assert identity.model == "E70.D3S-L" and identity.serial == ""
    assert not p.writes
    with pytest.raises(DeviceError):
        CoreMorrowXmtAdapter(p, xmt_profile(), config).identify()
    with ApplicationRuntime(root=tmp_path, hardware=False) as runtime:
        monkeypatch.setattr("lab_control.application.runtime.transport_for", lambda *a: p)
        identity, adapter = runtime.probe(DiscoveryCandidate(config, "coremorrow_usb_serial"))
        assert adapter == ADAPTER_ID and identity.model == "E70.D3S-L"
        assert not p.writes and p.closed
