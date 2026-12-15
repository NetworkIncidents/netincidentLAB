"""Cisco IOS habits in the router console.

Most people learn networking on Cisco. FRR's CLI is close to IOS but not the
same, and the differences hit in the first five minutes (a dotted mask, a
wildcard `network`, `router ospf 1`, `show ip interface brief`). This module
lets those habits work, or explains the difference, instead of a bare
"% Unknown command".

Used by shell.py, three ways:
  translate(line)  before vtysh sees a line the shell knows exactly (typed
                   without editing keys, or pasted): rewrite it to FRR's form
                   (or refuse a port name that doesn't exist), with a note
  answer(cmd)      after vtysh rejects an IOS-only show command: netincidentlab's
                   own IOS-style output in place of the error
  tip(cmd)         after vtysh rejects something IOS has and this lab
                   doesn't: what's different here
Everything here is about syntax and where things live. It never looks at
what's wrong with the network, so it can't give away an incident.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import time

VTYSH = "/usr/bin/vtysh"  # the real one: no learning shell, no tips


# ---------- matching IOS-style abbreviations ----------

def _kw(tok: str, word: str, least: int = 1) -> bool:
    """`tok` is `word` or an abbreviation of it (at least `least` letters)."""
    tok = tok.lower()
    return len(tok) >= min(least, len(word)) and word.startswith(tok)


def _words(toks: list[str], spec: list[tuple[str, int]]) -> bool:
    """All of `toks` are, in order, the keywords in `spec` (abbreviations ok)."""
    return len(toks) == len(spec) and all(_kw(t, w, n) for t, (w, n) in zip(toks, spec))


def _ip(s: str) -> str | None:
    try:
        return str(ipaddress.IPv4Address(s))
    except ValueError:
        return None


def _mask_len(s: str) -> int | None:
    """255.255.255.0 -> 24; None unless it's a valid (contiguous) netmask.
    (Not ipaddress.IPv4Network: it also takes an inverted mask as a "hostmask".)"""
    if not _ip(s):
        return None
    m = int(ipaddress.IPv4Address(s))
    plen = bin(m).count("1")
    return plen if m == (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF else None


def _wildcard_len(s: str) -> int | None:
    """0.0.0.255 -> 24 (IOS wildcard, the mask inverted)."""
    if not _ip(s):
        return None
    inv = ~int(ipaddress.IPv4Address(s)) & 0xFFFFFFFF
    return _mask_len(str(ipaddress.IPv4Address(inv)))


def _split(line: str) -> tuple[str, list[str]]:
    """('do ' or '', tokens)."""
    toks = line.split()
    if toks and toks[0].lower() == "do":
        return "do ", toks[1:]
    return "", toks


# ---------- interfaces that exist in this device ----------

TUNNEL_DEFAULTS = {"tunl0", "gre0", "gretap0", "erspan0", "ip_vti0", "ip6_vti0", "sit0",
                   "ip6tnl0", "ip6gre0"}


def _ports() -> list[str]:
    try:
        names = os.listdir("/sys/class/net")
    except OSError:
        return []
    return sorted((n for n in names if n not in TUNNEL_DEFAULTS),
                  key=lambda n: (n != "lo", [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)]))


LOOPBACK = re.compile(r"^l(?:o(?:o(?:p(?:b(?:a(?:c(?:k)?)?)?)?)?)?)?\s*(\d+)$", re.I)
SUBIF = re.compile(r"^(eth\d+)\.(\d+)$")
CISCO_PORT = re.compile(r"^(?:gi|gig|gigabit|gigabitethernet|fa|fast|fastethernet|te|ten|"
                        r"tengigabitethernet|e|et|eth|ethernet|g|f|t|se|serial)\s*\d+(?:/\d+)+", re.I)


def _interface(name: str, ports: list[str]) -> tuple[str | None, list[str], str | None]:
    """An `interface NAME` line: (name to use or None to refuse, commands to run first, note)."""
    m = LOOPBACK.match(name)
    if m and name.lower() != "lo":
        lo = f"loopback{int(m[1])}"
        if lo in ports:
            return lo, [], None
        return lo, [f"ip link add {lo} type dummy", f"ip link set {lo} up"], \
            f"Created {lo}, a virtual interface that's always up, like a Cisco loopback."
    if name in ports or not ports:
        return name, [], None
    m = SUBIF.match(name)
    if m and m[1] in ports and 1 <= int(m[2]) <= 4094:
        v = int(m[2])
        return name, [f"ip link add link {m[1]} name {name} type vlan id {v}", f"ip link set {name} up"], \
            (f"Created subinterface {name} for VLAN {v}. On Cisco you'd also type "
             f"`encapsulation dot1Q {v}`; here the number after the dot is the VLAN.")
    real = ", ".join(p for p in ports if p != "lo") or "none"
    if CISCO_PORT.match(name):
        return None, [], (f"There's no `{name}` here: ports are named like Linux ({real}), "
                          f"not GigabitEthernet0/0. `show ip interface brief` lists them.")
    return None, [], f"There's no port called `{name}` on this router. Its ports: {real}."


# ---------- 1. rewrite before vtysh sees it ----------

def translate(line: str, ports: list[str] | None = None) -> dict | None:
    """IOS form -> FRR form. None if the line needs nothing.

    Returns {"line": new line or None (refused), "run": [shell commands to run
    first], "note": what changed}."""
    do, toks = _split(line)
    if not toks:
        return None
    no = ""
    if toks[0].lower() == "no":
        no, toks = "no ", toks[1:]
    low = [t.lower() for t in toks]
    n = len(toks)

    # ip address 10.0.0.1 255.255.255.0 [secondary]
    if n in (4, 5) and low[0] == "ip" and _kw(toks[1], "address", 3) and _ip(toks[2]) \
            and _mask_len(toks[3]) is not None and (n == 4 or _kw(toks[4], "secondary", 3)):
        new = f"{no}ip address {toks[2]}/{_mask_len(toks[3])}"
        note = f"FRR writes the mask as a length: {toks[3]} is /{_mask_len(toks[3])}."
        if n == 5:
            note += " Every address is equal here, so there's no `secondary`."
        return {"line": do + new, "run": [], "note": note}

    # network 10.0.0.0 0.255.255.255 area 0   (or a normal mask, which some type)
    if n == 5 and _kw(toks[0], "network", 3) and _ip(toks[1]) and _kw(toks[3], "area", 1):
        plen, how = _wildcard_len(toks[2]), "wildcard"
        if plen is None:
            plen, how = _mask_len(toks[2]), "mask"
        if plen is not None:
            net = ipaddress.IPv4Network(f"{toks[1]}/{plen}", strict=False)
            note = (f"FRR writes the {how} {toks[2]} as a length: /{plen}." if how == "wildcard" else
                    f"FRR writes the network as a length: /{plen}. (On Cisco, `network` takes "
                    f"a wildcard, the mask inverted.)")
            return {"line": f"{no}network {net} area {toks[4]}", "run": [], "note": note}

    # router ospf 1
    if n == 3 and _kw(toks[0], "router", 2) and _kw(toks[1], "ospf", 2) and toks[2].isdigit():
        return {"line": f"{no}router ospf", "run": [],
                "note": "FRR runs one OSPF process, so there's no process number: just `router ospf`."}

    # ip ospf 1 area 0   (interface mode)
    if n == 5 and low[0] == "ip" and _kw(toks[1], "ospf", 2) and toks[2].isdigit() and _kw(toks[3], "area", 1):
        return {"line": f"{no}ip ospf area {toks[4]}", "run": [],
                "note": "FRR runs one OSPF process, so there's no process number: `ip ospf area X`."}

    # interface GigabitEthernet0/0, interface loopback0, interface eth1.10, typos
    if not do and n >= 2 and _kw(toks[0], "interface", 3) and not no:
        name = " ".join(toks[1:])
        if " " in name and not LOOPBACK.match(name):
            if _kw(toks[1], "range", 1):
                return {"line": None, "run": [], "note": "There's no `interface range` on routers here: "
                        "configure each port on its own."}
            return None  # e.g. `interface eth1 vrf X`: FRR's own syntax
        new, run, note = _interface(name, _ports() if ports is None else ports)
        if new is None:
            return {"line": None, "run": [], "note": note}
        if new != name or run:
            return {"line": f"interface {new}", "run": run, "note": note}
        return None

    # IOS show commands FRR spells differently
    if n >= 1 and _kw(toks[0], "show", 2):
        rest = toks[1:]
        if rest and rest[0].lower() == "interfaces":  # IOS plural: show interfaces [X]
            return {"line": do + " ".join(["show interface"] + rest[1:]), "run": [],
                    "note": "FRR says `show interface`, without the s."}
        if len(rest) == 1 and _kw(rest[0], "access-lists", 3) and rest[0].lower().endswith("s"):
            return {"line": do + "show ip access-list", "run": [], "note": "FRR says `show ip access-list`."}
    return None


# ---------- 2. our own answer to an IOS show command ----------

def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                              env={**os.environ, "NETINCIDENTLAB_PLAIN": "1"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _jrun(cmd: list[str]):
    try:
        return json.loads(_run(cmd) or "null")
    except ValueError:
        return None


def ip_interface_brief() -> list[str]:
    rows = [f"{'Interface':<23}{'IP-Address':<16}{'OK?':<4}{'Method':<7}{'Status':<22}Protocol"]
    for i in _jrun(["ip", "-j", "addr", "show"]) or []:
        name = i.get("ifname", "")
        if name in TUNNEL_DEFAULTS:
            continue
        addrs = [a["local"] for a in i.get("addr_info", [])
                 if a.get("family") == "inet" and not a.get("local", "").startswith("127.")]
        if name == "lo" and not addrs:
            continue
        flags = i.get("flags", [])
        status = "up" if "UP" in flags else "administratively down"
        proto = "up" if "LOWER_UP" in flags and "UP" in flags else "down"
        rows.append(f"{name:<23}{(addrs[0] if addrs else 'unassigned'):<16}"
                    f"{('YES' if addrs else 'NO'):<4}{('manual' if addrs else 'unset'):<7}{status:<22}{proto}")
    return rows


def _blocks(config: str) -> dict[str, list[str]]:
    """running-config -> {"interface eth1": [lines], "router ospf": [lines], ...}."""
    out, cur = {}, None
    for line in config.splitlines():
        if not line.strip() or line.startswith("!"):
            cur = None if line.startswith("!") else cur
            continue
        if not line.startswith(" "):
            cur = line.strip()
            out.setdefault(cur, [])
        elif cur:
            out[cur].append(line.strip())
    return out


def ip_protocols() -> list[str]:
    rows: list[str] = []
    blocks = _blocks(_run([VTYSH, "-c", "show running-config"]))
    ospf = _jrun([VTYSH, "-c", "show ip ospf json"]) or {}
    if ospf.get("routerId"):
        rows.append('Routing Protocol is "ospf"')
        rows.append(f"  Router ID {ospf['routerId']}")
        rows.append(f"  Number of areas in this router is {len(ospf.get('areas', {}))}")
        router = next((v for k, v in blocks.items() if k.startswith("router ospf")), [])
        nets = [l.split(None, 1)[1] for l in router if l.startswith("network ")]
        explicit = [f"{k.split()[1]} (area {l.split()[-1]})" for k, v in blocks.items()
                    if k.startswith("interface ") for l in v if l.startswith("ip ospf area ")]
        passive = sorted({k.split()[1] for k, v in blocks.items() if k.startswith("interface ")
                          and "ip ospf passive" in v} |
                         {l.split()[1] for l in router if l.startswith("passive-interface ")})
        if nets:
            rows += ["  Routing for Networks:"] + [f"    {x}" for x in nets]
        if explicit:
            rows += ["  Routing on Interfaces Configured Explicitly:"] + [f"    {x}" for x in explicit]
        if passive:
            rows += ["  Passive Interface(s):"] + [f"    {x}" for x in passive]
        nbrs = (_jrun([VTYSH, "-c", "show ip ospf neighbor json"]) or {}).get("neighbors", {})
        rows.append("  Routing Information Sources:")
        rows.append(f"    {'Gateway':<16}{'Distance':<10}Interface")
        for rid, lst in sorted(nbrs.items()):
            for nb in lst if isinstance(lst, list) else [lst]:
                iface = (nb.get("ifaceName") or "").split(":")[0]
                rows.append(f"    {rid:<16}{'110':<10}{iface}")
        rows.append("  Distance: (default is 110)")
    bgp = _jrun([VTYSH, "-c", "show bgp summary json"]) or {}
    v4 = bgp.get("ipv4Unicast") or {}
    if v4.get("as"):
        if rows:
            rows.append("")
        rows.append(f'Routing Protocol is "bgp {v4["as"]}"')
        rows.append(f"  Router ID {v4.get('routerId', '?')}")
        rows.append("  Neighbor(s):")
        rows.append(f"    {'Address':<16}{'Remote AS':<11}State")
        for addr, p in sorted(v4.get("peers", {}).items()):
            rows.append(f"    {addr:<16}{str(p.get('remoteAs', '?')):<11}{p.get('state', '?')}")
        rows.append("  Distance: external 20 internal 200 local 200")
    return rows


def _cisco_mac(mac: str) -> str:
    h = mac.replace(":", "").lower()
    return ".".join(h[i:i + 4] for i in (0, 4, 8)) if len(h) == 12 else mac


def arp() -> list[str]:
    rows = [f"{'Protocol':<10}{'Address':<17}{'Age (min)':<11}{'Hardware Addr':<16}{'Type':<6}Interface"]
    for i in _jrun(["ip", "-j", "addr", "show"]) or []:
        for a in i.get("addr_info", []):
            if a.get("family") == "inet" and i.get("ifname") != "lo" and i.get("address"):
                rows.append(f"{'Internet':<10}{a['local']:<17}{'-':>9}  {_cisco_mac(i['address']):<16}"
                            f"{'ARPA':<6}{i['ifname']}")
    for nb in _jrun(["ip", "-4", "-s", "-j", "neigh", "show"]) or []:
        if not nb.get("lladdr") or "FAILED" in nb.get("state", []):
            continue
        used = nb.get("used")
        age = str(int(used) // 60) if isinstance(used, (int, float)) else "0"
        rows.append(f"{'Internet':<10}{nb['dst']:<17}{age:>9}  {_cisco_mac(nb['lladdr']):<16}"
                    f"{'ARPA':<6}{nb.get('dev', '')}")
    return rows


def clock() -> list[str]:
    t = time.time()
    return [time.strftime("*%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d} UTC " +
            time.strftime("%a %b %d %Y", time.gmtime(t))]


def dhcp_binding() -> list[str]:
    import dhcp
    return dhcp.show_binding()


def dhcp_pool() -> list[str]:
    import dhcp
    return dhcp.show_pool() or ["No DHCP pools here."]


DHCP_NOTE = ("The lab's own DHCP server (FRR has none). To change it, open this router's Classic CLI: "
             "right-click it, Console (Classic CLI).")
ANSWERS = [
    ([("ip", 2), ("interface", 1), ("brief", 1)], ip_interface_brief,
     "The lab's IOS-style view. FRR's own: `show interface brief`."),
    ([("ip", 2), ("protocols", 4)], ip_protocols, None),
    ([("ip", 2), ("arp", 1)], arp, "The lab's IOS-style view. On Linux: `ip neigh`."),
    ([("arp", 1)], arp, "The lab's IOS-style view. On Linux: `ip neigh`."),
    ([("clock", 2)], clock, None),
    ([("ip", 2), ("dhcp", 2), ("binding", 1)], dhcp_binding, DHCP_NOTE),
    ([("ip", 2), ("dhcp", 2), ("pool", 1)], dhcp_pool, DHCP_NOTE),
]


def answer(cmd: str, mode: str | None) -> tuple[list[str], str | None] | None:
    """(output lines, a tip or None) for an IOS show command FRR doesn't have."""
    do, toks = _split(cmd)
    if not toks or not _kw(toks[0], "show", 2):
        return None
    for spec, fn, note in ANSWERS:
        if _words(toks[1:], spec):
            if mode is not None and not do:
                full = "show " + " ".join(w for w, _ in spec)
                return [], f"In config mode, put `do` in front: `do {full}`."
            rows = fn()
            if fn is ip_protocols and not rows:
                return [], "No routing protocol is running yet. Start one with `router ospf`."
            return rows, note
    return None


