#!/usr/bin/env python3
"""netincidentlab Classic CLI: a router console in the style most people learn on.

Port names like GigabitEthernet0/0, dotted masks, wildcard `network`
statements, `router ospf 1`, `R1>` / `enable` / `R1#`, IOS-style show output.
Underneath it's the same router: FRR does the routing and keeps the
configuration, so incidents, checks (`vtysh -c …`), capture and the canvas
work exactly as on any netincidentlab router. This program only translates:

  classic                        interactive console (opt.console: classic)
  classic -c "show ip int brief" run commands and exit (tests, scripts)

Names: ethN is GigabitEthernet0/(N-1), ethN.S its subinterface .S, and
loopbackN (a dummy interface, created by `interface LoopbackN`) is LoopbackN.

The help text, tips and messages are netincidentlab's own words. Commands and
output layouts follow the conventions network engineers expect. This is not
Cisco software and doesn't claim to be.
"""
from __future__ import annotations

import difflib
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time

import dhcp
import diagnose
import ios
import switch as eng  # the grammar engine (match, next_words, …) shared with the switch CLI

VTYSH = "/usr/bin/vtysh"
STARTUP = "/etc/frr/frr.conf"
TIP = "\033[36m"
BOLD, UNBOLD = "\033[1m", "\033[22m"
RESET = "\033[0m"
INTERACTIVE = False
SAVE_NOTE = ("Saving is switched off in these labs: your changes last until the lab is "
             "redeployed. `show startup-config` shows the lab's own starting config.")


def tip(*lines: str, rename: bool = True) -> None:
    if not INTERACTIVE:
        return
    for i, line in enumerate(lines):
        line = re.sub(r"`([^`]+)`", BOLD + r"\1" + UNBOLD, cisco_text(line) if rename else line)
        print(f"{TIP}  {'↳' if i == 0 else ' '} {line}{RESET}")


def sh(*args: str, timeout: float = 20) -> str:
    try:
        # own session: Ctrl-C / Ctrl-Z at the console reach only this program, not the command
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout + r.stderr


def vtysh(*cmds: str) -> str:
    args = [VTYSH]
    for c in cmds:
        args += ["-c", c]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=20, start_new_session=True,
                           env={**os.environ, "NETINCIDENTLAB_PLAIN": "1"})
    except (OSError, subprocess.SubprocessError):
        return "% The routing engine didn't answer."
    return (r.stdout + r.stderr).rstrip()


def jvtysh(cmd: str):
    try:
        return json.loads(vtysh(cmd) or "{}")
    except ValueError:
        return {}


def failed(out: str) -> bool:
    # FRR's refusals start with %, except a few that are plain sentences
    return any(l.startswith("%") or l.startswith(("Please remove", "Can't ", "Cannot ")) for l in out.splitlines())


# ---------- names: ethN <-> GigabitEthernet0/(N-1) ----------

def cisco(name: str, short: bool = False) -> str:
    m = re.match(r"^eth(\d+)(\.\d+)?$", name)
    if m and int(m[1]) >= 1:
        return f"{'Gi' if short else 'GigabitEthernet'}0/{int(m[1]) - 1}{m[2] or ''}"
    m = re.match(r"^loopback(\d+)$", name)
    if m:
        return f"{'Lo' if short else 'Loopback'}{m[1]}"
    return name


NAME_RE = re.compile(r"\b(eth(\d+)(\.\d+)?|loopback(\d+))\b")


def cisco_text(text: str) -> str:
    """Every ethN / loopbackN in FRR's output, as the Classic name."""
    return NAME_RE.sub(lambda m: cisco(m[0]), text)


GI = re.compile(r"^g(?:i(?:g(?:a(?:b(?:i(?:t(?:e(?:t(?:h(?:e(?:r(?:n(?:e(?:t)?)?)?)?)?)?)?)?)?)?)?)?)?)?"
                r"(\d+)/(\d+)(?:\.(\d+))?$", re.I)
LO = re.compile(r"^lo(?:o(?:p(?:b(?:a(?:c(?:k)?)?)?)?)?)?(\d+)$", re.I)


def frr_name(tok: str) -> str | None:
    """GigabitEthernet0/0, gi0/0, g0/0.10, Loopback0, lo0, eth1 → FRR/Linux name (or None)."""
    m = GI.match(tok)
    if m:
        if m[1] != "0":
            return None
        return f"eth{int(m[2]) + 1}" + (f".{m[3]}" if m[3] else "")
    m = LO.match(tok)
    if m:
        return f"loopback{int(m[1])}"
    if re.match(r"^eth\d+(\.\d+)?$", tok):
        return tok
    return None


_KCACHE: list = [0.0, {}]


def kernel_ifaces() -> dict[str, dict]:
    """{name: ip -j -d link entry} for lab ports, subinterfaces and loopbacks (cached 1 s)."""
    if time.time() - _KCACHE[0] < 1:
        return _KCACHE[1]
    try:
        data = json.loads(sh("ip", "-j", "-d", "link", "show") or "[]")
    except ValueError:
        return {}
    _KCACHE[:] = [time.time(), {i["ifname"]: i for i in data if re.match(r"^(eth\d+(\.\d+)?|loopback\d+)$", i.get("ifname", ""))
                                and i["ifname"] != "eth0"}]
    return _KCACHE[1]


def iface_key(name: str):
    m = re.match(r"^(eth|loopback)(\d+)(?:\.(\d+))?$", name)
    return (m[1] == "eth", int(m[2]), int(m[3] or 0)) if m else (True, 999, 0)


def ports() -> list[str]:
    return sorted(kernel_ifaces(), key=iface_key)


