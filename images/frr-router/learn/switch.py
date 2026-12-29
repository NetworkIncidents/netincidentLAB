#!/usr/bin/env python3
"""netincidentlab switch CLI: a switch console that feels like the real thing.

A netincidentlab switch is a Linux bridge (br0) in our router image with FRR off.
This program is its console and its configuration engine:

  switch                       interactive CLI (what the web console opens)
  switch -c "show vlan brief"  run commands and exit (scripts, incident checks)
  switch boot FILE [--dumb]    at lab start: build br0, add every ethN port,
                               apply FILE (a startup config in the same syntax
                               as `show running-config`)

The configuration (ports, VLANs, hostname, …) is kept as a model in
STATE and pushed to the bridge on every change, so `show running-config`
shows exactly what you configured. MAC tables and spanning tree are read
live from the kernel.

Managed switch: access/trunk ports, VLANs, allowed/native VLANs, shutdown,
descriptions, STP priority. Dumb (unmanaged) switch: no VLANs and no
configuration, but the show commands work.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import socket
import subprocess
import sys
import time

STATE = "/run/netincidentlab/switch.json"
BR = "br0"
TIP = "\033[36m"
BOLD, UNBOLD = "\033[1m", "\033[22m"
RESET = "\033[0m"
SAVE_NOTE = ("Saving is switched off in these labs: your changes last until the lab is "
             "redeployed. The lab's own startup config is in `show startup-config`.")


def tip(*lines: str) -> None:
    """Learning-mode hint, in the router console's style."""
    if not INTERACTIVE:
        return
    for i, line in enumerate(lines):
        line = re.sub(r"`([^`]+)`", BOLD + r"\1" + UNBOLD, line)
        print(f"{TIP}  {'↳' if i == 0 else ' '} {line}{RESET}")


INTERACTIVE = False


def sh(*args: str) -> str:
    r = subprocess.run(args, capture_output=True, text=True)
    return r.stdout


def run(*args: str) -> None:
    subprocess.run(args, capture_output=True, text=True)


def jcmd(*args: str):
    try:
        return json.loads(sh(*args) or "[]")
    except ValueError:
        return []


def port_key(name: str):
    m = re.match(r"([a-z]+)(\d+)$", name)
    return (m.group(1), int(m.group(2))) if m else (name, 0)


def ports() -> list[str]:
    try:
        names = os.listdir("/sys/class/net")
    except OSError:
        return []
    return sorted((n for n in names if re.match(r"^eth\d+$", n)), key=port_key)


# ---------- VLAN lists: "10,20,30-35" ----------

def parse_vlist(s: str) -> list[int] | None:
    out = set()
    for part in s.split(","):
        m = re.match(r"^(\d+)(?:-(\d+))?$", part.strip())
        if not m:
            return None
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if not (1 <= a <= b <= 4094):
            return None
        out.update(range(a, b + 1))
    return sorted(out)


def fmt_vlist(v: list[int]) -> str:
    v, out, i = sorted(v), [], 0
    while i < len(v):
        j = i
        while j + 1 < len(v) and v[j + 1] == v[j] + 1:
            j += 1
        out.append(str(v[i]) if i == j else f"{v[i]}-{v[j]}")
        i = j + 1
    return ",".join(out) or "none"


def cisco_mac(mac: str) -> str:
    h = mac.replace(":", "").lower()
    return f"{h[0:4]}.{h[4:8]}.{h[8:12]}"


# ---------- the model ----------

DEFAULT_PORT = {"mode": "access", "access": 1, "allowed": None, "native": 1, "desc": "", "shutdown": False,
                "routed": False}
VTYSH = "/usr/bin/vtysh"


def vtysh(*cmds: str) -> str:
    """Run FRR commands (layer 3 switches). Plain vtysh, no learning shell."""
    args = [VTYSH]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, capture_output=True, text=True, env={**os.environ, "NETINCIDENTLAB_PLAIN": "1"})
    return (r.stdout + r.stderr).rstrip()


def frr_failed(out: str) -> bool:
    return any(l.startswith("%") for l in out.splitlines())


def cidr(line: str) -> str:
    """`ip address 10.1.1.1 255.255.255.0` (switch style) → `ip address 10.1.1.1/24` (FRR)."""
    m = re.match(r"^(\s*(?:no\s+)?ip address\s+\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)(.*)$", line)
    if not m:
        return line
    bits = "".join(f"{int(o):08b}" for o in m.group(2).split("."))
    if "01" in bits:
        return line  # not a valid mask; let FRR complain
    return f"{m.group(1)}/{bits.count('1')}{m.group(3)}"


def svi_name(v: int) -> str:
    return f"vlan{v}"


NO_ROUTING_PREF = "5"


def set_forwarding(on: bool) -> None:
    """`ip routing` / `no ip routing`.

    Unprivileged containers (netincidentlab's labs) have a read-only /proc/sys, and
    the topology's sysctls leave forwarding on. Then `no ip routing` is a policy
    rule instead: traffic that arrives from outside and isn't for this switch
    (the local table answers first, at pref 0) is dropped, exactly what a
    switch with routing off does. Pings to and from the switch still work."""
    # always clear our rule first, so the two methods never stack up
    while subprocess.run(["ip", "rule", "del", "pref", NO_ROUTING_PREF],
                         capture_output=True).returncode == 0:
        pass
    try:
        with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
            f.write("1" if on else "0")
        return
    except OSError:
        pass
    if not on:
        run("ip", "rule", "add", "pref", NO_ROUTING_PREF, "not", "iif", "lo", "blackhole")


