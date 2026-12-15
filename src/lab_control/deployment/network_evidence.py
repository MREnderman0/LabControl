"""Read-only evidence for *local* LAN prerequisites, not instrument reachability."""

from __future__ import annotations

import configparser
import ipaddress
import ntpath
import sys

# ActiveStore contains effective profiles and user-named rules, including rules
# outside LabControl's group. Filter ports/application paths before traversing
# associations. Never export unrelated rules or their account identifiers.
FIREWALL_QUERY = r"""
try {
    $result.link_local=@(Get-NetIPAddress -AddressFamily IPv6 -ErrorAction SilentlyContinue |
        Where-Object {$_.AddressState -eq 'Preferred' -and $_.IPAddress -like 'fe80:*'} |
        Select-Object InterfaceIndex,PrefixLength)
    $result.link_routes=@(Get-NetRoute -AddressFamily IPv6 -ErrorAction SilentlyContinue |
        Where-Object {$_.DestinationPrefix -eq 'fe80::/64' -and $_.NextHop -eq '::'} |
        Select-Object -ExpandProperty InterfaceIndex)
} catch { $result.link_error=$_.Exception.Message }
try {
    $result.firewall_profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore | ForEach-Object {
        [pscustomobject]@{Name=$_.Name; Enabled=[string]$_.Enabled; AllowInboundRules=[string]$_.AllowInboundRules;
            DefaultOutboundAction=[string]$_.DefaultOutboundAction}
    })
    $enabled=@(Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True)
    $byId=@{}
    foreach($r in $enabled){$byId[$r.InstanceID]=$r}
    $dhcpRules=@()
    if($result.services | Where-Object {$_.Name -match '^Tftpd' -and $_.State -eq 'Running'}) {
        $dhcpRules=@($enabled | Where-Object {$_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow'} |
            Get-NetFirewallPortFilter |
            Where-Object {($_.Protocol -in @('UDP','17')) -and $_.LocalPort -contains '67'} |
            ForEach-Object {$byId[$_.InstanceID]})
    }
    $blocks=@($enabled | Where-Object {$_.Action -eq 'Block'} | Get-NetFirewallApplicationFilter |
        Where-Object {$_.Program -eq 'Any' -or $_.Program -match '(?:labcontrol|pythonw?|tftpd\w*)\.exe$'} |
        ForEach-Object {$byId[$_.InstanceID]})
    $selected=@($dhcpRules)+@($blocks)
    $result.firewall_limited=($selected.Count -gt 12)
    $result.firewall_rules=@($selected | Select-Object -First 12 | ForEach-Object {
        $r=$_; $port=$r|Get-NetFirewallPortFilter; $addr=$r|Get-NetFirewallAddressFilter
        $program=($r|Get-NetFirewallApplicationFilter).Program
        $security=$r|Get-NetFirewallSecurityFilter
        [pscustomobject]@{
            Direction=[string]$r.Direction; Action=[string]$r.Action; Profile=[string]$r.Profile
            Program=[Environment]::ExpandEnvironmentVariables([string]$program)
            Protocol=[string]$port.Protocol; LocalPort=@($port.LocalPort); RemotePort=@($port.RemotePort)
            InterfaceAlias=@(($r|Get-NetFirewallInterfaceFilter).InterfaceAlias)
            LocalAddress=@($addr.LocalAddress); RemoteAddress=@($addr.RemoteAddress)
            Service=($r|Get-NetFirewallServiceFilter).Service
            Restricted=([bool]($security.LocalUser -and $security.LocalUser -ne 'Any') -or
                [bool]($security.RemoteUser -and $security.RemoteUser -ne 'Any'))
            Active=($r.EnforcementStatus -contains 'Enforced')
        }
    })
} catch { $result.firewall_error=$_.Exception.Message }
"""


def _active(network):
    return [a for a in network.get("adapters", ()) if a.get("up") and a.get("ethernet")]