def uptime_minutes() -> int:
    """Minutes since this router started (its first process), not the PC's uptime."""
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        with open("/proc/1/stat") as f:
            start = int(f.read().rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        return int((up - start) // 60)
    except (OSError, ValueError, IndexError):
        return 0


def mask(plen: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{plen}").netmask)


def wildcard(plen: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{plen}").hostmask)


def dotted(prefix: str) -> str:
    """10.0.0.0/8 -> '10.0.0.0 255.0.0.0'."""
    a, _, l = prefix.partition("/")
    return f"{a} {mask(int(l or 32))}"


# ---------- placeholders for the grammar engine ----------

def v_cif(t):  # an interface that exists (or a loopback, which `interface` creates)
    n = frr_name(t)
    return n if n and (n in kernel_ifaces() or n.startswith("loopback")) else None


def v_newif(t):  # `interface X`: existing, a loopback, or a subinterface of an existing port
    n = frr_name(t)
    if not n:
        return None
    if n in kernel_ifaces() or n.startswith("loopback"):
        return n
    parent = n.split(".")[0]
    return n if "." in n and parent in kernel_ifaces() and 1 <= int(n.split(".")[1]) <= 4094 else None


def v_ip(t):
    return ios._ip(t)


def v_mask(t):
    return ios._mask_len(t)


def v_wild(t):
    return ios._wildcard_len(t)


def v_area(t):
    if t.isdigit() and int(t) <= 4294967295:
        return t
    return t if ios._ip(t) else None


def v_num(lo, hi):
    return lambda t: int(t) if t.isdigit() and lo <= int(t) <= hi else None


eng.EXTRA_VALUES.update({
    "<cif>": v_cif, "<newif>": v_newif, "<ip>": v_ip, "<mask>": v_mask, "<wild>": v_wild,
    "<area>": v_area, "<proc>": v_num(1, 65535), "<as>": v_num(1, 4294967295),
    "<cost>": v_num(1, 65535), "<sec>": v_num(1, 65535), "<prio>": v_num(0, 255),
    "<vid>": v_num(1, 4094), "<count>": v_num(1, 100000), "<kbps>": v_num(1, 100000000),
    "<dist>": v_num(1, 255), "<host>": lambda t: t,
    "<days>": v_num(0, 365), "<hours>": v_num(0, 23), "<mins>": v_num(0, 59),
    "<pool>": lambda t: t if dhcp.NAME_OK.match(t) else None,
    "<slash>": lambda t: int(t[1:]) if re.match(r"^/\d+$", t) and int(t[1:]) <= 32 else None,
    "<domain>": lambda t: t if dhcp.DOMAIN_OK.match(t) else None,
})
eng.PLACE_HELP.update({
    "<cif>": "GigabitEthernet0/0, Loopback0, …  an interface", "<newif>": "GigabitEthernet0/0, Loopback0, Gi0/0.10, …",
    "<ip>": "A.B.C.D  an IP address", "<mask>": "A.B.C.D  a mask, e.g. 255.255.255.0",
    "<wild>": "A.B.C.D  a wildcard (inverted mask), e.g. 0.0.0.255", "<area>": "<0-4294967295> or A.B.C.D  OSPF area",
    "<proc>": "<1-65535>  process ID", "<as>": "<1-4294967295>  AS number", "<cost>": "<1-65535>  cost",
    "<sec>": "<1-65535>  seconds", "<prio>": "<0-255>  priority", "<count>": "<1-100000>  how many",
    "<kbps>": "<1-100000000>  kilobits per second", "<dist>": "<1-255>  administrative distance",
    "<host>": "WORD  address or name",
    "<days>": "<0-365>  days", "<hours>": "<0-23>  hours", "<mins>": "<0-59>  minutes",
    "<pool>": "WORD  the pool's name", "<slash>": "/nn  the mask as a length, e.g. /24",
    "<domain>": "NAME  a domain name, e.g. lab.local",
})


# ---------- the session ----------

class Done(Exception):
    pass


class CtrlZ(Exception):
    """Ctrl-Z at the console: back to the main prompt, like `end`."""


class Session:
    def __init__(self, privileged: bool = False):
        self.mode = "exec" if privileged else "user"
        self.ctx = None          # FRR interface name in config-if / config-subif
        self.frr: list[str] = []  # FRR node lines for modes we pass straight through (router bgp …)
        self.host = self._hostname()
        self.ok = True           # false once a command was refused (exit code of `classic -c`)

    @staticmethod
    def _hostname() -> str:
        for line in vtysh("show running-config").splitlines():
            if line.startswith("hostname "):
                return line.split(None, 1)[1].strip()
        return os.uname().nodename

    def prompt(self) -> str:
        if self.mode == "user":
            return f"{self.host}>"
        if self.mode == "exec":
            return f"{self.host}#"
        name = {"frr": "config-router", "config-dhcp": "dhcp-config"}.get(self.mode, self.mode)
        return f"{self.host}({name})#"

    def ctx_lines(self) -> list[str]:
        if self.mode in ("config-if", "config-subif"):
            return [f"interface {self.ctx}"]
        if self.mode == "config-router":
            return ["router ospf"]
        if self.mode == "frr":
            return list(self.frr)
        return []

    def conf(self, *lines: str, ctx: list[str] | None = None) -> bool:
        """Run config lines in FRR, in this mode's context. Prints FRR's complaint, if any."""
        out = vtysh("configure terminal", *(self.ctx_lines() if ctx is None else ctx), *lines)
        if failed(out) or out:
            print(cisco_text(out))
        if failed(out):
            explain_frr(out)
            self.ok = False
            return False
        return True

    def cmds(self, mode: str | None = None):
        return MODES[mode or self.mode]

    # --- exec ---
    def enable(self, a):
        self.mode = "exec"

    def disable(self, a):
        self.mode = "user"

    def noop(self, a):
        pass

    def leave(self, a):
        raise Done

    def conf_t(self, a):
        print("Enter configuration commands, one per line.  End with Ctrl-Z.")
        self.mode = "config"

    def write(self, a):
        print("% Not saved.")
        tip(SAVE_NOTE)

    def show_run(self, a):
        print(render(vtysh("show running-config"), live=True))

    def show_run_if(self, a):
        text = render(vtysh("show running-config"), live=True)
        want = f"interface {cisco(a[0])}"
        block, on = [], False
        for line in text.splitlines():
            if line == want:
                on = True
            elif on and not line.startswith(" "):
                break
            if on:
                block.append(line)
        print("Building configuration...\n")
        print(f"Current configuration : {len(chr(10).join(block)) + 1} bytes\n!")
        print("\n".join(block or [want]) + "\nend")

    def show_startup(self, a):
        try:
            with open(STARTUP) as f:
                print(render(f.read(), live=False, startup=True))
        except OSError:
            print("% There's no startup configuration.")

    def show_ip_brief(self, a):
        cfg = frr_blocks(vtysh("show running-config"))
        print(f"{'Interface':<27}{'IP-Address':<16}{'OK?':<4}{'Method':<7}{'Status':<22}Protocol")
        addrs = addresses()
        for n, i in sorted(kernel_ifaces().items(), key=lambda kv: iface_key(kv[0])):
            a4 = addrs.get(n, [])
            status, proto = link_state(n, i, cfg)
            print(f"{cisco(n):<27}{(a4[0].split('/')[0] if a4 else 'unassigned'):<16}"
                  f"{('YES' if a4 else 'NO'):<4}{('manual' if a4 else 'unset'):<7}{status:<22}{proto}")

    def show_interfaces(self, a):
        cfg = frr_blocks(vtysh("show running-config"))
        names = [a[0]] if a else sorted(kernel_ifaces(), key=iface_key)
        stats = {i["ifname"]: i for i in json.loads(sh("ip", "-j", "-s", "-d", "link", "show") or "[]")}
        addrs = addresses()
        for n in names:
            i = stats.get(n)
            if not i:
                print(f"% {cisco(n)} doesn't exist yet.")
                continue
            status, proto = link_state(n, i, cfg)
            desc = next((l[len("description "):] for l in cfg.get(f"interface {n}", []) if l.startswith("description ")), "")
            kind = "Loopback" if n.startswith("loopback") else "virtual Ethernet (lab cable)"
            print(f"{cisco(n)} is {status}, line protocol is {proto}")
            print(f"  Hardware is {kind}, address is {eng.cisco_mac(i.get('address', '0' * 12))}")
            if desc:
                print(f"  Description: {desc}")
            for x in addrs.get(n, []):
                print(f"  Internet address is {x}")
            vlan = (i.get("linkinfo") or {}).get("info_data", {}).get("id")
            if vlan:
                print(f"  Encapsulation 802.1Q Virtual LAN, Vlan ID  {vlan}.")
            print(f"  MTU {i.get('mtu', 1500)} bytes")
            s = i.get("stats64") or i.get("stats") or {}
            rx, tx = s.get("rx", {}), s.get("tx", {})
            print(f"     {rx.get('packets', 0)} packets input, {rx.get('bytes', 0)} bytes, "
                  f"{rx.get('dropped', 0)} dropped")
            print(f"     {rx.get('errors', 0)} input errors")
            print(f"     {tx.get('packets', 0)} packets output, {tx.get('bytes', 0)} bytes, "
                  f"{tx.get('dropped', 0)} dropped")
            print(f"     {tx.get('errors', 0)} output errors")

    def frr_show(self, cmd: str, live: list[str] | None = None):
        out = vtysh(cmd)
        print(cisco_text(out))
        if live:
            live_tips(live, out)

    def show_route(self, a):
        if a:
            return self.frr_show(f"show ip route {a[0]}")
        out = vtysh("show ip route")
        gw = re.search(r"^\S*>\S* 0\.0\.0\.0/0 .*?via (\S+?),", out, re.M)
        head, sep, rest = out.partition("\n\n")
        last = f"Gateway of last resort is {gw[1]} to network 0.0.0.0" if gw else "Gateway of last resort is not set"
        print(cisco_text(f"{head}\n\n{last}\n\n{rest}" if sep else out))
        live_tips(["show", "ip", "route"], out)

    def show_protocols(self, a):
        rows = ios.ip_protocols()
        if not rows:
            tip("No routing protocol is running yet. Start one with `router ospf 1`.")
        for r in rows:
            r = r.replace('Routing Protocol is "ospf"', 'Routing Protocol is "ospf 1"')
            m = re.match(r"^(\s+)(\d+\.\d+\.\d+\.\d+)/(\d+) area (\S+)$", r)
            if m:  # Routing for Networks: wildcard style
                r = f"{m[1]}{m[2]} {wildcard(int(m[3]))} area {m[4]}"
            print(cisco_text(r))

    def show_ospf(self, a):
        self.frr_show("show ip ospf")

    def show_ospf_nbr(self, a):
        data = jvtysh("show ip ospf neighbor json").get("neighbors", {})
        print(f"\n{'Neighbor ID':<16}{'Pri':>3}   {'State':<16}{'Dead Time':<12}{'Address':<16}Interface")
        for rid, lst in sorted(data.items(), key=lambda kv: [int(x) for x in kv[0].split(".")]):
            for nb in lst if isinstance(lst, list) else [lst]:
                state = nb.get("nbrState", "?").upper().replace("\\", "")
                dead = int(nb.get("routerDeadIntervalTimerDueMsec", 0) / 1000)
                iface = (nb.get("ifaceName") or "").split(":")[0]
                print(f"{rid:<16}{nb.get('nbrPriority', 0):>3}   {state:<16}"
                      f"{time.strftime('%H:%M:%S', time.gmtime(dead)):<12}{nb.get('ifaceAddress', ''):<16}"
                      f"{cisco(iface)}")
        live_tips(["show", "ip", "ospf", "neighbor"], vtysh("show ip ospf neighbor"))

    def show_ospf_if(self, a):
        cmd = "show ip ospf interface" + (f" {a[0]}" if a else "")
        self.frr_show(cmd, ["show", "ip", "ospf", "interface"] + ([a[0]] if a else []))

    def show_ospf_if_brief(self, a):
        data = jvtysh("show ip ospf interface json").get("interfaces", {})
        print(f"{'Interface':<11}{'PID':<5}{'Area':<16}{'IP Address/Mask':<20}{'Cost':<6}{'State':<6}Nbrs F/C")
        for n, i in sorted(data.items(), key=lambda kv: iface_key(kv[0])):
            if not i.get("ospfEnabled", True) or "ipAddress" not in i:
                continue
            area = i.get("area", "0.0.0.0")
            area = str(int(ipaddress.IPv4Address(area))) if ios._ip(area) else area
            state = {"DROther": "DROTH", "Backup": "BDR", "Point-To-Point": "P2P", "Loopback": "LOOP"}.get(
                i.get("state", ""), i.get("state", "")[:5].upper())
            print(f"{cisco(n, short=True):<11}{'1':<5}{area:<16}"
                  f"{i['ipAddress'] + '/' + str(i.get('ipAddressPrefixlen', '')):<20}{i.get('cost', ''):<6}"
                  f"{state:<6}{i.get('nbrAdjacentCount', 0)}/{i.get('nbrCount', 0)}")

    def show_ospf_db(self, a):
        self.frr_show("show ip ospf database")

    def show_bgp(self, a):
        self.frr_show("show ip bgp")

    def show_bgp_sum(self, a):
        self.frr_show("show ip bgp summary")

    def show_arp(self, a):
        for r in ios.arp():
            print(cisco_text(r))

    def show_clock(self, a):
        print("\n".join(ios.clock()))

    def show_version(self, a):
        frr = next((l for l in vtysh("show version").splitlines() if l.startswith("FRRouting")), "FRR")
        mins = uptime_minutes()
        print("Network Incidents Lab router, Classic CLI")
        print(f"Routing engine: {frr}")
        print(f"{self.host} uptime is {mins // 60} hours, {mins % 60} minutes")
        print(f"{len([p for p in kernel_ifaces() if p.startswith('eth') and '.' not in p])} Gigabit Ethernet interfaces")
        tip("This isn't any vendor's software: it's FRR with a console in the classic style. "
            "`show running-config` shows its configuration.")

    def ping(self, a):
        ping(a[0], 5, None)

    def ping_repeat(self, a):
        ping(a[0], a[1], None)

    def ping_source(self, a):
        ping(a[0], 5, a[1])

    def traceroute(self, a):
        traceroute(a[0])

    def clear_ospf(self, a):
        out = vtysh("clear ip ospf process")
        print(cisco_text(out) if out else "")

    def clear_arp(self, a):
        sh("ip", "neigh", "flush", "all")

    # --- config ---
    def hostname(self, a):
        if self.conf(f"hostname {a[0]}", ctx=[]):
            self.host = a[0]

    def interface(self, a):
        n = a[0]
        if n.startswith("loopback") and n not in kernel_ifaces():
            sh("ip", "link", "add", n, "type", "dummy")
            sh("ip", "link", "set", n, "up")
            _KCACHE[0] = 0
        self.mode, self.ctx = ("config-subif" if "." in n else "config-if"), n

    def no_interface(self, a):
        n = a[0]
        if not (n.startswith("loopback") or "." in n):
            print("% Physical interfaces can't be removed.")
            self.ok = False
            return
        sh("ip", "link", "del", n)  # FRR forgets an interface only once it's gone from the kernel
        _KCACHE[0] = 0
        for _ in range(20):
            out = vtysh("configure terminal", f"no interface {n}")
            if not failed(out):
                break
            time.sleep(0.1)

    def route(self, a):
        self._route(a, "")

    def no_route(self, a):
        self._route(a, "no ")

    def _route(self, a, no):
        ip, plen, rest = a[0], a[1], a[2:]
        net = ipaddress.IPv4Network(f"{ip}/{plen}", strict=False)
        if str(net.network_address) != ip:
            print("% Inconsistent address and mask")
            tip(f"The address must be the network itself: {net.network_address} {mask(plen)}.")
            return
        self.conf(no + " ".join(["ip route", str(net)] + [str(x) for x in rest]), ctx=[])

    def router_ospf(self, a):
        if self.conf("router ospf", ctx=[]):
            self.mode = "config-router"

    def no_router_ospf(self, a):
        self.conf("no router ospf", ctx=[])

    def router_bgp(self, a):
        if self.conf(f"router bgp {a[0]}", ctx=[]):
            self.mode, self.frr = "frr", [f"router bgp {a[0]}"]

    def ip_routing(self, a):
        pass  # always on

    def no_ip_routing(self, a):
        print("% Not available here.")
        tip("Routing is always on for lab routers. To stop traffic, shut an interface or unplug a cable.")

    def default_gw(self, a):
        print("% Not used on a router.")
        tip(f"Routers use a default route instead: `ip route 0.0.0.0 0.0.0.0 {a[0]}`.")

    def end(self, a):
        self.mode, self.ctx, self.frr = "exec", None, []

    def up(self, a):
        if self.mode == "config":
            self.mode = "exec"
        elif self.mode == "frr" and len(self.frr) > 1:
            self.frr.pop()
        else:
            self.mode, self.ctx, self.frr = "config", None, []

    # --- interface ---
    def need_vlan(self) -> bool:
        if self.mode == "config-subif" and self.ctx not in kernel_ifaces():
            print("% This subinterface has no VLAN yet.")
            tip(f"Set its VLAN first: `encapsulation dot1Q <vlan>` (e.g. `encapsulation dot1Q {self.ctx.split('.')[1]}`).")
            return True
        return False

    def ip_address(self, a):
        if self.need_vlan():
            return
        new = f"{a[0]}/{a[1]}"
        try:
            ipaddress.IPv4Interface(new)
        except ValueError:
            print("% Bad address")
            return
        net = ipaddress.IPv4Interface(new).network
        if a[1] < 31 and ipaddress.IPv4Address(a[0]) in (net.network_address, net.broadcast_address):
            print("% That's the network's own address or its broadcast address, not one for a device.")
            tip(f"In {net}, devices use {net.network_address + 1} to {net.broadcast_address - 1}.")
            return
        old = [x for x in configured_addrs(self.ctx) if x != new]
        secondary = len(a) > 2
        lines = ([] if secondary else [f"no ip address {x}" for x in old[:1]]) + [f"ip address {new}"]
        if self.conf(*lines):
            dhcp.refresh()  # a relay on this interface sends from its address

    def no_ip_address(self, a):
        addrs = configured_addrs(self.ctx)
        if a:
            addrs = [x for x in addrs if x == f"{a[0]}/{a[1]}"]
        if addrs:
            if self.conf(*[f"no ip address {x}" for x in addrs]):
                dhcp.refresh()

    def encapsulation(self, a):
        if self.mode != "config-subif":
            print("% Encapsulation goes on a subinterface.")
            tip(f"Create one under this port, e.g. `interface {cisco(self.ctx)}.{a[0]}`, then `encapsulation dot1Q {a[0]}`.")
            return
        parent, have = self.ctx.split(".")[0], kernel_ifaces().get(self.ctx)
        if have and (have.get("linkinfo") or {}).get("info_data", {}).get("id") == a[0]:
            return
        if have:
            sh("ip", "link", "del", self.ctx)
        out = sh("ip", "link", "add", "link", parent, "name", self.ctx, "type", "vlan", "id", str(a[0]))
        if out.strip():
            print(f"% Couldn't create it: {out.strip()}")
            return
        sh("ip", "link", "set", self.ctx, "up")
        _KCACHE[0] = 0

    def ospf_area(self, a):
        self.conf(f"ip ospf area {a[1]}")

    def no_ospf_area(self, a):
        self.conf("no ip ospf area")

    # --- router ospf ---
    def router_id(self, a):
        self.conf(f"ospf router-id {a[0]}")
        tip("A new router ID takes effect after `clear ip ospf process` (at the main prompt).")

    def no_router_id(self, a):
        self.conf("no ospf router-id")

    def network(self, a):
        self._network(a, "")

    def no_network(self, a):
        self._network(a, "no ")

    def _network(self, a, no):
        net = ipaddress.IPv4Network(f"{a[0]}/{a[1]}", strict=False)
        self.conf(f"{no}network {net} area {a[2]}")

    def passive(self, a):
        self.conf("ip ospf passive", ctx=[f"interface {a[0]}"])

    def no_passive(self, a):
        self.conf("no ip ospf passive", ctx=[f"interface {a[0]}"])

    # --- DHCP: netincidentlab's own server and relay (learn/dhcp.py), not part of FRR ---
    def _dhcp(self, change) -> bool:
        m = dhcp.load()
        try:
            change(m)
        except dhcp.Refused as e:
            print("% " + re.sub(r"`([^`]+)`", r"\1", str(e)))
            self.ok = False
            return False
        dhcp.save(m)
        return True

    def dhcp_pool(self, a):
        if self._dhcp(lambda m: dhcp.pool(m, a[0])):
            self.mode, self.ctx = "config-dhcp", a[0]

    def no_dhcp_pool(self, a):
        m = dhcp.load()
        if a[0] not in m["pools"]:
            print(f"% There's no pool called {a[0]}.")
            self.ok = False
            return
        self._dhcp(lambda m: m["pools"].pop(a[0]))

    def dhcp_exclude(self, a):
        self._dhcp(lambda m: dhcp.exclude(m, a[0], a[1] if len(a) > 1 else None))

    def no_dhcp_exclude(self, a):
        self._dhcp(lambda m: dhcp.exclude(m, a[0], a[1] if len(a) > 1 else None, no=True))

    def helper(self, a):
        self._dhcp(lambda m: dhcp.helper(m, self.ctx, a[0]))
        if not dhcp.iface_addrs().get(self.ctx):
            tip("This interface has no address yet. Relayed requests carry it (so the server knows "
                "which pool to use), so the relay starts once it has one.")

    def no_helper(self, a):
        if a:
            self._dhcp(lambda m: dhcp.helper(m, self.ctx, a[0], no=True))
        else:
            self._dhcp(lambda m: m["helpers"].pop(self.ctx, None))

    def dhcp_network(self, a):
        self._dhcp(lambda m: dhcp.set_network(m, self.ctx, a[0], a[1]))

    def _pool_set(self, key, value):
        self._dhcp(lambda m: dhcp.pool(m, self.ctx).__setitem__(key, value))

    def dhcp_routers(self, a):
        self._pool_set("routers", list(dict.fromkeys(a)))

    def dhcp_dns(self, a):
        self._pool_set("dns", list(dict.fromkeys(a)))

    def dhcp_domain(self, a):
        self._pool_set("domain", a[0] if a else None)

    def dhcp_lease(self, a):
        self._dhcp(lambda m: dhcp.set_lease(m, self.ctx, *a))

    def dhcp_lease_infinite(self, a):
        self._pool_set("lease", None)

    def dhcp_lease_default(self, a):
        self._pool_set("lease", dhcp.DEFAULT_LEASE)

    def show_dhcp_binding(self, a):
        rows = dhcp.show_binding()
        for r in rows:
            print(r)
        pools = dhcp.load()["pools"]
        if len(rows) == 1 and pools:
            tip("Nothing leased yet. A host asks when it starts. To make one ask again, run "
                "`udhcpc -i eth1 -q` in its console (eth1: its port to this network).", rename=False)
        elif len(rows) == 1:
            tip("This router gives out no addresses: it has no DHCP pool. `ip dhcp pool NAME` creates one.")
        dhcp_log_tip()

    def show_dhcp_pool(self, a):
        rows = dhcp.show_pool()
        if not rows:
            print("% No DHCP pools here.")
            relays = dhcp.load()["helpers"]
            if relays:
                tip("This router relays requests elsewhere: " + "; ".join(
                    f"{cisco(n)} → {', '.join(h)}" for n, h in relays.items()) + ".")
            else:
                tip("`ip dhcp pool NAME` (in config mode) creates one.")
            return
        for r in rows:
            print(cisco_text(r))
        dhcp_log_tip()

    def clear_dhcp(self, a):
        n = dhcp.clear(a[0] if a else None)
        if a and not n:
            print(f"% {a[0]} isn't leased.")


def dhcp_log_tip() -> None:
    seen = dhcp.unanswered()
    if seen:
        tip("Recently the DHCP server couldn't answer: " + "; ".join(seen) + ".")


def same(line_fmt: str):
    """A command FRR spells the same way: send it as typed (args filled in)."""
    def fn(sess: Session, a):
        sess.conf(line_fmt.format(*a))
    return fn


S = Session
SHOW = [
    ("show running-config", S.show_run, "Current configuration"),
    ("show running-config interface <cif>", S.show_run_if, "One interface's configuration"),
    ("show startup-config", S.show_startup, "The lab's starting configuration"),
    ("show ip interface brief", S.show_ip_brief, "Interfaces: address and up/down"),
    ("show interfaces", S.show_interfaces, "Interface details and counters"),
    ("show interfaces <cif>", S.show_interfaces, "One interface's details and counters"),
    ("show ip route", S.show_route, "The routing table"),
    ("show ip route <ip>", S.show_route, "The route used for one address"),
    ("show ip route connected", lambda s, a: s.frr_show("show ip route connected"), "Directly connected networks"),
    ("show ip route static", lambda s, a: s.frr_show("show ip route static"), "Static routes"),
    ("show ip route ospf", lambda s, a: s.frr_show("show ip route ospf"), "Routes learned by OSPF"),
    ("show ip route bgp", lambda s, a: s.frr_show("show ip route bgp"), "Routes learned by BGP"),
    ("show ip protocols", S.show_protocols, "Routing protocols running here"),
    ("show ip dhcp binding", S.show_dhcp_binding, "Addresses this router's DHCP server has given out"),
    ("show ip dhcp pool", S.show_dhcp_pool, "DHCP pools: networks, settings, how full"),
    ("show ip ospf", S.show_ospf, "OSPF overview"),
    ("show ip ospf neighbor", S.show_ospf_nbr, "OSPF neighbors"),
    ("show ip ospf interface", S.show_ospf_if, "OSPF on each interface"),
    ("show ip ospf interface <cif>", S.show_ospf_if, "OSPF on one interface"),
    ("show ip ospf interface brief", S.show_ospf_if_brief, "OSPF interfaces, one line each"),
    ("show ip ospf database", S.show_ospf_db, "The OSPF link-state database"),
    ("show ip bgp", S.show_bgp, "The BGP table"),
    ("show ip bgp summary", S.show_bgp_sum, "BGP neighbors"),
    ("show arp", S.show_arp, "IP to MAC addresses this router knows"),
    ("show ip arp", S.show_arp, "IP to MAC addresses this router knows"),
    ("show clock", S.show_clock, "The time"),
    ("show version", S.show_version, "What this router is"),
]
USER = SHOW + [
    ("enable", S.enable, "Privileged mode (configuration and more)"),
    ("ping <host>", S.ping, "Send echo messages"),
    ("ping <host> repeat <count>", S.ping_repeat, "Send this many"),
    ("ping <host> source <cif>", S.ping_source, "Send from this interface's address"),
    ("traceroute <host>", S.traceroute, "Trace the route to a host"),
    ("terminal length <count>", S.noop, "Lines per page (no paging here)"),
    ("exit", S.leave, "Close the console"),
    ("logout", S.leave, "Close the console"),
    ("quit", S.leave, "Close the console"),
]
EXEC = USER + [
    ("configure terminal", S.conf_t, "Enter configuration mode"),
    ("disable", S.disable, "Back to user mode"),
    ("copy running-config startup-config", S.write, "Save the configuration"),
    ("write memory", S.write, "Save the configuration"),
    ("write", S.write, "Save the configuration"),
    ("clear ip ospf process", S.clear_ospf, "Restart OSPF (new router ID, fresh adjacencies)"),
    ("clear arp-cache", S.clear_arp, "Forget learned MAC addresses"),
    ("clear ip dhcp binding *", S.clear_dhcp, "Forget every DHCP lease"),
    ("clear ip dhcp binding <ip>", S.clear_dhcp, "Forget one DHCP lease"),
    ("end", S.noop, "Already at the main prompt"),
]
CONFIG = [
    ("hostname <word>", S.hostname, "Set the router's name"),
    ("interface <newif>", S.interface, "Configure an interface (Loopback and subinterfaces are created)"),
    ("no interface <newif>", S.no_interface, "Remove a loopback or subinterface"),
    ("ip route <ip> <mask> <ip>", S.route, "Static route via a next hop"),
    ("ip route <ip> <mask> <ip> <dist>", S.route, "Static route with an administrative distance"),
    ("ip route <ip> <mask> <cif>", S.route, "Static route out of an interface"),
    ("ip route <ip> <mask> <cif> <ip>", S.route, "Static route out of an interface, via a next hop"),
    ("no ip route <ip> <mask> <ip>", S.no_route, "Remove a static route"),
    ("no ip route <ip> <mask> <ip> <dist>", S.no_route, "Remove a static route"),
    ("no ip route <ip> <mask> <cif>", S.no_route, "Remove a static route"),
    ("no ip route <ip> <mask> <cif> <ip>", S.no_route, "Remove a static route"),
    ("router ospf <proc>", S.router_ospf, "Configure OSPF"),
    ("router ospf", S.router_ospf, "Configure OSPF (process 1)"),
    ("no router ospf <proc>", S.no_router_ospf, "Remove OSPF"),
    ("router bgp <as>", S.router_bgp, "Configure BGP"),
    ("ip dhcp pool <pool>", S.dhcp_pool, "Set up a DHCP pool: addresses to give out"),
    ("no ip dhcp pool <pool>", S.no_dhcp_pool, "Remove a DHCP pool"),
    ("ip dhcp excluded-address <ip>", S.dhcp_exclude, "An address DHCP must never give out"),
    ("ip dhcp excluded-address <ip> <ip>", S.dhcp_exclude, "A range DHCP must never give out"),
    ("no ip dhcp excluded-address <ip>", S.no_dhcp_exclude, "Remove that exclusion"),
    ("no ip dhcp excluded-address <ip> <ip>", S.no_dhcp_exclude, "Remove that exclusion"),
    ("ip routing", S.ip_routing, "Route between interfaces (always on)"),
    ("no ip routing", S.no_ip_routing, "Stop routing"),
    ("ip default-gateway <ip>", S.default_gw, "Default gateway (for hosts and switches)"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to the main prompt"),
]
IF_MODE = [
    ("ip address <ip> <mask>", S.ip_address, "Set the interface's address"),
    ("ip address <ip> <mask> secondary", S.ip_address, "Add another address"),
    ("no ip address", S.no_ip_address, "Remove the addresses"),
    ("no ip address <ip> <mask>", S.no_ip_address, "Remove one address"),
    ("shutdown", same("shutdown"), "Turn the interface off"),
    ("no shutdown", same("no shutdown"), "Turn the interface on"),
    ("description <line>", same("description {}"), "A note about this interface"),
    ("no description", same("no description"), "Remove the note"),
    ("bandwidth <kbps>", same("bandwidth {}"), "Bandwidth OSPF uses for its cost"),
    ("no bandwidth", same("no bandwidth"), "Default bandwidth"),
    ("ip ospf cost <cost>", same("ip ospf cost {}"), "OSPF cost of this link"),
    ("no ip ospf cost", same("no ip ospf cost"), "Default OSPF cost"),
    ("ip ospf hello-interval <sec>", same("ip ospf hello-interval {}"), "Seconds between hellos"),
    ("no ip ospf hello-interval", same("no ip ospf hello-interval"), "Default (10 s)"),
    ("ip ospf dead-interval <sec>", same("ip ospf dead-interval {}"), "Seconds without hellos before a neighbor is down"),
    ("no ip ospf dead-interval", same("no ip ospf dead-interval"), "Default (4 × hello)"),
    ("ip ospf priority <prio>", same("ip ospf priority {}"), "DR election priority (0 = never DR)"),
    ("no ip ospf priority", same("no ip ospf priority"), "Default priority (1)"),
    ("ip ospf network point-to-point", same("ip ospf network point-to-point"), "No DR election on this link"),
    ("ip ospf network broadcast", same("ip ospf network broadcast"), "DR election (Ethernet default)"),
    ("no ip ospf network", same("no ip ospf network"), "Default network type"),
    ("ip ospf passive", same("ip ospf passive"), "No hellos on this interface (same as passive-interface)"),
    ("no ip ospf passive", same("no ip ospf passive"), "Hellos on this interface again"),
    ("ip ospf <proc> area <area>", S.ospf_area, "Run OSPF on this interface, in this area"),
    ("no ip ospf <proc> area <area>", S.no_ospf_area, "Stop OSPF on this interface"),
    ("encapsulation dot1q <vid>", S.encapsulation, "The VLAN of this subinterface (802.1Q tag)"),
    ("ip helper-address <ip>", S.helper, "Relay DHCP requests from this network to that server"),
    ("no ip helper-address <ip>", S.no_helper, "Stop relaying to that server"),
    ("no ip helper-address", S.no_helper, "Stop relaying DHCP requests"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
DHCP_MODE = [
    ("network <ip> <mask>", S.dhcp_network, "The network this pool gives addresses in"),
    ("network <ip> <slash>", S.dhcp_network, "The same, mask as a length (/24)"),
    ("no network", lambda s, a: s._pool_set("network", None), "Remove the network"),
    ("default-router <ip>", S.dhcp_routers, "The gateway hosts get"),
    ("default-router <ip> <ip>", S.dhcp_routers, "Two gateways"),
    ("no default-router", lambda s, a: s._pool_set("routers", []), "Hosts get no gateway"),
    ("dns-server <ip>", S.dhcp_dns, "The DNS server hosts get"),
    ("dns-server <ip> <ip>", S.dhcp_dns, "Two DNS servers"),
    ("dns-server <ip> <ip> <ip>", S.dhcp_dns, "Three DNS servers"),
    ("no dns-server", lambda s, a: s._pool_set("dns", []), "Hosts get no DNS server"),
    ("domain-name <domain>", S.dhcp_domain, "The domain name hosts get"),
    ("no domain-name", S.dhcp_domain, "No domain name"),
    ("lease <days>", S.dhcp_lease, "How long an address is lent (days)"),
    ("lease <days> <hours>", S.dhcp_lease, "Days and hours"),
    ("lease <days> <hours> <mins>", S.dhcp_lease, "Days, hours and minutes"),
    ("lease infinite", S.dhcp_lease_infinite, "Lend addresses forever"),
    ("no lease", S.dhcp_lease_default, "The default lease (1 day)"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
ROUTER_MODE = [
    ("router-id <ip>", S.router_id, "This router's OSPF ID"),
    ("no router-id", S.no_router_id, "Pick the ID automatically"),
    ("network <ip> <wild> area <area>", S.network, "Run OSPF on interfaces in this range"),
    ("no network <ip> <wild> area <area>", S.no_network, "Stop that"),
    ("passive-interface <cif>", S.passive, "Advertise this interface's network, but send no hellos on it"),
    ("no passive-interface <cif>", S.no_passive, "Hellos on this interface again"),
    ("passive-interface default", same("passive-interface default"), "Passive everywhere unless told otherwise"),
    ("no passive-interface default", same("no passive-interface default"), "Hellos everywhere again"),
    ("default-information originate", same("default-information originate"), "Advertise this router's default route"),
    ("default-information originate always", same("default-information originate always"), "Advertise a default route, even without one"),
    ("no default-information originate", same("no default-information originate"), "Stop advertising the default route"),
    ("auto-cost reference-bandwidth <kbps>", same("auto-cost reference-bandwidth {}"), "Bandwidth (Mbit/s) that has cost 1"),
    ("area <area> stub", same("area {} stub"), "Make this area a stub area"),
    ("no area <area> stub", same("no area {} stub"), "Normal area again"),
    ("redistribute connected", same("redistribute connected"), "Advertise connected networks"),
    ("redistribute connected subnets", same("redistribute connected"), "Advertise connected networks"),
    ("redistribute static", same("redistribute static"), "Advertise static routes"),
    ("redistribute static subnets", same("redistribute static"), "Advertise static routes"),
    ("no redistribute connected", same("no redistribute connected"), "Stop advertising connected networks"),
    ("no redistribute static", same("no redistribute static"), "Stop advertising static routes"),
    ("log-adjacency-changes", S.noop, "Log neighbor changes (always on)"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
MODES = {"user": USER, "exec": EXEC, "config": CONFIG, "config-if": IF_MODE, "config-subif": IF_MODE,
         "config-router": ROUTER_MODE, "config-dhcp": DHCP_MODE, "frr": [("end", S.end, "Back to the main prompt"), ("exit", S.up, "Back one level")]}


# ---------- reading FRR's configuration ----------

def frr_blocks(text: str) -> dict[str, list[str]]:
    out, cur = {}, None
    for line in text.splitlines():
        if not line.strip() or line.startswith("!"):
            continue
        if line.startswith(" "):
            if cur:
                out[cur].append(line.strip())
        elif line.strip() in ("exit", "end"):
            cur = None
        else:
            cur = line.strip()
            out.setdefault(cur, [])
    return out


def configured_addrs(n: str) -> list[str]:
    return [l.split()[2] for l in frr_blocks(vtysh("show running-config")).get(f"interface {n}", [])
            if l.startswith("ip address ")]


def addresses() -> dict[str, list[str]]:
    out = {}
    try:
        data = json.loads(sh("ip", "-j", "addr", "show") or "[]")
    except ValueError:
        return out
    for i in data:
        out[i["ifname"]] = [f"{a['local']}/{a['prefixlen']}" for a in i.get("addr_info", [])
                            if a.get("family") == "inet"]
    return out


def link_state(n: str, i: dict, cfg: dict) -> tuple[str, str]:
    if "shutdown" in cfg.get(f"interface {n}", []):
        return "administratively down", "down"
    flags = i.get("flags", [])
    if "UP" in flags and "LOWER_UP" in flags:
        return "up", "up"
    return "down", "down"


TOP_SKIP = re.compile(r"^(frr (version|defaults)|log |domainname |service |(no )?ip forwarding|"
                      r"no ipv6 forwarding|line vty|Building configuration|Current configuration|hostname )")


def dhcp_config(startup: bool) -> tuple[list[str], dict[str, list[str]]]:
    """The DHCP part of the configuration: now (live), or the lab's starting file."""
    if not startup:
        return dhcp.config_lines()
    try:
        with open(dhcp.STARTUP) as f:
            text = f.read()
    except OSError:
        return [], {}
    r = dhcp.Lines(model=dhcp.empty(), dry=True)
    for line in text.splitlines():
        try:
            r.run(line)
        except (dhcp.Refused, ValueError):
            pass
    return dhcp.config_lines(r.m)


def render(text: str, live: bool, startup: bool = False) -> str:
    """FRR's configuration, written the classic way."""
    blocks = frr_blocks(text)
    host = next((l.split(None, 1)[1] for l in text.splitlines() if l.startswith("hostname ")), "Router")
    out = ["!", f"hostname {host}", "!"]
    dtop, dif = dhcp_config(startup)
    out += dtop
    passive = []
    names = sorted({k.split()[1] for k in blocks if k.startswith("interface ")} |
                   (set(kernel_ifaces()) if live else set()), key=iface_key)
    kern = kernel_ifaces() if live else {}
    for n in names:
        lines = blocks.get(f"interface {n}", [])
        out.append(f"interface {cisco(n)}")
        vid = ((kern.get(n) or {}).get("linkinfo") or {}).get("info_data", {}).get("id")
        if vid:
            out.append(f" encapsulation dot1Q {vid}")
        addrs = [l for l in lines if l.startswith("ip address ")]
        for l in lines:
            if l.startswith("description "):
                out.append(f" {l}")
        for k, l in enumerate(addrs):
            out.append(f" ip address {dotted(l.split()[2])}" + (" secondary" if k else ""))
        if not addrs:
            out.append(" no ip address")
        out += [" " + l for l in dif.get(n, [])]
        for l in lines:
            if l.startswith(("ip address ", "description ")):
                continue
            if l == "ip ospf passive":
                passive.append(n)
            elif l.startswith("ip ospf area "):
                out.append(f" ip ospf 1 area {l.split()[-1]}")
            else:
                out.append(" " + cisco_text(l))
        out.append("!")
    for k, lines in blocks.items():
        if k == "router ospf":
            out.append("router ospf 1")
            for l in lines:
                m = re.match(r"^network (\S+)/(\d+) area (\S+)$", l)
                if l.startswith("ospf router-id "):
                    out.append(f" router-id {l.split()[-1]}")
                elif m:
                    out.append(f" network {m[1]} {wildcard(int(m[2]))} area {m[3]}")
                else:
                    out.append(" " + cisco_text(l))
            out += [f" passive-interface {cisco(n)}" for n in passive]
            out.append("!")
        elif k.startswith("router bgp "):
            out.append(k)
            for l in lines:
                m = re.match(r"^network (\S+/\d+)$", l)
                out.append(f" network {dotted(m[1]).replace(' ', ' mask ')}" if m else " " + cisco_text(l))
            out.append("!")
    if passive and "router ospf" not in blocks:
        out += ["router ospf 1"] + [f" passive-interface {cisco(n)}" for n in passive] + ["!"]
    routes = []
    for k, lines in blocks.items():  # everything else FRR has: route-maps, access-lists, static routes …
        if k.startswith(("interface ", "router ospf", "router bgp ")) or TOP_SKIP.match(k):
            continue
        m = re.match(r"^ip route (\S+/\d+) (.*)$", k)
        if m:
            routes.append(f"ip route {dotted(m[1])} {cisco_text(m[2])}")
            continue
        out.append(cisco_text(k))
        out += [" " + cisco_text(l) for l in lines]
        if lines:
            out.append("!")
    out += routes + ([] if out[-1] == "!" else ["!"]) + ["end"]
    body = "\n".join(out)
    head = "" if startup else "Building configuration...\n\n"
    return f"{head}Current configuration : {len(body)} bytes\n{body}"


# ---------- ping / traceroute, classic style ----------

def ping(host: str, count: int, src: str | None) -> None:
    args = ["/bin/ping", "-c", "1", "-W", "2", "-s", "72"]
    if src:
        a = addresses().get(src, [])
        if not a:
            print(f"% {cisco(src)} has no address to send from.")
            return
        args += ["-I", a[0].split("/")[0]]
    print("Type escape sequence to abort.")
    print(f"Sending {count}, 100-byte ICMP Echos to {host}, timeout is 2 seconds:")
    if src:
        print(f"Packet sent with a source address of {addresses()[src][0].split('/')[0]}")
    ok, times, marks = 0, [], ""
    try:
        for _ in range(count):
            out = sh(*args, host, timeout=5)
            m = re.search(r"time=([\d.]+) ms", out)
            if m:
                ok += 1
                times.append(float(m[1]))
                mark = "!"
            elif re.search(r"unreachable", out, re.I):
                mark = "U"
            else:
                mark = "."
            marks += mark
            print(mark, end="", flush=True)
            if len(marks) % 70 == 0:
                print()
    except KeyboardInterrupt:
        pass
    print()
    sent = len(marks)
    line = f"Success rate is {int(100 * ok / sent) if sent else 0} percent ({ok}/{sent})"
    if times:
        line += f", round-trip min/avg/max = {round(min(times))}/{round(sum(times) / len(times))}/{round(max(times))} ms"
    print(line)
    if ok == 0 and ios._ip(host):
        try:
            tips = diagnose.ping_failed(host)
        except Exception:
            tips = []
        if tips:
            tip(*tips)


def traceroute(host: str) -> None:
    print("Type escape sequence to abort.")
    print(f"Tracing the route to {host}\n")
    try:
        p = subprocess.Popen(["/usr/bin/traceroute", "-n", "-q", "3", "-w", "2", host],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            m = re.match(r"^\s*(\d+)\s+(.*)$", line.rstrip())
            if not m:
                if "unknown host" in line or "bad address" in line.lower():
                    print(f"% Unrecognized host or address.")
                continue
            parts = m[2].split()
            addr = next((x for x in parts if ios._ip(x)), None)
            times = [f"{round(float(x))} msec" if x != "*" else "*"
                     for x, nxt in zip(parts, parts[1:] + [""]) if x == "*" or (nxt == "ms" and re.match(r"^[\d.]+$", x))]
            print(f"  {m[1]} {addr or ''} {' '.join(times)}".rstrip())
        p.wait()
    except KeyboardInterrupt:
        p.kill()
        print()


# ---------- live tips (reused from the learning shell) ----------

def live_tips(words: list[str], output: str) -> None:
    try:
        tips = diagnose.after(words, output)
    except Exception:
        tips = []
    # Loopbacks have no neighbors: OSPF tips about missing hellos there are noise.
    tips = [t for t in tips if not re.search(r"\bloopback\d+\b", t)]
    if tips:
        tip(*tips)


def explain_frr(out: str) -> None:
    for line in out.splitlines():
        if "Please remove all ip ospf area" in line or "Please remove all network commands" in line:
            tip("Use one way of putting interfaces in OSPF: either `network … area` under `router ospf 1`, "
                "or `ip ospf 1 area …` on the interfaces, not both.")
            return


# ---------- running a line ----------

SPACED = re.compile(r"\b(g(?:i(?:g(?:a(?:b(?:i(?:t(?:e(?:t(?:h(?:e(?:r(?:n(?:e(?:t)?)?)?)?)?)?)?)?)?)?)?)?)?)?|"
                    r"lo(?:o(?:p(?:b(?:a(?:c(?:k)?)?)?)?)?)?)\s+(\d+(?:/\d+)*(?:\.\d+)?)\b", re.I)


def normalize(raw: str) -> str:
    """`interface gigabitEthernet 0/0` -> `interface gigabitEthernet0/0`."""
    return SPACED.sub(lambda m: m[1] + m[2], raw)


def frr_pass(sess: Session, raw: str) -> bool | None:
    """In BGP and other FRR-only modes: send the line to FRR as it is (names translated)."""
    if sess.mode != "frr":
        return None
    line = NAME_IN.sub(lambda m: frr_name(m[0]) or m[0], raw.strip())
    line = re.sub(r"^(\s*(?:no\s+)?network\s+\d+\.\d+\.\d+\.\d+)\s+mask\s+(\d+\.\d+\.\d+\.\d+)$",
                  lambda m: f"{m[1]}/{ios._mask_len(m[2])}" if ios._mask_len(m[2]) is not None else m[0], line)
    out = vtysh("configure terminal", *sess.frr, line)
    if any(e in out for e in ("% Unknown command", "% Command incomplete", "% Ambiguous command")):
        return None
    if out:
        print(cisco_text(out))
    if failed(out):
        return False
    if line.startswith("address-family"):
        sess.frr.append(line)
    elif line.startswith("exit-address-family") and len(sess.frr) > 1:
        sess.frr.pop()
    return True


NAME_IN = re.compile(r"\b(?:g(?:i\w*)?\d+/\d+(?:\.\d+)?|lo(?:o\w*)?\d+)\b", re.I)


def execute(sess: Session, line: str, show_caret: bool = True) -> bool:
    raw = normalize(line.rstrip())
    if not raw.strip() or raw.strip().startswith("!"):
        return True
    toks = raw.split()
    if raw.endswith("?"):
        body = raw[:-1]
        cmds = sess.cmds()
        if sess.mode not in ("user", "exec") and toks[0].lower() == "do":
            cmds, body = EXEC, body.split(None, 1)[1] if len(body.split()) > 1 else ""
        words = (eng.next_words(cmds, body.split(), "") if body.endswith(" ") or not body
                 else eng.next_words(cmds, body.split()[:-1], body.split()[-1]))
        if not words:
            print("% Unrecognized command")
        for w, h in words:
            print(f"  {w:<26} {h}")
        REFILL[0] = raw[:-1] if INTERACTIVE else ""
        return True
    if sess.mode not in ("user", "exec") and toks[0].lower() == "do" and len(toks) > 1:
        saved = sess.mode, sess.ctx, list(sess.frr)
        sess.mode = "exec"
        try:
            return execute(sess, " ".join(toks[1:]), show_caret=False)
        finally:
            if sess.mode == "exec":
                sess.mode, sess.ctx, sess.frr = saved
    # sub-modes fall back to config commands, like the real thing
    tries = [sess.mode] + (["config"] if sess.mode in ("config-if", "config-subif", "config-router", "config-dhcp", "frr")
                           else [])
    first = None
    for i, mode in enumerate(tries):
        r = eng.match(MODES[mode], toks)
        if r[0] == "ok":
            _, pat, args, fn = r
            if i:  # a config command from a sub-mode leaves the sub-mode
                sess.mode, sess.ctx, sess.frr = "config", None, []
            sess.ok = True
            fn(sess, args)
            return sess.ok
        if first is None:
            first = r
    passed = frr_pass(sess, raw)
    if passed is not None:
        return passed
    r = first
    if r[0] == "ambiguous":
        print(f'% Ambiguous command:  "{raw.strip()}"')
        cands = sorted({p.split()[r[1]] for p, _, _ in sess.cmds()
                        if len(p.split()) > r[1] and p.split()[r[1]].startswith(toks[r[1]].lower())})
        tip(f"`{toks[r[1]]}` could be: {', '.join(cands)}. Type a few more letters.")
    elif r[0] == "incomplete":
        print("% Incomplete command.")
        words = [w for w, _ in eng.next_words(sess.cmds(), toks, "") if w != "<cr>"]
        if words:
            tip(f"What can come next: {', '.join(words[:8])}. Or type `{raw.strip()} ?`")
    else:
        pos = r[1]
        if show_caret and INTERACTIVE:
            col = len(sess.prompt()) + len(" ".join(toks[:pos])) + (1 if pos else 0)
            print(" " * col + "^")
        print("% Invalid input detected at '^' marker.")
        advise(sess, toks, pos, r[2])
    return False


def advise(sess: Session, toks: list[str], pos: int, expected: list[str]) -> None:
    word = toks[pos] if pos < len(toks) else ""
    cands = [w for w, _ in eng.next_words(sess.cmds(), toks[:pos], "")
             if w != "<cr>" and w not in eng.PLACE_HELP.values()]
    if sess.mode not in ("user", "exec") and pos == 0 and "show".startswith(toks[0].lower()) and len(toks[0]) >= 2:
        tip(f"`show` commands run at the main prompt. From here, put `do` in front: `do {' '.join(toks)}`")
        return
    close = difflib.get_close_matches(word.lower(), cands, n=1, cutoff=0.6)
    if close:
        tip(f"Did you mean `{' '.join(toks[:pos] + [close[0]] + toks[pos + 1:])}` ?")
        return
    if any(e in ("<cif>", "<newif>") for e in expected):
        names = ", ".join(cisco(p) for p in ports())
        tip(f"Interfaces on this router: {names}. Loopbacks (`Loopback0`) and subinterfaces "
            f"(`GigabitEthernet0/0.10`) are created when you configure them.")
        return
    if any(e == "<mask>" for e in expected):
        tip("A mask looks like 255.255.255.0 (all the 1 bits first).")
        return
    if any(e == "<wild>" for e in expected):
        tip("`network` takes a wildcard, the mask inverted: 0.0.0.255 for a /24.")
        return
    if sess.mode == "user" and eng.match(EXEC, toks)[0] == "ok":
        tip("That needs privileged mode: type `enable` first.")
        return
    if sess.mode in ("user", "exec") and any(eng.match(MODES[m], toks)[0] == "ok"
                                              for m in ("config", "config-if", "config-router")):
        tip("That's a configuration command: type `configure terminal` first.")
        return
    if sess.mode == "config" and eng.match(IF_MODE, toks)[0] == "ok":
        tip("That goes under an interface: `interface GigabitEthernet0/0` first, then this command.")
        return
    if sess.mode == "config" and eng.match(ROUTER_MODE, toks)[0] == "ok":
        tip("That goes under OSPF: `router ospf 1` first, then this command.")
        return
    if sess.mode == "config" and eng.match(DHCP_MODE, toks)[0] == "ok":
        tip("That goes in a DHCP pool: `ip dhcp pool NAME` first, then this command.")
        return
    other = ios.tip(" ".join(toks))
    if other and not other[0].startswith("That's the Cisco way") and "Classic CLI" not in other[0]:
        tip(*other)
        return
    if cands:
        tip(f"What can come here: {', '.join(cands[:10])}")


# ---------- interactive ----------

REFILL = [""]  # the line to give back after `?` help

BANNER = (f"{TIP}Lab router · Classic CLI · Type ? for help. Tips appear under mistakes. "
          f"Underneath, the routing engine is FRR.{RESET}")


def interactive() -> None:
    global INTERACTIVE
    INTERACTIVE = True
    eng.INTERACTIVE = True
    import readline
    sess = Session()

    def complete(text, state):
        buf = readline.get_line_buffer()
        toks = buf[:readline.get_begidx()].split()
        cmds = sess.cmds()
        if sess.mode not in ("user", "exec") and toks[:1] == ["do"]:
            cmds, toks = EXEC, toks[1:]
        nw = eng.next_words(cmds, toks, text)
        words = [w for w, _ in nw if w != "<cr>" and w not in eng.PLACE_HELP.values()]
        if any(w in (eng.PLACE_HELP["<cif>"], eng.PLACE_HELP["<newif>"]) for w, _ in nw):
            words += [cisco(p) for p in ports() if cisco(p).lower().startswith(text.lower())]
        return (words + [None])[state] if state < len(words) + 1 else None

    readline.set_completer(complete)
    readline.set_completer_delims(" ")
    readline.parse_and_bind("tab: complete")
    # `?` answers at once, like on real routers: insert it and press Enter for the
    # learner; execute() prints the help and the line comes back to keep typing.
    readline.parse_and_bind(r'"?": "\C-v?\C-j"')

    def refill():
        if REFILL[0]:
            readline.insert_text(REFILL[0])
            readline.redisplay()
            REFILL[0] = ""

    readline.set_pre_input_hook(refill)
    print(BANNER)
    print(f"{TIP}  Type `enable` to get to the # prompt, then `configure terminal` to change things.{RESET}")
    def ctrl_z(signum, frame):
        raise CtrlZ

    signal.signal(signal.SIGTSTP, ctrl_z)
    while True:
        try:
            try:
                line = input(sess.prompt())
            except EOFError:  # Ctrl-D: like `end`, or leave from the main prompt
                print()
                if sess.mode in ("user", "exec"):
                    return
                sess.mode, sess.ctx, sess.frr = "exec", None, []
                continue
            except KeyboardInterrupt:
                print()
                continue
            try:
                execute(sess, line)
            except Done:
                return
            except KeyboardInterrupt:
                print()
        except CtrlZ:
            print()
            if sess.mode != "user":
                sess.mode, sess.ctx, sess.frr = "exec", None, []


def main(argv: list[str]) -> int:
    if len(argv) > 2 and argv[1] == "-c":
        sess, ok = Session(privileged=True), True
        for i in range(1, len(argv) - 1, 2):
            if argv[i] == "-c":
                try:
                    ok = execute(sess, argv[i + 1]) and ok
                except Done:
                    break
        return 0 if ok else 1
    interactive()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