class Switch:
    def __init__(self):
        try:
            with open(STATE) as f:
                self.s = json.load(f)
        except (OSError, ValueError):
            self.s = {}
        self.s.setdefault("hostname", socket.gethostname())
        self.s.setdefault("type", "managed")
        self.s.setdefault("vlans", {"1": "default"})
        self.s.setdefault("ports", {})
        self.s.setdefault("stp_priority", 32768)
        self.s.setdefault("ip_routing", False)
        self.s.setdefault("svis", [])

    @property
    def dumb(self) -> bool:
        return self.s["type"] == "dumb"

    @property
    def l3(self) -> bool:
        return self.s["type"] == "l3"

    def svi_up(self, v: int) -> bool:
        """An SVI is up when its VLAN exists and some connected port carries it (like real switches)."""
        if str(v) not in self.s["vlans"]:
            return False
        for n in ports():
            p = self.port(n)
            if p["routed"] or link_status(n, p) != "connected":
                continue
            if (p["mode"] == "access" and p["access"] == v) or (p["mode"] == "trunk" and v in self.carried(p)):
                return True
        return False

    def make_svi(self, v: int) -> None:
        """Linux side of `interface vlan N`: a VLAN interface on the bridge, which carries VLAN N to it."""
        name = svi_name(v)
        if not os.path.exists(f"/sys/class/net/{name}"):
            if v == 1:  # VLAN 1 reaches the bridge untagged by default; make it tagged so vlan1 gets it
                run("bridge", "vlan", "del", "dev", BR, "vid", "1", "self")
            run("bridge", "vlan", "add", "dev", BR, "vid", str(v), "self")
            run("ip", "link", "add", "link", BR, "name", name, "type", "vlan", "id", str(v))
        run("ip", "link", "set", name, "up")
        if v not in self.s["svis"]:
            self.s["svis"] = sorted(self.s["svis"] + [v])
            self.save()

    def save(self) -> None:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, STATE)

    def port(self, name: str) -> dict:
        p = self.s["ports"].setdefault(name, {})
        for k, v in DEFAULT_PORT.items():
            p.setdefault(k, v)
        return p

    def vlan_ids(self) -> list[int]:
        return sorted(int(v) for v in self.s["vlans"])

    def carried(self, p: dict) -> list[int]:
        """VLANs a trunk port carries: allowed ∩ existing VLANs."""
        db = set(self.vlan_ids())
        allowed = db if p["allowed"] is None else set(p["allowed"])
        return sorted(db & allowed)

    def sync(self, name: str) -> None:
        """Push one port's config to the bridge."""
        p = self.port(name)
        run("ip", "link", "set", name, "down" if p["shutdown"] else "up")
        if self.dumb:
            return
        if p["routed"]:  # `no switchport`: out of the bridge, FRR gives it an address
            run("ip", "link", "set", name, "nomaster")
            return
        run("ip", "link", "set", name, "master", BR)
        have = []
        for e in jcmd("bridge", "-j", "vlan", "show", "dev", name):
            have += [v["vlan"] for v in e.get("vlans", [])]
        for v in have:
            run("bridge", "vlan", "del", "dev", name, "vid", str(v))
        if p["mode"] == "access":
            if str(p["access"]) in self.s["vlans"]:
                run("bridge", "vlan", "add", "dev", name, "vid", str(p["access"]), "pvid", "untagged")
        else:
            for v in self.carried(p):
                flags = ["pvid", "untagged"] if v == p["native"] else []
                run("bridge", "vlan", "add", "dev", name, "vid", str(v), *flags)

    def sync_all(self) -> None:
        for n in ports():
            self.sync(n)


# ---------- reading live state ----------

def link_status(name: str, p: dict) -> str:
    info = (jcmd("ip", "-j", "link", "show", "dev", name) or [{}])[0]
    if p["shutdown"] or "UP" not in info.get("flags", []):
        return "disabled"
    return "connected" if "LOWER_UP" in info.get("flags", []) else "notconnect"


def stp_port(name: str) -> dict:
    def r(f):
        try:
            with open(f"/sys/class/net/{name}/brport/{f}") as fh:
                return fh.read().strip()
        except OSError:
            return ""
    return {"state": r("state"), "cost": r("path_cost"), "prio": r("priority"), "no": r("port_no")}


def br_attr(f: str) -> str:
    try:
        with open(f"/sys/class/net/{BR}/bridge/{f}") as fh:
            return fh.read().strip()
    except OSError:
        return ""


FRR_BOILERPLATE = re.compile(r"^(frr (version|defaults)|hostname |log |(no )?ip forwarding|no ipv6 forwarding|"
                             r"ipv6 forwarding|service |line vty|domainname |end$|Building|Current configuration)")


def frr_config() -> tuple[dict[str, list[str]], list[list[str]]]:
    """FRR's running config, split into per-interface lines and the other blocks
    (router ospf, ip route, …), minus FRR's own boilerplate."""
    ifs: dict[str, list[str]] = {}
    other: list[list[str]] = []
    cur = None
    for line in vtysh("show running-config").splitlines():
        if not line.strip() or line.strip() in ("!", "exit") or FRR_BOILERPLATE.match(line):
            if line.strip() in ("!", "exit"):
                cur = None
            continue
        if line[0] not in " \t":
            m = re.match(r"^interface (\S+)", line)
            if m:
                cur = ifs.setdefault(m.group(1), [])
            else:
                cur = [line]
                other.append(cur)
        elif cur is not None:
            cur.append(line)
    return ifs, other


# ---------- commands ----------

class Done(Exception):
    pass