def _select(network, windows, host, source):
    adapters = _active(network)
    if source:
        adapters = [a for a in adapters if any(row["ip"] == source for row in a["addresses"])]
        if not adapters:
            return "missing", f"{host} 指定的本机地址 {source} 不可用", None
    try:
        target = ipaddress.ip_address(host)
    except ValueError:
        return "unknown", f"{host} 需要另行核对域名和路由", None
    if isinstance(target, ipaddress.IPv6Address):
        if not target.is_link_local or not target.scope_id:
            return "unknown", f"{host} 需要核对 IPv6 作用域和路由", None
        indices = {r["InterfaceIndex"] for r in windows.get("link_local", ())}
        matches = [
            a
            for a in adapters
            if str(a.get("index")) == target.scope_id
            and a.get("index") in indices
            and a["index"] in windows.get("link_routes", ())
        ]
        if len(matches) != 1 or source:
            return "unknown", f"{host} 未核实 IPv6 链路本地地址与接口绑定", None
        return "ok", f"{host} 使用链路本地接口 {matches[0]['name']}", matches[0]

    matches = [
        a
        for a in adapters
        if any(
            (not source or row["ip"] == source)
            and row.get("prefix") is not None
            and target in ipaddress.IPv4Network((row["ip"], row["prefix"]), strict=False)
            and row["ip"] != host
            for row in a["addresses"]
        )
    ]
    if not matches:
        return "unknown", f"{host} 未匹配直连网段，请核对路由", None
    names = "、".join(a["name"] for a in matches)
    # A subnet match alone is insufficient if a specific VPN or Wi-Fi route
    # supersedes it. Do not infer a winner when interface metrics are absent.
    paths = []
    for row in network.get("routes", ()):
        prefix = ipaddress.ip_network(row["DestinationPrefix"], strict=False)
        if prefix.prefixlen and target in prefix:
            paths.append((prefix.prefixlen, row))
    longest = max((n for n, _ in paths), default=0)
    winners = [row for n, row in paths if n == longest]
    if (
        len(matches) != 1
        or not winners
        or not all(
            r["InterfaceIndex"] == matches[0].get("index") and r["NextHop"] == "0.0.0.0" for r in winners
        )
    ):
        return "unknown", f"{host} 与 {names} 同网段，尚未确认唯一的直连路由", None
    return "ok", f"{host} 经 {names} 直连", matches[0]


def _routes(network, routes, windows):
    eligible = [a for a in _active(network) if a["addresses"]]
    if not _active(network) or (not eligible and not windows.get("link_local")):
        return "missing", "没有具有可用地址的已连接物理有线网口", []
    if not routes:
        return "unknown", "当前未指定网络设备，仅检查本机有线网口", eligible
    results = [_select(network, windows, host, source) for host, source in dict.fromkeys(routes)]
    results.sort(key=lambda r: ("missing", "unknown", "ok").index(r[0]))
    adapters = {a.get("index"): a for _, _, a in results if a}
    reason = "；".join(note for _, note, _ in results)
    return results[0][0], reason, list(adapters.values())


def network_status(network, routes):
    state, reason, _ = _routes(network, routes, {})
    return (
        state,
        reason + "；未进行网络通信",
    )


def _read_dhcp():
    from lab_control.discovery.dhcp import tftpd_config_path

    path = tftpd_config_path()
    if not path or not path.is_file() or path.stat().st_size > 1024**2:
        raise ValueError("找不到有效的 Tftpd64 配置文件")
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(path.read_text(encoding="utf-8-sig"))
    return parser["TFTPD32"], parser["DHCP"]


def _server(network, windows, required):
    from lab_control.domain.instruments import DeviceError

    services = [
        s
        for s in windows.get("services", ())
        if s.get("Name", "").casefold().startswith("tftpd") and s["State"].casefold() == "running"
    ]
    listeners = network.get("dhcp_listeners", ())
    if not services and not required:
        return "not_required", f"本机 UDP 67 监听者 {len(listeners)} 个，未要求部署本机 DHCP", None
    if len(services) != 1 or len(listeners) != 1:
        return "unknown", "不能将 UDP 67 监听者唯一对应到运行中的 Tftpd64 服务", None
    service, listener = services[0], listeners[0]
    if (
        not service.get("ProcessId")
        or listener["OwningProcess"] != service["ProcessId"]
        or not service.get("Binary")
    ):
        return "unknown", "UDP 67 监听进程与 Tftpd64 服务路径未核实", None
    try:
        app, pool = _read_dhcp()
        local, receive = app["LocalIP"], app["DHCP LocalIP"]
        subnet = ipaddress.IPv4Network(f"{local}/{pool['Mask']}", strict=False)
        start = ipaddress.IPv4Address(pool["IP_Pool"])
        size = int(pool["PoolSize"])
        if (
            int(app["Services"]) != 4
            or size <= 0
            or not subnet.network_address < start
            or start + size - 1 >= subnet.broadcast_address
            or start <= ipaddress.IPv4Address(local) <= start + size - 1
        ):
            return "unknown", "请核对 DHCP 服务模式、地址池和子网掩码", None
    except (KeyError, ValueError, OSError, configparser.Error, DeviceError):
        return "unknown", "未能读取有效的 Tftpd64 服务配置", None
    matches = [
        a
        for a in _active(network)
        if receive in {r["ip"] for r in a["addresses"]}
        and any(r["ip"] == local and r["prefix"] == subnet.prefixlen for r in a["addresses"])
    ]
    if len(matches) != 1 or listener["LocalAddress"] not in {"0.0.0.0", receive}:
        return "unknown", "DHCP 接收地址、监听地址和服务网段未匹配同一接口", None
    return "ok", f"Tftpd64 正在 {matches[0]['name']} 监听 UDP 67，地址池与服务网段匹配", (service, matches[0])


def _members(rule, key):
    value = rule.get(key, ())
    return [str(x).strip().casefold() for x in (value if isinstance(value, (list, tuple)) else [value])]