# ---------- 3. what's different here ----------

MGMT = ("There's no login on lab devices: the console is always open, so passwords, "
        "`line vty`, SSH keys and banners don't apply here.")
NOT_HERE = "Not part of these labs: the router is FRR, the routing software, running on Linux."
TIPS = [
    (["ip", "access-group"], "On Cisco an ACL on an interface filters traffic. FRR's access-lists only "
     "filter routes; to filter traffic, put a firewall in the lab (lab builder → Firewall)."),
    (["ip", "access-list"], "FRR's access lists are `access-list NAME permit 10.0.0.0/8`, and they "
     "filter routes (in route-maps), not traffic."),
    (["ip", "nat"], "Routers here don't do NAT. The firewall device does: `nat masquerade outside` in its console."),
    (["ip", "dhcp"], "DHCP isn't part of FRR. This router has the lab's own DHCP server: open its Classic CLI "
     "(right-click the router, Console (Classic CLI)), where `ip dhcp pool` works. `show ip dhcp binding` "
     "and `show ip dhcp pool` work here too."),
    (["ip", "helper-address"], "DHCP relay isn't part of FRR. Set it in this router's Classic CLI (right-click the "
     "router, Console (Classic CLI)), under the interface: `ip helper-address` and the server's address."),
    (["ip", "domain-name"], NOT_HERE), (["ip", "domain-lookup"], NOT_HERE), (["ip", "name-server"], NOT_HERE),
    (["ip", "ssh"], MGMT), (["ip", "http"], NOT_HERE),
    (["line"], MGMT), (["username"], MGMT), (["enable", "secret"], MGMT), (["crypto"], MGMT),
    (["banner"], MGMT), (["aaa"], MGMT), (["login"], MGMT), (["transport"], MGMT), (["password"], MGMT),
    (["ntp"], NOT_HERE), (["logging"], NOT_HERE), (["snmp-server"], NOT_HERE), (["clock"], NOT_HERE),
    (["cdp"], "There's no CDP or LLDP here. The canvas shows what's cabled to what; once OSPF runs, "
     "`show ip ospf neighbor` shows the routers next door."),
    (["lldp"], "There's no CDP or LLDP here. The canvas shows what's cabled to what; once OSPF runs, "
     "`show ip ospf neighbor` shows the routers next door."),
    (["duplex"], "Lab cables are virtual, so there's no speed or duplex to set. To slow a cable down, "
     "right-click it on the canvas."),
    (["speed"], "Lab cables are virtual, so there's no speed or duplex to set. To slow a cable down, "
     "right-click it on the canvas."),
    (["mtu"], "The MTU belongs to the cable here (1500 in these labs). FRR doesn't set it."),
    (["switchport"], "That's a switch command. On a router each port is its own network. To carry VLANs "
     "to a switch, use a subinterface such as `interface eth1.10` (VLAN 10)."),
    (["encapsulation"], "Here the VLAN comes from the subinterface's name: `interface eth1.10` is VLAN 10, "
     "so there's nothing to type."),
    (["router", "eigrp"], "EIGRP isn't switched on in these labs. Use OSPF (`router ospf`), the open "
     "standard most networks run."),
    (["router", "rip"], "RIP isn't switched on in these labs. Use OSPF (`router ospf`)."),
    (["standby"], "HSRP (and VRRP) isn't switched on in these labs."),
    (["vrrp"], "VRRP isn't switched on in these labs."),
    (["spanning-tree"], "That's a switch command: open a switch's console."),
    (["vlan"], "That's a switch command: open a switch's console. Routers use subinterfaces (`interface eth1.10`)."),
    (["reload"], "To restart the lab, use Redeploy at the top of the page."),
    (["show", "cdp"], "There's no CDP or LLDP here. The canvas shows what's cabled to what; once OSPF runs, "
     "`show ip ospf neighbor` shows the routers next door."),
    (["show", "lldp"], "There's no CDP or LLDP here. The canvas shows what's cabled to what; once OSPF runs, "
     "`show ip ospf neighbor` shows the routers next door."),
    (["show", "ip", "nat"], "Routers here don't do NAT. The firewall device does: `show nat` in its console."),
    (["show", "vlan"], "That's a switch command: open a switch's console."),
    (["show", "spanning-tree"], "That's a switch command: open a switch's console."),
    (["show", "mac"], "That's a switch command: open a switch's console. Here, `show arp` lists the "
     "addresses this router has learned."),
    (["show", "tech-support"], "There's no tech-support bundle here. `show running-config` and "
     "`show ip route` cover most of it."),
    (["show", "ip", "interface"], "On this router, `show ip interface brief` gives the IOS-style table, "
     "and `show interface eth1` the details of one port."),
]
LEAST = {"show": 2, "ip": 2, "router": 2, "line": 4, "username": 4, "enable": 2, "secret": 3,
         "crypto": 3, "banner": 3, "logging": 3, "cdp": 3, "lldp": 3, "duplex": 3, "speed": 3,
         "switchport": 3, "encapsulation": 3, "eigrp": 2, "rip": 3, "standby": 3, "reload": 3,
         "vlan": 4, "spanning-tree": 4, "mac": 3, "nat": 3, "dhcp": 3, "access-group": 8,
         "access-list": 8, "helper-address": 3, "domain-name": 8, "domain-lookup": 8,
         "interface": 3, "ntp": 3, "aaa": 3, "login": 4, "transport": 4, "password": 4,
         "snmp-server": 4, "clock": 3, "tech-support": 4, "name-server": 4, "mtu": 3, "ssh": 3,
         "http": 4, "vrrp": 4}


def tip(cmd: str) -> list[str] | None:
    """What's different here for an IOS command this router doesn't have."""
    _, toks = _split(cmd)
    if toks and toks[0].lower() == "no":
        toks = toks[1:]
    for words, text in TIPS:
        if len(toks) >= len(words) and all(_kw(t, w, LEAST.get(w, 2)) for t, w in zip(toks, words)):
            return [text]
    t = translate(cmd, ports=[])
    if t and t.get("line"):
        return [f"That's the Cisco way to write it. Here it's `{t['line']}`."]
    return None