class Session:
    def __init__(self):
        self.sw = Switch()
        self.mode = "exec"       # exec | config | config-vlan | config-if | frr
        self.ctx = None          # VLAN id or interface name
        self.frr: list[str] = []  # layer 3: FRR context lines (`router ospf`, `address-family …`)

    # ----- prompt -----
    def prompt(self) -> str:
        h = self.sw.s["hostname"]
        if self.mode == "frr":
            last = self.frr[-1].split()[0]
            label = {"router": "config-router", "address-family": "config-router-af"}.get(last, f"config-{last}")
            return f"{h}({label})#"
        return {"exec": f"{h}#", "config": f"{h}(config)#", "config-vlan": f"{h}(config-vlan)#",
                "config-if": f"{h}(config-if)#"}[self.mode]

    def cmds(self, mode: str | None = None):
        """The command list for a mode (an SVI's interface mode has its own)."""
        mode = mode or self.mode
        if mode == "config-if" and str(self.ctx).startswith("vlan"):
            return SVI_MODE
        return MODES.get(mode, [])

    def frr_ctx(self) -> list[str] | None:
        """FRR context for passing a line through (layer 3 only), or None if it doesn't go to FRR."""
        if not self.sw.l3:
            return None
        if self.mode == "config":
            return []
        if self.mode == "frr":
            return list(self.frr)
        if self.mode == "config-if" and (str(self.ctx).startswith("vlan") or self.sw.port(self.ctx)["routed"]):
            return [f"interface {self.ctx}"]
        return None

    # ----- exec: show -----
    def show_run(self, *_):
        s, out = self.sw.s, ["Building configuration...", "", "Current configuration:", "!",
                             f"hostname {self.sw.s['hostname']}", "!"]
        if self.sw.dumb:
            out += ["! unmanaged (dumb) switch: no VLANs, nothing to configure", "!", "end"]
            print("\n".join(out))
            return
        frr_if, frr_other = frr_config() if self.sw.l3 else ({}, [])
        if self.sw.l3 and s["ip_routing"]:
            out += ["ip routing", "!"]
        out.append("spanning-tree mode stp")
        if s["stp_priority"] != 32768:
            out.append(f"spanning-tree priority {s['stp_priority']}")
        out.append("!")
        for v in self.sw.vlan_ids():
            if v == 1:
                continue
            out.append(f"vlan {v}")
            name = s["vlans"][str(v)]
            if name and name != f"VLAN{v:04d}":
                out.append(f" name {name}")
            out.append("!")
        for n in ports():
            p = self.sw.port(n)
            out.append(f"interface {n}")
            if p["desc"]:
                out.append(f" description {p['desc']}")
            if p["routed"]:
                out.append(" no switchport")
                out += frr_if.get(n, [])
            elif p["mode"] == "trunk":
                if p["native"] != 1:
                    out.append(f" switchport trunk native vlan {p['native']}")
                if p["allowed"] is not None:
                    out.append(f" switchport trunk allowed vlan {fmt_vlist(p['allowed'])}")
                out.append(" switchport mode trunk")
            else:
                if p["access"] != 1:
                    out.append(f" switchport access vlan {p['access']}")
                out.append(" switchport mode access")
            if p["shutdown"]:
                out.append(" shutdown")
            out.append("!")
        for v in s["svis"]:
            out += [f"interface {svi_name(v)}"] + frr_if.get(svi_name(v), []) + ["!"]
        for block in frr_other:
            out += block + ["!"]
        out.append("end")
        print("\n".join(out))

    def show_startup(self, *_):
        try:
            with open(self.sw.s.get("startup", "/etc/netincidentlab/switch.conf")) as f:
                print(f.read().rstrip())
        except OSError:
            print("% No startup configuration")
        if self.sw.l3:  # the routing half lives in FRR's own startup file
            try:
                with open("/etc/frr/frr.conf") as f:
                    lines = [l for l in f.read().splitlines() if l.strip() and not FRR_BOILERPLATE.match(l)]
                print("! routing (FRR startup config)\n" + "\n".join(lines))
            except OSError:
                pass

    def show_vlan(self, *_):
        if self.sw.dumb:
            print("This is an unmanaged (dumb) switch: every port is in one network, there are no VLANs.")
            return
        print(f"\n{'VLAN':<4} {'Name':<32} {'Status':<9} Ports")
        print(f"{'-' * 4} {'-' * 32} {'-' * 9} {'-' * 31}")
        for v in self.sw.vlan_ids():
            members = [n for n in ports() if self.sw.port(n)["mode"] == "access" and self.sw.port(n)["access"] == v]
            print(f"{v:<4} {self.sw.s['vlans'][str(v)]:<32} {'active':<9} {', '.join(members)}")
        missing = sorted({self.sw.port(n)["access"] for n in ports()
                          if self.sw.port(n)["mode"] == "access" and str(self.sw.port(n)["access"]) not in self.sw.s["vlans"]})
        print()
        if missing:
            tip(f"Ports set to VLAN {fmt_vlist(missing)} aren't listed: that VLAN doesn't exist, so those ports are "
                f"inactive. Create it with `vlan {missing[0]}` in config mode.")

    def show_status(self, *_):
        print(f"\n{'Port':<9} {'Name':<18} {'Status':<12} {'Vlan':<10}")
        for n in ports():
            p = self.sw.port(n)
            st = link_status(n, p)
            if self.sw.dumb:
                vl = "1"
            elif p["routed"]:
                vl = "routed"
            elif p["mode"] == "trunk":
                vl = "trunk"
            else:
                vl = str(p["access"])
                if str(p["access"]) not in self.sw.s["vlans"]:
                    st = "inactive"
            print(f"{n:<9} {p['desc'][:18]:<18} {st:<12} {vl:<10}")
        print()

    def show_trunk(self, *_):
        trunks = [n for n in ports() if not self.sw.dumb and self.sw.port(n)["mode"] == "trunk"]
        if not trunks:
            print("No ports are trunking.")
            return
        print(f"\n{'Port':<12}{'Mode':<13}{'Encapsulation':<15}{'Status':<14}Native vlan")
        for n in trunks:
            print(f"{n:<12}{'on':<13}{'802.1q':<15}{'trunking':<14}{self.sw.port(n)['native']}")
        print(f"\n{'Port':<12}Vlans allowed on trunk")
        for n in trunks:
            a = self.sw.port(n)["allowed"]
            print(f"{n:<12}{'1-4094' if a is None else fmt_vlist(a)}")
        print(f"\n{'Port':<12}Vlans allowed and active in management domain")
        for n in trunks:
            print(f"{n:<12}{fmt_vlist(self.sw.carried(self.sw.port(n)))}")
        print(f"\n{'Port':<12}Vlans in spanning tree forwarding state and not pruned")
        for n in trunks:
            fwd = stp_port(n)["state"] == "3"
            print(f"{n:<12}{fmt_vlist(self.sw.carried(self.sw.port(n))) if fwd else 'none'}")
        print()

    def show_switchport(self, args):
        n = args[0]
        p = self.sw.port(n)
        mode = "trunk" if p["mode"] == "trunk" and not self.sw.dumb else "static access"
        print(f"Name: {n}\nSwitchport: Enabled\nAdministrative Mode: {mode}\nOperational Mode: "
              f"{mode if link_status(n, p) == 'connected' else 'down'}")
        print(f"Access Mode VLAN: {p['access']} ({self.sw.s['vlans'].get(str(p['access']), 'Inactive')})")
        print(f"Trunking Native Mode VLAN: {p['native']}")
        print(f"Trunking VLANs Enabled: {'ALL' if p['allowed'] is None else fmt_vlist(p['allowed'])}")

    def show_mac(self, args, vlan=None, iface=None):
        rows = []
        for e in jcmd("bridge", "-j", "fdb", "show", "br", BR):
            if e.get("master") != BR or e.get("state") == "permanent" or "self" in e.get("flags", []):
                continue
            v = e.get("vlan", 1)
            if (vlan and v != vlan) or (iface and e.get("ifname") != iface):
                continue
            rows.append((v, cisco_mac(e["mac"]), e.get("ifname", "?")))
        print("          Mac Address Table\n-------------------------------------------\n")
        print(f"{'Vlan':<8}{'Mac Address':<18}{'Type':<12}Ports\n{'----':<8}{'-----------':<18}{'--------':<12}-----")
        for v, mac, port in sorted(rows, key=lambda r: (r[0], port_key(r[2]), r[1])):
            print(f"{v:>4}    {mac:<18}{'DYNAMIC':<12}{port}")
        print(f"Total Mac Addresses for this criterion: {len(rows)}")
        if not rows:
            tip("Empty? A switch learns a MAC address when a frame from it arrives on a port. "
                "Send some traffic (a ping between hosts) and look again. Entries expire after 5 minutes.")

    def show_mac_vlan(self, args):
        self.show_mac(args, vlan=args[0])

    def show_mac_if(self, args):
        self.show_mac(args, iface=args[0])

    def show_stp(self, *_):
        if br_attr("stp_state") == "0":
            print("No spanning tree instance exists.")
            return
        rid, bid = br_attr("root_id"), br_attr("bridge_id")

        def split(i):
            prio, mac = (i.split(".") + [""])[:2]
            return int(prio or "0", 16), cisco_mac(mac) if mac else "?"
        rp, rm = split(rid)
        bp, bm = split(bid)
        cs = lambda f: int(br_attr(f) or 0) // 100
        print("VLAN0001\n  Spanning tree enabled protocol ieee")
        print(f"  Root ID    Priority    {rp}\n             Address     {rm}")
        if rid == bid:
            print("             This bridge is the root")
        else:
            rport = br_attr("root_port")
            rname = next((n for n in ports() if stp_port(n)["no"] and int(stp_port(n)["no"], 16) == int(rport or 0)), "?")
            print(f"             Cost        {br_attr('root_path_cost')}\n             Port        {rname}")
        print(f"             Hello Time   {cs('hello_time')} sec  Max Age {cs('max_age')} sec  "
              f"Forward Delay {cs('forward_delay')} sec\n")
        print(f"  Bridge ID  Priority    {bp}\n             Address     {bm}\n")
        print(f"{'Interface':<20}{'Role':<5}{'Sts':<4}{'Cost':<10}{'Prio.Nbr':<9}Type")
        print(f"{'-' * 19} {'-' * 4} {'-' * 3} {'-' * 9} {'-' * 8} {'-' * 8}")
        root_port = int(br_attr("root_port") or 0)
        for n in ports():
            sp = stp_port(n)
            if not sp["state"]:
                continue
            no = int(sp["no"], 16) if sp["no"] else 0
            sts = {"0": "DIS", "1": "LIS", "2": "LRN", "3": "FWD", "4": "BLK"}.get(sp["state"], "?")
            role = "Disa" if sts == "DIS" else "Root" if no == root_port else "Altn" if sts == "BLK" else "Desg"
            print(f"{n:<20}{role:<5}{sts:<4}{sp['cost']:<10}{str(int(sp['prio'] or 32) * 4) + '.' + str(no):<9}P2p")
        if any(stp_port(n)["state"] == "4" for n in ports()):
            tip("BLK = blocking: spanning tree switched that port off because it would make a loop. "
                "It takes over if another link fails.")

    # ----- exec: other -----
    def conf_t(self, *_):
        if self.sw.dumb:
            print("% This is an unmanaged (dumb) switch: it has no configuration.")
            tip("Dumb switches are plug-and-play: every port is in one network. "
                "For VLANs and trunks, use a managed switch (change it in the lab builder).")
            return
        self.mode = "config"
        print("Enter configuration commands, one per line.  End with CNTL/Z.")

    def write(self, *_):
        print("% Configuration not saved.")
        tip(SAVE_NOTE)

    def no_ip(self, *_):
        print("% This switch has no IP address: it works at layer 2 and just forwards frames.")
        tip("Ping from a host or router instead. `show mac address-table` shows what this switch has seen.")

    def _l2_only(self, what: str) -> bool:
        """True (and explains) when this isn't a layer 3 switch."""
        if self.sw.l3:
            return False
        print(f"% {what} needs a layer 3 switch; this one only switches (layer 2).")
        tip("Make it a Layer 3 switch in the lab builder (click the switch), or route with a router.")
        return True

    # ----- layer 3 -----
    def ping(self, args):
        if not self.sw.l3:
            return self.no_ip()
        subprocess.run(["ping", "-c", "4", "-W", "1", args[0]])

    def traceroute(self, args):
        if not self.sw.l3:
            return self.no_ip()
        subprocess.run(["traceroute", "-n", "-w", "1", args[0]])

    def show_ip_brief(self, *_):
        if self._l2_only("IP interfaces"):
            return
        def addr(name):
            info = jcmd("ip", "-j", "-4", "addr", "show", "dev", name)
            for e in info:
                for a in e.get("addr_info", []):
                    return a["local"]
            return "unassigned"
        print(f"{'Interface':<23}{'IP-Address':<16}{'OK?':<4}{'Method':<7}{'Status':<22}Protocol")
        rows = []
        for n in ports():
            p = self.sw.port(n)
            st = link_status(n, p)
            rows.append((n, addr(n), "administratively down" if st == "disabled" else "up",
                         "up" if st == "connected" else "down"))
        for v in self.sw.s["svis"]:
            name = svi_name(v)
            info = (jcmd("ip", "-j", "link", "show", "dev", name) or [{}])[0]
            admin = "UP" in info.get("flags", [])
            rows.append((name, addr(name), "up" if admin else "administratively down",
                         "up" if admin and self.sw.svi_up(v) else "down"))
        for n, a, st, pr in rows:
            print(f"{n:<23}{a:<16}{'YES':<4}{'manual' if a != 'unassigned' else 'unset':<7}{st:<22}{pr}")
        down = [n for n, a, st, pr in rows if n.startswith("vlan") and st == "up" and pr == "down"]
        if down:
            tip(f"{down[0]} is up/down: an SVI only comes up when its VLAN exists and a connected port "
                "(access or trunk) carries it. Check `show vlan brief` and `show interfaces trunk`.")

    def ip_routing(self, *_):
        if self._l2_only("`ip routing`"):
            return
        self.sw.s["ip_routing"] = True
        set_forwarding(True)
        self.sw.save()

    def no_ip_routing(self, *_):
        if self._l2_only("`ip routing`"):
            return
        self.sw.s["ip_routing"] = False
        set_forwarding(False)
        self.sw.save()
        tip("Without `ip routing` this switch won't route between VLANs: hosts can still reach its SVI, "
            "but not other VLANs.")

    def svi(self, args):
        if self._l2_only("`interface vlan`"):
            return
        v = args[0]
        self.sw.make_svi(v)
        self.mode, self.ctx = "config-if", svi_name(v)
        if str(v) not in self.sw.s["vlans"] and INTERACTIVE:
            tip(f"VLAN {v} doesn't exist yet, so this SVI stays down until you create it (`vlan {v}`).")

    def no_svi(self, args):
        v = args[0]
        if v not in self.sw.s["svis"]:
            print(f"% Interface vlan{v} doesn't exist")
            return
        run("ip", "link", "del", svi_name(v))
        for _ in range(20):  # FRR forgets an interface, and its settings, only once it's gone from the kernel
            if not frr_failed(vtysh("configure terminal", f"no interface {svi_name(v)}")):
                break
            time.sleep(0.1)
        self.sw.s["svis"].remove(v)
        self.sw.save()

    def no_switchport(self, *_):
        if self._l2_only("A routed port (`no switchport`)"):
            return
        self._p()["routed"] = True
        self._apply()

    def switchport(self, *_):
        p = self._p()
        if p["routed"]:
            ifs, _ = frr_config()
            gone = [l.strip() for l in ifs.get(self.ctx, []) if l.strip().startswith("ip address")]
            if gone:
                vtysh("configure terminal", f"interface {self.ctx}", *[f"no {l}" for l in gone])
        p["routed"] = False
        self._apply()

    def leave(self, *_):
        raise Done

    def noop(self, *_):
        pass

    def end(self, *_):
        self.mode, self.ctx = "exec", None

    def up(self, *_):
        self.mode, self.ctx = ("exec", None) if self.mode == "config" else ("config", None)

    def help_(self, *_):
        print("Type a command, or `?` after a word to see what can come next (e.g. `show ?`).\n"
              "Words can be shortened while they're unique: `sh run`, `conf t`, `int eth1`, `sw mo acc`.")

    # ----- config -----
    def hostname(self, args):
        if not re.match(r"^[A-Za-z][A-Za-z0-9-]{0,62}$", args[0]):
            print("% Invalid hostname")
            return
        self.sw.s["hostname"] = args[0]
        self.sw.save()

    def no_hostname(self, *_):
        self.sw.s["hostname"] = socket.gethostname()
        self.sw.save()

    def vlan(self, args):
        v = args[0]
        if str(v) not in self.sw.s["vlans"]:
            self.sw.s["vlans"][str(v)] = f"VLAN{v:04d}"
            self.sw.save()
            self.sw.sync_all()
        self.mode, self.ctx = "config-vlan", v

    def no_vlan(self, args):
        v = args[0]
        if v == 1:
            print("% Default VLAN 1 may not be deleted.")
            return
        if self.sw.s["vlans"].pop(str(v), None) is None:
            print(f"% VLAN {v} doesn't exist")
            return
        self.sw.save()
        self.sw.sync_all()
        users = [n for n in ports() if self.sw.port(n)["mode"] == "access" and self.sw.port(n)["access"] == v]
        if users:
            tip(f"{', '.join(users)} still point at VLAN {v}, so they're now inactive (no VLAN to be in).")

    def vlan_name(self, args):
        self.sw.s["vlans"][str(self.ctx)] = args[0][:32]
        self.sw.save()

    def vlan_noname(self, *_):
        self.sw.s["vlans"][str(self.ctx)] = "default" if self.ctx == 1 else f"VLAN{self.ctx:04d}"
        self.sw.save()

    def interface(self, args):
        self.mode, self.ctx = "config-if", args[0]

    def stp_prio(self, args):
        v = args[0]
        if v % 4096 or not 0 <= v <= 61440:
            print("% Bridge Priority must be in increments of 4096: 0, 4096, 8192, … 61440")
            return
        self.sw.s["stp_priority"] = v
        run("ip", "link", "set", BR, "type", "bridge", "priority", str(v))
        self.sw.save()
        tip("Lowest priority wins the root bridge election (then lowest MAC). Check with `do show spanning-tree`.")

    def no_stp_prio(self, *_):
        self.stp_prio([32768])

    # ----- interface -----
    def _p(self):
        return self.sw.port(self.ctx)

    def _apply(self):
        self.sw.save()
        self.sw.sync(self.ctx)

    def mode_access(self, *_):
        self._p()["mode"] = "access"
        self._apply()

    def mode_trunk(self, *_):
        self._p()["mode"] = "trunk"
        self._apply()

    def access_vlan(self, args):
        v = args[0]
        if str(v) not in self.sw.s["vlans"]:
            print(f"% Access VLAN does not exist. Creating vlan {v}")
            self.sw.s["vlans"][str(v)] = f"VLAN{v:04d}"
            self.sw.save()
            self.sw.sync_all()
        self._p()["access"] = v
        self._apply()
        if self._p()["mode"] == "trunk":
            tip(f"{self.ctx} is a trunk, so this only takes effect after `switchport mode access`.")

    def no_access_vlan(self, *_):
        self.access_vlan([1])

    def allowed_set(self, args):
        self._p()["allowed"] = args[0]
        self._allowed_done()

    def allowed_add(self, args):
        p = self._p()
        p["allowed"] = sorted(set(p["allowed"] if p["allowed"] is not None else self.sw.vlan_ids()) | set(args[0]))
        self._allowed_done()

    def allowed_remove(self, args):
        p = self._p()
        p["allowed"] = sorted(set(p["allowed"] if p["allowed"] is not None else range(1, 4095)) - set(args[0]))
        self._allowed_done()

    def allowed_all(self, *_):
        self._p()["allowed"] = None
        self._allowed_done()

    def allowed_none(self, *_):
        self._p()["allowed"] = []
        self._allowed_done()

    def _allowed_done(self):
        self._apply()
        if self._p()["mode"] != "trunk":
            tip(f"{self.ctx} is an access port; the allowed list only matters once it's `switchport mode trunk`.")

    def native(self, args):
        self._p()["native"] = args[0]
        self._apply()
        tip("Both ends of a trunk must use the same native VLAN, or untagged frames end up in different VLANs.")

    def no_native(self, *_):
        self._p()["native"] = 1
        self._apply()

    def shutdown(self, *_):
        self._p()["shutdown"] = True
        self._apply()

    def no_shutdown(self, *_):
        self._p()["shutdown"] = False
        self._apply()

    def desc(self, args):
        self._p()["desc"] = args[0][:80]
        self.sw.save()

    def no_desc(self, *_):
        self._p()["desc"] = ""
        self.sw.save()