def _profile(network, adapter):
    names = {"0": "Public", "1": "Private", "2": "Domain", "DomainAuthenticated": "Domain"}
    active = {
        str(p["NetworkCategory"])
        for p in network.get("profiles", ())
        if p["InterfaceIndex"] == adapter.get("index")
    }
    if len(active) != 1:
        return ""
    name = active.pop()
    return names.get(name, name)


def _rule_applies(rule, profile, adapter):
    profiles = {s.strip() for s in str(rule.get("Profile", "")).casefold().split(",")}
    aliases = _members(rule, "InterfaceAlias")
    return (
        rule.get("Active") is True
        and ("any" in profiles or profile.casefold() in profiles)
        and ("any" in aliases or adapter["name"].casefold() in aliases)
    )


def _allows_server(rule, service, adapter):
    return (
        rule.get("Action") == "Allow"
        and rule.get("Direction") == "Inbound"
        and str(rule.get("Protocol")).upper() in {"UDP", "17"}
        and _members(rule, "LocalPort") == ["67"]
        and _members(rule, "RemotePort") == ["68"]
        and _members(rule, "InterfaceAlias") == [adapter["name"].casefold()]
        and _members(rule, "RemoteAddress") == ["any"]
        and _members(rule, "LocalAddress") == ["any"]
        and rule.get("Restricted") is False
        and str(rule.get("Service", "")).casefold() in {"any", service["Name"].casefold()}
        and ntpath.normcase(str(rule.get("Program", ""))) == ntpath.normcase(service["Binary"])
    )


def _firewall(network, windows, adapters, server):
    if windows.get("firewall_error") or "firewall_rules" not in windows or windows.get("firewall_limited"):
        return "unknown", "未取得完整的活动防火墙策略，请核对系统权限和规则范围"
    if not adapters and not server:
        return "unknown", "没有已核实的目标网口，无法选择防火墙配置文件"
    programs = {
        ntpath.normcase(sys.executable),
        ntpath.normcase(getattr(sys, "_base_executable", sys.executable)),
    }
    if server:
        programs.add(ntpath.normcase(server[0]["Binary"]))
        if server[1] not in adapters:
            adapters = [*adapters, server[1]]
    evidence = []
    for adapter in adapters:
        profile = _profile(network, adapter)
        policy: dict = next((p for p in windows.get("firewall_profiles", ()) if p.get("Name") == profile), {})
        if str(policy.get("Enabled")).lower() != "true" or policy.get("DefaultOutboundAction") != "Allow":
            return "unknown", f"{adapter['name']} 未核实活动防火墙配置及默认出站策略"
        rules = [r for r in windows["firewall_rules"] if _rule_applies(r, profile, adapter)]
        for r in rules:
            if r.get("Action") != "Block" or (r.get("Direction") == "Inbound" and not server):
                continue
            target = ntpath.normcase(str(r.get("Program", "")))
            if target in programs or (target == "any" and not r.get("Restricted")):
                return "unknown", f"{adapter['name']} 有可能相关的阻止规则，请核对适用范围"
        evidence.append(f"{adapter['name']} ({profile}) 默认允许出站")
        if server and adapter == server[1]:
            if str(policy.get("AllowInboundRules")).lower() != "true" or not any(
                _allows_server(r, server[0], adapter) for r in rules
            ):
                return (
                    "unknown",
                    f"{adapter['name']} 未核实匹配 Tftpd64 路径及接口的 UDP 67 入站规则（远端 68）",
                )
            evidence.append("已核实 Tftpd64 路径、接口及 UDP 67 入站规则（远端 68）")
    return "ok", "；".join(evidence)


def inspect_evidence(add, network, windows, routes, dhcp):
    """Project machine evidence only. No probing, DNS, packet tests or changes."""
    state, reason, adapters = _routes(network, routes, windows)
    add(
        "network",
        "实验网直连条件",
        state,
        reason + "；未进行网络通信，仪器响应需单独验证",
        "核对实验网口、本机地址和目标网段",
        required=bool(routes) or dhcp,
        requires_admin=True,
    )
    status, note, server = _server(network, windows, dhcp)
    add(
        "dhcp-state",
        "本机 DHCP 服务",
        status,
        note + "；未验证实际报文或其他 DHCP 服务",
        "核对服务进程、网口和地址池",
        required=dhcp,
        requires_admin=True,
    )
    if status == "unknown":
        fw, detail = "unknown", "尚未确认 DHCP 服务绑定，无法核实对应规则"
    elif routes and state != "ok":
        fw, detail = "unknown", "部分目标网口尚未核实，无法判断所有适用规则"
    else:
        fw, detail = _firewall(network, windows, adapters, server)
    add(
        "firewall",
        "防火墙默认策略与 DHCP 例外",
        fw,
        detail + "；未验证账户限定规则和实际报文",
        "核对活动配置文件、程序路径和规则范围",
        required=bool(dhcp or server or (routes and state == "ok")),
        requires_admin=True,
    )
