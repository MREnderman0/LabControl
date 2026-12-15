"""Local Ethernet, network selection and DHCP policy checks with stored observations only."""

import sys

import pytest

from lab_control.deployment.network_evidence import inspect_evidence, network_status


def ethernet(name, index, ip):
    return dict(name=name, index=index, up=True, ethernet=True, addresses=[dict(ip=ip, prefix=24)])


@pytest.fixture
def network():
    return dict(
        adapters=[ethernet("lab", 3, "192.0.2.1"), ethernet("other", 4, "198.51.100.1")],
        routes=[
            dict(DestinationPrefix="192.0.2.0/24", InterfaceIndex=3, NextHop="0.0.0.0"),
            dict(DestinationPrefix="198.51.100.0/24", InterfaceIndex=4, NextHop="0.0.0.0"),
            dict(DestinationPrefix="0.0.0.0/0", InterfaceIndex=4, NextHop="198.51.100.254"),
        ],
        dhcp_listeners=[dict(OwningProcess=9001, LocalAddress="0.0.0.0")],
        profiles=[dict(InterfaceIndex=3, NetworkCategory=0), dict(InterfaceIndex=4, NetworkCategory=1)],
    )


@pytest.fixture
def windows(tmp_path, monkeypatch):
    from lab_control.discovery import dhcp

    path = tmp_path / "tftpd.ini"
    path.write_text(
        "[TFTPD32]\nServices=4\nLocalIP=192.0.2.1\nDHCP LocalIP=192.0.2.1\n"
        "[DHCP]\nIP_Pool=192.0.2.10\nPoolSize=30\nMask=255.255.255.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dhcp, "tftpd_config_path", lambda: path)
    executable = r"C:\Tools\DHCP\tftpd64_svc.exe"
    return dict(
        services=[dict(Name="Tftpd32_svc", State="Running", ProcessId=9001, Binary=executable)],
        firewall_profiles=[
            dict(Name="Public", Enabled="True", AllowInboundRules="True", DefaultOutboundAction="Allow")
        ],
        firewall_rules=[
            dict(
                Name="custom name",
                Action="Allow",
                Direction="Inbound",
                Active=True,
                InterfaceAlias=["lab"],
                Profile="Private, Public",
                Protocol="UDP",
                LocalPort=["67"],
                RemotePort=["68"],
                Program=executable.lower(),
                Service="Any",
                Restricted=False,
                LocalAddress=["Any"],
                RemoteAddress=["Any"],
            )
        ],
        link_local=[dict(InterfaceIndex=3, PrefixLength=64)],
        link_routes=[3],
    )


def inspect(network, windows, routes=(("192.0.2.101", "192.0.2.1"), ("fe80::1234%3", "")), dhcp=False):
    items = {}

    def add(key, title, state, reason, action, **kw):
        items[key] = dict(state=state, reason=reason, **kw)

    inspect_evidence(add, network, windows, routes, dhcp)
    return items


def test_active_profile_scoped_service_and_direct_routes(network, windows):
    report = inspect(network, windows, dhcp=True)
    assert all(item["state"] == "ok" for item in report.values())
    assert "未进行网络通信" in report["network"]["reason"]
    assert "IPv6" in report["network"]["reason"] or "链路本地" in report["network"]["reason"]
    assert "UDP 67" in report["firewall"]["reason"]
    assert "未验证" in report["firewall"]["reason"]
    assert "Public" in report["firewall"]["reason"]


@pytest.mark.parametrize(
    "host,source,state",
    [
        ("192.0.2.4", "192.0.2.22", "missing"),
        ("192.0.2.4", "198.51.100.1", "unknown"),
        ("203.0.113.8", "", "unknown"),
        ("unresolved.invalid", "", "unknown"),
        ("fe80::42%4", "", "unknown"),
        ("fe80::42", "", "unknown"),
        ("192.0.2.1", "", "unknown"),
    ],
)
def test_unmatched_routes_are_not_green(network, windows, host, source, state):
    report = inspect(network, windows, [(host, source), ("192.0.2.10", "")])
    assert report["network"]["state"] == state
    assert report["firewall"]["state"] == "unknown"


def test_more_specific_route_overrides_subnet_and_source(network):
    routes = [("192.0.2.4", "192.0.2.1")]
    assert network_status(network, routes)[0] == "ok"
    network["routes"].append(dict(DestinationPrefix="192.0.2.4/32", InterfaceIndex=4, NextHop="198.51.100.3"))
    assert network_status(network, routes)[0] == "unknown"
    network["adapters"][0]["up"] = False
    assert network_status(network, routes)[0] == "missing"


@pytest.mark.parametrize(
    "changed",
    [
        dict(LocalPort=["68"]),
        dict(RemotePort=["67"]),
        dict(Direction="Outbound"),
        dict(Profile="Private"),
        dict(Protocol="TCP"),
        dict(Service="some-other-service"),
        dict(Program=r"C:\Old\tftpd64_svc.exe"),
        dict(InterfaceAlias=["other"]),
        dict(InterfaceAlias=["Any"]),
        dict(Restricted=True),
        dict(Active=False),
        dict(RemoteAddress=["192.0.2.104"]),
        dict(Action="Block"),
    ],
)
def test_rule_name_cannot_substitute_for_binding(network, windows, changed):
    windows["firewall_rules"][0].update(changed)
    assert inspect(network, windows)["firewall"]["state"] == "unknown"


def test_blocks_and_unreadable_policy_never_report_clearance(network, windows):
    rule = dict(windows["firewall_rules"][0], Action="Block", Direction="Outbound", Program=sys.executable)
    windows["firewall_rules"].append(rule)
    assert inspect(network, windows)["firewall"]["state"] == "unknown"
    windows["firewall_rules"].pop()
    windows["firewall_error"] = "denied"
    assert inspect(network, windows)["firewall"]["state"] == "unknown"
    del windows["firewall_error"]
    windows["firewall_profiles"][0]["DefaultOutboundAction"] = "Block"
    assert inspect(network, windows)["firewall"]["state"] == "unknown"


def test_wrong_owner_and_nonmatching_configuration(network, windows, monkeypatch):
    network["dhcp_listeners"][0]["OwningProcess"] = 9999
    report = inspect(network, windows, dhcp=True)
    assert report["dhcp-state"]["state"] == report["firewall"]["state"] == "unknown"
    network["dhcp_listeners"][0]["OwningProcess"] = 9001
    monkeypatch.setattr("lab_control.discovery.dhcp.tftpd_config_path", lambda: None)
    report = inspect(network, windows, dhcp=True)
    assert report["dhcp-state"]["state"] == report["firewall"]["state"] == "unknown"


def test_discovery_only_is_informational_and_no_service_is_required(network, windows):
    windows["services"] = []
    network["dhcp_listeners"] = []
    report = inspect(network, windows, routes=[])
    assert not any(r["required"] for r in report.values())
    assert report["dhcp-state"]["state"] == "not_required"
    assert report["network"]["state"] == "unknown"
    assert inspect(network, windows)["firewall"]["state"] == "ok"
    assert inspect(network, windows, dhcp=True)["dhcp-state"]["state"] == "unknown"