# ---------- grammar ----------
# Placeholders: <vid> VLAN 1-4094, <vlist> VLAN list, <if> a port, <n> number,
# <word> one word, <line> rest of the line.

S = Session
EXEC = [
    ("show running-config", S.show_run, "Current configuration"),
    ("show startup-config", S.show_startup, "The lab's startup configuration"),
    ("show vlan", S.show_vlan, "VLANs and their access ports"),
    ("show vlan brief", S.show_vlan, "VLANs and their access ports"),
    ("show interfaces status", S.show_status, "Every port: up/down and VLAN"),
    ("show interfaces trunk", S.show_trunk, "Trunk ports and the VLANs they carry"),
    ("show interfaces <if> switchport", S.show_switchport, "One port's switchport settings"),
    ("show mac address-table", S.show_mac, "Which MAC address was seen on which port"),
    ("show mac address-table dynamic", S.show_mac, "Learned MAC addresses"),
    ("show mac address-table vlan <vid>", S.show_mac_vlan, "MAC addresses in one VLAN"),
    ("show mac address-table interface <if>", S.show_mac_if, "MAC addresses on one port"),
    ("show spanning-tree", S.show_stp, "Spanning tree: root bridge, port roles and states"),
    ("configure terminal", S.conf_t, "Enter configuration mode"),
    ("write memory", S.write, "Save the configuration"),
    ("write", S.write, "Save the configuration"),
    ("copy running-config startup-config", S.write, "Save the configuration"),
    ("show ip interface brief", S.show_ip_brief, "IP interfaces (SVIs, routed ports): address and up/down"),
    ("ping <word>", S.ping, "Send echo messages"),
    ("traceroute <word>", S.traceroute, "Trace the route to a host"),
    ("enable", S.noop, "Privileged mode (you're already in it)"),
    ("end", S.noop, "Already at the main prompt"),
    ("help", S.help_, "How to use this CLI"),
    ("exit", S.leave, "Close the console"),
    ("quit", S.leave, "Close the console"),
    ("logout", S.leave, "Close the console"),
]
CONFIG = [
    ("hostname <word>", S.hostname, "Set the switch's name"),
    ("no hostname", S.no_hostname, "Reset the name"),
    ("vlan <vid>", S.vlan, "Create a VLAN / change its settings"),
    ("no vlan <vid>", S.no_vlan, "Delete a VLAN"),
    ("interface <if>", S.interface, "Configure a port"),
    ("interface vlan <vid>", S.svi, "A VLAN interface (SVI): the VLAN's gateway on a layer 3 switch"),
    ("interface <svi>", S.svi, "A VLAN interface (SVI)"),
    ("no interface vlan <vid>", S.no_svi, "Delete a VLAN interface"),
    ("no interface <svi>", S.no_svi, "Delete a VLAN interface"),
    ("ip routing", S.ip_routing, "Route between networks (layer 3 switch)"),
    ("no ip routing", S.no_ip_routing, "Stop routing"),
    ("spanning-tree priority <n>", S.stp_prio, "Bridge priority (lower wins root election)"),
    ("no spanning-tree priority", S.no_stp_prio, "Default priority (32768)"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back one level"),
]
VLAN_MODE = [
    ("name <word>", S.vlan_name, "Name this VLAN"),
    ("no name", S.vlan_noname, "Default name"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
IF_MODE = [
    ("switchport mode access", S.mode_access, "Port carries one VLAN, untagged (to a host or router)"),
    ("switchport mode trunk", S.mode_trunk, "Port carries many VLANs, tagged (to a switch or router)"),
    ("switchport access vlan <vid>", S.access_vlan, "The VLAN of this access port"),
    ("no switchport access vlan", S.no_access_vlan, "Back to VLAN 1"),
    ("switchport trunk allowed vlan <vlist>", S.allowed_set, "Only these VLANs on this trunk"),
    ("switchport trunk allowed vlan add <vlist>", S.allowed_add, "Allow more VLANs"),
    ("switchport trunk allowed vlan remove <vlist>", S.allowed_remove, "Stop carrying these VLANs"),
    ("switchport trunk allowed vlan all", S.allowed_all, "Carry every VLAN"),
    ("switchport trunk allowed vlan none", S.allowed_none, "Carry no VLANs"),
    ("no switchport trunk allowed vlan", S.allowed_all, "Carry every VLAN"),
    ("switchport trunk native vlan <vid>", S.native, "The untagged VLAN on this trunk"),
    ("no switchport trunk native vlan", S.no_native, "Native VLAN back to 1"),
    ("switchport trunk encapsulation dot1q", S.noop, "802.1Q tagging (the only kind here)"),
    ("no switchport", S.no_switchport, "Routed port: give it an IP instead of VLANs (layer 3 switch)"),
    ("switchport", S.switchport, "Back to a switch port"),
    ("shutdown", S.shutdown, "Turn the port off"),
    ("no shutdown", S.no_shutdown, "Turn the port on"),
    ("description <line>", S.desc, "A note about this port"),
    ("no description", S.no_desc, "Remove the note"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
SVI_MODE = [  # an SVI's settings (ip address, shutdown, …) go to FRR
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
MODES = {"exec": EXEC, "config": CONFIG, "config-vlan": VLAN_MODE, "config-if": IF_MODE}
PLACE_HELP = {"<vid>": "<1-4094>  VLAN ID", "<vlist>": "WORD  VLAN list, e.g. 10,20,30-35",
              "<if>": "eth1, eth2, …  a port", "<n>": "<0-61440>  number", "<word>": "WORD",
              "<line>": "LINE  text", "<svi>": "vlanN  a VLAN interface (SVI)"}


def norm_if(tok: str) -> str | None:
    m = re.match(r"^e(?:t(?:h(?:ernet)?)?)?(\d+)$", tok, re.I)
    if m and f"eth{m.group(1)}" in ports():
        return f"eth{m.group(1)}"
    return None


# Other CLIs built on this grammar (firewall.py) add their own placeholders here.
EXTRA_VALUES: dict = {}


def value(ph: str, tok: str):
    if ph in EXTRA_VALUES:
        return EXTRA_VALUES[ph](tok)
    if ph == "<vid>":
        return int(tok) if tok.isdigit() and 1 <= int(tok) <= 4094 else None
    if ph == "<n>":
        return int(tok) if tok.isdigit() else None
    if ph == "<vlist>":
        return parse_vlist(tok)
    if ph == "<if>":
        return norm_if(tok)
    if ph == "<svi>":
        m = re.match(r"^vlan(\d+)$", tok, re.I)
        return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 4094 else None
    return tok


def ambiguous_at(cmds, toks: list[str]) -> int | None:
    """First word that could be two different keywords (`co` → configure / copy)."""
    for i, t in enumerate(toks):
        words = set()
        for pat, _, _ in cmds:
            p = pat.split()
            if len(p) > i and not p[i].startswith("<") and p[i].startswith(t.lower()) and all(
                    (pt.startswith(u.lower()) if not pt.startswith("<") else value(pt, u) is not None)
                    for pt, u in zip(p[:i], toks[:i])):
                words.add(p[i])
        if len(words) > 1 and t.lower() not in words:
            return i
    return None


def match(cmds, toks: list[str]):
    """→ ("ok", cmd, args) | ("ambiguous", pos) | ("incomplete", pos) | ("invalid", pos, expected)."""
    amb = ambiguous_at(cmds, toks)
    if amb is not None:
        return ("ambiguous", amb)
    full, partial, worst = [], False, (-1, [])
    for pat, fn, hlp in cmds:
        ptoks, args, exact, ok = pat.split(), [], 0, True
        for i, pt in enumerate(ptoks):
            if i >= len(toks):
                partial = True
                ok = False
                break
            if pt == "<line>":
                args.append(" ".join(toks[i:]))
                toks_used = len(toks)
                break
            if pt.startswith("<"):
                v = value(pt, toks[i])
                if v is None:
                    ok = False
                    if i > worst[0]:
                        worst = (i, [pt])
                    elif i == worst[0]:
                        worst[1].append(pt)
                    break
                args.append(v)
            elif pt.startswith(toks[i].lower()):
                exact += pt == toks[i].lower()
            else:
                ok = False
                if i > worst[0]:
                    worst = (i, [pt])
                elif i == worst[0]:
                    worst[1].append(pt)
                break
        else:
            toks_used = len(ptoks)
        if ok and (toks_used == len(toks) or ptoks[-1] == "<line>"):
            full.append((exact, pat, fn, args))
        elif ok and len(ptoks) < len(toks) and len(ptoks) > worst[0]:
            worst = (len(ptoks), [])
    if full:
        full.sort(key=lambda f: -f[0])
        best = [f for f in full if f[0] == full[0][0]]
        if len({f[2] for f in best}) > 1 and len({f[1] for f in best}) > 1:
            # same words abbreviated two ways: find the ambiguous position
            for i, t in enumerate(toks):
                words = {f[1].split()[i] for f in best if i < len(f[1].split())}
                if len(words) > 1:
                    return ("ambiguous", i)
        return ("ok", best[0][1], best[0][3], best[0][2])
    if partial and worst[0] < len(toks):
        return ("incomplete", len(toks))
    return ("invalid", max(worst[0], 0), worst[1])


def next_words(cmds, toks: list[str], prefix: str) -> list[tuple[str, str]]:
    """Words that can come after `toks` (starting with `prefix`), with help text."""
    out = {}
    for pat, fn, hlp in cmds:
        ptoks = pat.split()
        if len(ptoks) <= len(toks):
            if len(ptoks) == len(toks) and all(
                    (pt.startswith(t.lower()) if not pt.startswith("<") else value(pt, t) is not None)
                    for pt, t in zip(ptoks, toks)) and not prefix:
                out["<cr>"] = ""
            continue
        if all((pt.startswith(t.lower()) if not pt.startswith("<") else value(pt, t) is not None)
               for pt, t in zip(ptoks, toks)):
            w = ptoks[len(toks)]
            if w.startswith("<"):
                out.setdefault(PLACE_HELP[w], "")
            elif w.startswith(prefix.lower()):
                out.setdefault(w, hlp if len(ptoks) == len(toks) + 1 else "")
    return sorted(out.items(), key=lambda kv: (kv[0] == "<cr>", kv[0]))


# ---------- running a line ----------

FRR_NODE = re.compile(r"^(router\s|route-map\s|key chain\s|vrf\s|bfd\b|interface\s)")
FRR_SYNTAX_ERROR = ("% Unknown command", "% Command incomplete", "% Ambiguous command")


def frr_pass(sess: Session, raw: str) -> bool | None:
    """Layer 3 switches: hand a line this CLI doesn't know to FRR (routing,
    `show ip route`, `ip address` on an SVI, …). True = done, False = FRR
    refused it (and said why), None = FRR doesn't know it either."""
    if not sess.sw.l3:
        return None
    line = cidr(raw.strip())
    if sess.mode == "exec":
        out = vtysh(line)
    else:
        ctx = sess.frr_ctx()
        if ctx is None:
            return None
        out = vtysh("configure terminal", *ctx, line)
    if any(out.startswith(e) or f"\n{e}" in out for e in FRR_SYNTAX_ERROR):
        return None
    if frr_failed(out):
        print(out)
        return False
    if out:
        print(out)
    if sess.mode == "config" and FRR_NODE.match(line):
        sess.mode, sess.frr = "frr", [line]
    elif sess.mode == "frr" and line.startswith("address-family"):
        sess.frr.append(line)
    return True


def execute(sess: Session, line: str, show_caret: bool = True) -> bool:
    """Run one line. Returns False on error."""
    raw = line.rstrip()
    if not raw.strip() or raw.strip().startswith("!"):
        return True
    toks = raw.split()
    # `?` help
    if raw.endswith("?"):
        body = raw[:-1]
        cmds = sess.cmds()
        if body.endswith(" ") or not body:
            words = next_words(cmds, body.split(), "")
        else:
            words = next_words(cmds, body.split()[:-1], body.split()[-1])
        if not words and sess.frr_ctx() is None and not (sess.sw.l3 and sess.mode == "exec"):
            print("% Unrecognized command")
        for w, h in words:
            print(f"  {w:<22} {h}")
        if sess.sw.l3 and sess.mode in ("exec", "config", "frr"):
            tip("Routing commands (`router ospf`, `ip route`, `show ip route`, …) work here too: "
                "they go to the routing engine (FRR).")
        return True
    # `do` runs an exec command from config modes
    if sess.mode != "exec" and toks[0].lower() == "do" and len(toks) > 1:
        saved = sess.mode, sess.ctx, list(sess.frr)
        sess.mode = "exec"
        try:
            return execute(sess, " ".join(toks[1:]), show_caret=False)
        finally:
            if (sess.mode, sess.ctx) == ("exec", None):
                sess.mode, sess.ctx, sess.frr = saved
    # inside an FRR node (router ospf, …)
    if sess.mode == "frr":
        word = toks[0].lower()
        if word in ("exit", "exit-address-family") and len(toks) == 1:
            sess.frr.pop()
            if not sess.frr:
                sess.mode = "config"
            return True
        if word == "end" and len(toks) == 1:
            sess.mode, sess.ctx, sess.frr = "exec", None, []
            return True
    # config sub-modes fall back to config mode commands (like real switches)
    if sess.mode == "frr":
        tries = ["config"]
    else:
        tries = [sess.mode] + (["config"] if sess.mode in ("config-vlan", "config-if") else [])
    first = None
    for i, mode in enumerate(tries):
        r = match(sess.cmds(mode), toks)
        if r[0] == "ok":
            _, pat, args, fn = r
            if i or sess.mode == "frr":  # a config-mode command from a sub-mode leaves the sub-mode
                sess.mode, sess.ctx, sess.frr = "config", None, []
            fn(sess, args)
            return True
        if first is None:
            first = r
    passed = frr_pass(sess, raw)
    if passed is not None:
        return passed
    r = first
    if sess.mode == "config-if" and sess.sw.l3 and toks[0].lower() == "ip" and not str(sess.ctx).startswith("vlan"):
        print("% IP addresses may not be configured on L2 links.")
        tip(f"{sess.ctx} is a switch port. Either make it a routed port (`no switchport`, then the address), "
            "or give the VLAN an address: `interface vlan 10`, then `ip address …`.")
        return False
    if r[0] == "ambiguous":
        print(f'% Ambiguous command:  "{raw.strip()}"')
        cands = sorted({p.split()[r[1]] for p, _, _ in sess.cmds()
                        if len(p.split()) > r[1] and p.split()[r[1]].startswith(toks[r[1]].lower())})
        tip(f"`{toks[r[1]]}` could be: {', '.join(cands)}. Type a few more letters.")
    elif r[0] == "incomplete":
        print("% Incomplete command.")
        words = [w for w, _ in next_words(sess.cmds(), toks, "") if w != "<cr>"]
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
    """A learning tip after invalid input."""
    word = toks[pos] if pos < len(toks) else ""
    cands = [w for w, _ in next_words(sess.cmds(), toks[:pos], "")
             if w != "<cr>" and w not in PLACE_HELP.values()]
    close = difflib.get_close_matches(word.lower(), cands, n=1, cutoff=0.6)
    if close:
        fixed = toks[:pos] + [close[0]] + toks[pos + 1:]
        tip(f"Did you mean `{' '.join(fixed)}` ?")
        return
    if any(e == "<if>" for e in expected):
        tip(f"Ports on this switch: {', '.join(ports())}")
        return
    if any(e in ("<vid>", "<vlist>") for e in expected):
        tip("VLAN IDs are 1 to 4094. Lists look like `10,20,30-35`.")
        return
    if sess.mode != "exec" and toks[0].lower().startswith("sh"):
        tip(f"`show` commands run at the main prompt. From here, put `do` in front: `do {' '.join(toks)}`")
        return
    if sess.mode == "exec" and any(match(MODES[m], toks)[0] == "ok" for m in ("config", "config-if")):
        tip("That's a configuration command: type `configure terminal` first"
            + (", then `interface <port>`." if match(MODES["config-if"], toks)[0] == "ok" else "."))
        return
    if sess.mode == "config" and match(IF_MODE, toks)[0] == "ok":
        tip("That goes under a port: `interface eth1` first, then this command.")
        return
    if cands:
        tip(f"What can come here: {', '.join(cands[:10])}")


# ---------- boot / startup config ----------

def apply_config(sess: Session, text: str) -> int:
    errors = 0
    sess.mode = "config"
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.strip().startswith("!") or line.strip() == "end":
            continue
        if not line.startswith((" ", "\t")):
            sess.mode, sess.ctx, sess.frr = "config", None, []
        if not execute(sess, line.strip(), show_caret=False):
            print(f"  (line {n}: {line.strip()})", file=sys.stderr)
            errors += 1
    sess.mode, sess.ctx = "exec", None
    return errors


def boot(path: str, dumb: bool, l3: bool = False) -> int:
    if not os.path.exists(f"/sys/class/net/{BR}"):
        run("ip", "link", "add", BR, "type", "bridge", "stp_state", "1", "forward_delay", "400",
            "vlan_filtering", "0" if dumb else "1")
    for n in ports():
        run("ip", "link", "set", n, "master", BR)
        run("ip", "link", "set", n, "up")
    run("ip", "link", "set", BR, "up")
    try:
        os.unlink(STATE)
    except OSError:
        pass
    sess = Session()
    sess.sw.s.update(type="dumb" if dumb else "l3" if l3 else "managed", startup=path)
    sess.sw.save()
    sess.sw.sync_all()
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return 0
    errors = apply_config(sess, text)
    if l3:  # routing only if the config says `ip routing`, like a real layer 3 switch
        set_forwarding(Switch().s["ip_routing"])
    return errors


def reapply() -> int:
    """Ports came back (netincidentlab made a lost cable again): put them back in the
    bridge with the switch's current config. Unlike `boot`, nothing is reset."""
    sw = Switch()
    if not os.path.exists(f"/sys/class/net/{BR}"):
        run("ip", "link", "add", BR, "type", "bridge", "stp_state", "1", "forward_delay", "400",
            "vlan_filtering", "0" if sw.dumb else "1")
        run("ip", "link", "set", BR, "up")
    for n in ports():
        if not sw.port(n)["routed"]:
            run("ip", "link", "set", n, "master", BR)
    sw.sync_all()
    return 0


# ---------- interactive ----------

BANNER = (f"{TIP}Lab switch · Learning mode: tips appear under mistakes. "
          f"Type ? for help, `show ?` for what you can look at.{RESET}")


def interactive() -> None:
    global INTERACTIVE
    INTERACTIVE = True
    import readline
    sess = Session()

    def complete(text, state):
        buf = readline.get_line_buffer()
        toks = buf[:readline.get_begidx()].split()
        cmds = sess.cmds()
        if sess.mode != "exec" and toks[:1] == ["do"]:
            cmds, toks = EXEC, toks[1:]
        nw = next_words(cmds, toks, text)
        words = [w for w, _ in nw if w != "<cr>" and w not in PLACE_HELP.values()]
        if any(w == PLACE_HELP["<if>"] for w, _ in nw):
            words += [p for p in ports() if p.startswith(text)]
        return (words + [None])[state] if state < len(words) + 1 else None

    readline.set_completer(complete)
    readline.set_completer_delims(" ")
    readline.parse_and_bind("tab: complete")
    print(BANNER)
    if sess.sw.dumb:
        print(f"{TIP}This is an unmanaged (dumb) switch: there's nothing to configure, "
              f"but you can look at it (`show mac address-table`).{RESET}")
    elif sess.sw.l3:
        print(f"{TIP}Layer 3 switch: switching commands plus routing (`ip routing`, `interface vlan 10`, "
              f"`router ospf`, `show ip route`, `show ip interface brief`).{RESET}")
    while True:
        try:
            line = input(sess.prompt())
        except EOFError:  # Ctrl-D / Ctrl-Z: like `end`, or leave from the main prompt
            print()
            if sess.mode == "exec":
                return
            sess.mode, sess.ctx = "exec", None
            continue
        except KeyboardInterrupt:
            print()
            continue
        sess.sw = Switch()  # another console may have changed things
        try:
            execute(sess, line)
        except Done:
            return


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "boot":
        path = next((a for a in argv[2:] if not a.startswith("--")), "/etc/netincidentlab/switch.conf")
        return 1 if boot(path, "--dumb" in argv, "--l3" in argv) else 0
    if len(argv) > 1 and argv[1] == "reapply":
        return reapply()
    if len(argv) > 2 and argv[1] == "-c":
        sess, ok = Session(), True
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
