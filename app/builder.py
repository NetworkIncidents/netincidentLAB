"""Lab builder: turn a drawing (routers, hosts, links) into a normal lab folder.

The UI sends
  {"title": "My lab", "routing": "ospf" | "addresses" | "blank",
   "nodes": [{"id": "r1", "role": "router" | "host" | "switch", "x": 300, "y": 200}],
   "links": [{"a": "r1", "b": "r2"}],
   "vpns": [{"a": "fw1", "b": "fw2"}]  (optional: site-to-site VPNs between firewalls)
   "replace": "<lab id being edited>"  (optional)}

and we write LABS_DIR/<id>/ with plain containerlab YAML (it still runs with
`containerlab deploy`), one frr.conf per router, lab.yml, and builder.json
(the drawing, so the lab can be opened in the builder again).

Everything a beginner shouldn't have to plan is automatic:
  interfaces    eth1, eth2, … per node, in link order
  subnets       one per segment: a direct cable, or everything plugged into a
                group of cabled-together switches (see plan())
                  routers only      10.0.<n>.0/24
                  routers + hosts   10.1.<n>.0/24
                  hosts only        10.2.<n>.0/24
                routers .1, .2, …; hosts .10, .11, …; hosts' gateway = .1
  switches      a Linux bridge (br0) with STP on, no IP address
  router ids    1.1.1.1, 2.2.2.2, … in node order
Routing modes:
  ospf       addresses + OSPF area 0 (host-facing ports passive): it just works
  addresses  addresses only; the learner sets up routing (OSPF or static)
  blank      nothing on the routers; the learner does addresses and routing,
             using the plan in the lab panel
"""
from __future__ import annotations

import ipaddress
import json
import re
import shutil
import yaml

from . import labs

ROUTER_IMAGE = "netincidentlab/frr-router:10.1.0"
HOST_IMAGE = "ghcr.io/hellt/network-multitool"
# Topology lines for nodes that run FRR (routers, layer 3 switches): FRR's
# daemons need SYS_ADMIN, and /proc/sys is read-only without privileged, so
# forwarding is set here (a layer 3 switch's `no ip routing` blocks it another way).
ROUTING_NODE = [
    "      cap-add: [NET_ADMIN, SYS_ADMIN]",
    '      sysctls: { net.ipv4.ip_forward: "1", net.ipv6.conf.all.forwarding: "1" }',
]
NODE_RE = re.compile(r"^[a-z][a-z0-9-]{0,14}$")
MAX_NODES = 20
ROUTINGS = ("ospf", "addresses", "blank")
ROLES = ("router", "host", "switch", "firewall", "internet")
ZONES = ("inside", "outside", "dmz")
INTERNET_ROUTE = "10.0.0.0/8"  # what an Internet device routes back to a plain router (lab addresses)
DRAWING = "builder.json"


class BuildError(Exception):
    pass


def slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-")
    return s or "my-lab"


def is_builder_lab(lab_id: str) -> bool:
    return labs.LAB_ID_RE.match(lab_id) is not None and (labs.LABS_DIR / lab_id / DRAWING).exists()


def drawing_for(lab: dict) -> dict:
    """The drawing for a lab: its builder.json, or one made from any lab's topology
    (for "edit a copy")."""
    p = labs.LABS_DIR / lab["id"] / DRAWING
    if p.exists():
        d = json.loads(p.read_text())
        d["editing"] = lab["id"]
        return d
    nodes = [{"id": n["id"], "role": n["role"] if n["role"] in ROLES else "router",
              "x": n["x"], "y": n["y"],
              **({"cli": "classic"} if (n.get("console") or [""])[0] == "classic" else {}),
              **({"cli": "pc"} if n["role"] == "host" and (n.get("console") or [""])[0] == "pc" else {}),
              **({"dhcp": True} if n["role"] == "host" and n.get("dhcp") else {})} for n in lab["nodes"]]
    return {"title": f"{lab['title']} (copy)", "routing": "ospf", "nodes": nodes,
            "links": [{"a": l["a"]["node"], "b": l["b"]["node"]} for l in lab["links"]],
            "editing": None}


# ---------- validation ----------

def _clean(d: dict) -> dict:
    title = re.sub(r"\s+", " ", str(d.get("title") or "")).strip()[:60] or "My lab"
    routing = d.get("routing", "ospf")
    if routing not in ROUTINGS:
        raise BuildError("unknown routing choice")
    nodes, seen = [], set()
    for n in d.get("nodes") or []:
        nid = str(n.get("id", ""))
        if not NODE_RE.match(nid):
            raise BuildError(f"{nid!r}: names are lowercase letters, digits and -, starting with a letter (max 15)")
        if nid in seen:
            raise BuildError(f"two devices are called {nid}")
        if n.get("role") not in ROLES:
            raise BuildError(f"{nid}: unknown device type")
        seen.add(nid)
        x = min(max(float(n.get("x") or 0), 30), 870)
        y = min(max(float(n.get("y") or 0), 30), 530)
        node = {"id": nid, "role": n["role"], "x": round(x), "y": round(y)}
        if n["role"] == "switch":
            node["type"] = n.get("type") if n.get("type") in ("dumb", "l3") else "managed"
        if n["role"] == "router" and n.get("cli") == "classic":  # Classic CLI console (learn/classic.py)
            node["cli"] = "classic"
        if n["role"] == "host" and n.get("cli") == "pc":  # PC console (app/pcconsole.py)
            node["cli"] = "pc"
        if n["role"] == "host" and n.get("dhcp"):  # gets its address from its gateway router's DHCP server
            node["dhcp"] = True
        nodes.append(node)
    if not nodes:
        raise BuildError("add at least one device")
    if len(nodes) > MAX_NODES:
        raise BuildError(f"at most {MAX_NODES} devices per lab")
    role = {n["id"]: n["role"] for n in nodes}
    rk = lambda nid: "router" if role[nid] == "firewall" else role[nid]  # noqa: E731
    dumb = {n["id"] for n in nodes if n.get("type") == "dumb"}
    l3 = {n["id"] for n in nodes if n.get("type") == "l3"}
    links, pairs = [], set()
    for l in d.get("links") or []:
        a, b = str(l.get("a")), str(l.get("b"))
        if a not in role or b not in role:
            raise BuildError("a link points at a device that isn't there")
        if a == b:
            raise BuildError(f"{a} can't connect to itself")
        if frozenset((a, b)) in pairs:
            raise BuildError(f"{a} and {b} are already connected")
        pairs.add(frozenset((a, b)))
        link = {"a": a, "b": b}
        ends = {rk(a), rk(b)}  # a firewall cables up like a router
        if "internet" in ends:
            if ends != {"internet", "router"}:
                raise BuildError(f"{a}–{b}: connect the Internet to a router or a firewall: "
                                 "it's your network's way out, like a modem")
            links.append(link)
            continue
        # A firewall's cable: which zone that port is in (default: outside toward the Internet, else inside)
        if "firewall" in (role[a], role[b]) and l.get("zone") in ZONES:
            link["zone"] = l["zone"]
        # A layer 3 switch's port to a router can be a routed port (`no switchport`):
        # a plain cable with its own subnet, like router to router.
        if l.get("routed") and ({a, b} & l3) and ends == {"switch", "router"}:
            link["routed"] = True
            links.append(link)
            continue
        # VLAN settings only mean something on a switch port facing a router/host.
        if "switch" in ends and ends != {"switch"}:
            other = b if role[a] == "switch" else a
            if l.get("trunk") and rk(other) == "router":
                link["trunk"] = True
            else:
                try:
                    vlan = int(l.get("vlan") or 1)
                except (TypeError, ValueError):
                    raise BuildError(f"{a}–{b}: VLAN must be a number")
                if not 1 <= vlan <= 4094:
                    raise BuildError(f"{a}–{b}: VLAN must be 1 to 4094")
                if vlan != 1:
                    link["vlan"] = vlan
        # Trunks (switch–switch, or a router's trunk) may carry only some VLANs.
        # No list = all VLANs, including ones added later.
        if (ends == {"switch"} or link.get("trunk")) and l.get("allowed") is not None:
            try:
                allowed = sorted({int(v) for v in l["allowed"]})
            except (TypeError, ValueError):
                raise BuildError(f"{a}–{b}: allowed VLANs must be numbers")
            if any(not 1 <= v <= 4094 for v in allowed):
                raise BuildError(f"{a}–{b}: VLANs are 1 to 4094")
            link["allowed"] = allowed
        # A dumb switch has no VLANs: its cables carry plain, untagged traffic (VLAN 1).
        if a in dumb or b in dumb:
            for k in ("vlan", "trunk", "allowed"):
                link.pop(k, None)
            if ends == {"switch"}:
                link["allowed"] = [1]  # the managed end becomes an access port in VLAN 1
        links.append(link)
    for nid, r in role.items():
        if r == "host" and sum(nid in (l["a"], l["b"]) for l in links) > 1:
            raise BuildError(f"{nid} is a host, and hosts have one network port. Connect it to one device.")
        if r == "internet":
            # One cable per site, like an ISP with several customers. A plain router
            # can't NAT, so the Internet routes the lab's 10.x addresses back to it:
            # that only works for one of them. Every other site needs a firewall.
            plain = sorted(l["b"] if l["a"] == nid else l["a"] for l in links
                           if nid in (l["a"], l["b"]) and role[l["b"] if l["a"] == nid else l["a"]] == "router")
            if len(plain) > 1:
                raise BuildError(f"{nid} (the Internet) connects to routers {', '.join(plain)}: only one of its "
                                 "cables can go to a plain router, because a router can't NAT. Make the others "
                                 "firewalls, like the other offices of a real company.")
    # Site-to-site VPNs: two firewalls on the same Internet device (one cable each).
    vpns, vpairs = [], set()
    for v in d.get("vpns") or []:
        a, b = str(v.get("a")), str(v.get("b"))
        if a not in role or b not in role:
            raise BuildError("a VPN points at a device that isn't there")
        if role[a] != "firewall" or role[b] != "firewall":
            raise BuildError(f"VPN {a}–{b}: a site-to-site VPN joins two firewalls")
        if a == b:
            raise BuildError(f"{a} can't have a VPN to itself")
        if frozenset((a, b)) in vpairs:
            raise BuildError(f"{a} and {b} already have a VPN")
        nets = lambda f: {l["b"] if l["a"] == f else l["a"] for l in links  # noqa: E731
                          if f in (l["a"], l["b"]) and role[l["b"] if l["a"] == f else l["a"]] == "internet"}
        if not nets(a) & nets(b):
            raise BuildError(f"VPN {a}–{b}: cable both firewalls to the same Internet device first: "
                             "the tunnel runs across the internet")
        vpairs.add(frozenset((a, b)))
        vpns.append({"a": a, "b": b})
    return {"title": title, "routing": routing, "nodes": nodes, "links": links, "vpns": vpns}


# ---------- addressing ----------

def plan(d: dict) -> dict:
    """Interfaces and addresses for a clean drawing.

    A *segment* is one subnet: a direct cable between two routers/hosts, or one
    VLAN across a group of cabled-together switches. Switch ports facing a
    router/host are access ports in one VLAN (default 1), or, for a router, a
    trunk: the router then gets a subinterface (eth2.10) in every VLAN of that
    switch group (VLAN 1 stays untagged on eth2 itself) and routes between
    them, aka router-on-a-stick. Switch-to-switch cables are trunks carrying
    every VLAN.

    In a segment, routers get .1, .2, … and hosts .10, .11, …, with the first
    router as the hosts' gateway. A router that's the only router on its
    segment makes that interface OSPF-passive (no neighbors to find there)."""
    role = {n["id"]: n["role"] for n in d["nodes"]}
    order = [n["id"] for n in d["nodes"]]
    l3sw = [n["id"] for n in d["nodes"] if n.get("type") == "l3"]
    # gets addresses like a router, runs OSPF: routers, firewalls, layer 3 switches
    routes = lambda nid: role[nid] in ("router", "firewall") or nid in l3sw  # noqa: E731
    next_if = {nid: 1 for nid in order}
    ports = []                                   # per link: (a, ia, b, ib)
    for l in d["links"]:
        a, b = l["a"], l["b"]
        ports.append((a, f"eth{next_if[a]}", b, f"eth{next_if[b]}"))
        next_if[a] += 1
        next_if[b] += 1

    # switches cabled together are one LAN
    parent = {nid: nid for nid in order if role[nid] == "switch"}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, _, b, _ in ports:
        if role[a] == role[b] == "switch":
            parent[find(a)] = find(b)

    segs, seg_index = [], {}

    def seg(key):
        if key not in seg_index:
            seg_index[key] = len(segs)
            segs.append({"members": [], "net": None, "vlan": key[2] if key[0] == "lan" else None})
        return segs[seg_index[key]]

    # VLANs in use per switch group (from access ports; 1 if nothing else)
    group_vlans: dict[str, set[int]] = {}
    for l, (a, ia, b, ib) in zip(d["links"], ports):
        sw = [x for x in (a, b) if role[x] == "switch"]
        if sw and not l.get("trunk") and not l.get("routed") and len(sw) == 1:
            group_vlans.setdefault(find(sw[0]), set()).add(l.get("vlan", 1))
    for g in {find(s) for s in parent}:
        group_vlans.setdefault(g, {1})

    def carried(g, allowed):
        """VLANs a trunk in switch group g carries: all of the group's, or the allowed ones.
        (A VLAN stays one subnet across the group either way, so pruning it from a
        switch-to-switch trunk cuts that VLAN off on the far side, like a real network.)"""
        vl = group_vlans[g]
        return sorted(vl if allowed is None else vl & set(allowed))

    link_info, trunks = [], []   # per link: {"seg": segment or None, "vlan"/"trunk"}
    for i, (l, (a, ia, b, ib)) in enumerate(zip(d["links"], ports)):
        sw = [x for x in (a, b) if role[x] == "switch"]
        if not sw or l.get("routed"):               # direct cable, or an L3 switch's routed port
            s = seg(("cable", i))
            s["members"] += [(a, ia), (b, ib)]
            link_info.append({"seg": s, "routed": bool(l.get("routed"))})
        elif len(sw) == 2:                          # switch to switch: trunk
            link_info.append({"seg": None, "trunk": True, "group": find(a), "allowed": l.get("allowed")})
        else:
            g = find(sw[0])
            n, ifn = (b, ib) if a == sw[0] else (a, ia)
            if l.get("trunk"):
                trunks.append((g, n, ifn, l.get("allowed")))
                link_info.append({"seg": None, "trunk": True, "group": g, "allowed": l.get("allowed")})
            else:
                v = l.get("vlan", 1)
                s = seg(("lan", g, v))
                s["members"].append((n, ifn))
                link_info.append({"seg": s, "vlan": v, "group": g})
    # routers on trunks join every VLAN the trunk carries
    subifs: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for g, n, ifn, allowed in trunks:
        for v in carried(g, allowed):
            name = ifn if v == 1 else f"{ifn}.{v}"
            seg(("lan", g, v))["members"].append((n, name))
            subifs.setdefault((n, ifn), []).append((name, v))
    # layer 3 switches get an SVI (vlanN) in every VLAN of their switch group,
    # first in line, so they're each VLAN's gateway (.1)
    svis: dict[str, list[int]] = {}
    for s3 in l3sw:
        g = find(s3)
        for v in sorted(group_vlans[g]):
            seg(("lan", g, v))["members"].insert(0, (s3, f"vlan{v}"))
            svis.setdefault(s3, []).append(v)

    addr: dict[tuple[str, str], tuple[str, bool]] = {}
    gateway: dict[str, str] = {}
    dhcp_hosts = {n["id"] for n in d["nodes"] if n.get("dhcp")}
    dhcp: dict[str, list] = {}        # router -> its pools [{"pool", "net", "gw", "iface", "hosts"}]
    dhcp_of: dict[str, dict] = {}     # DHCP host -> {"iface", "server", "net"}
    count = {"10.0": 0, "10.1": 0, "10.2": 0}
    uplink: dict[str, str] = {}       # router/firewall -> its Internet device's address (default route)
    isp: dict[str, list] = {}         # Internet device -> [{"peer", "peer_ip", "peer_role"}], one per cable
    n_isp = 0
    for s in segs:
        net_dev = next((m for m in s["members"] if role[m[0]] == "internet"), None)
        if net_dev:  # the cable to an Internet device: an ISP-style 100.64.n.0/24 (.1 = the ISP)
            n_isp += 1
            peer = next(m for m in s["members"] if m != net_dev)
            s["net"] = f"100.64.{n_isp}.0/24"
            addr[net_dev] = (f"100.64.{n_isp}.1/24", True)
            addr[peer] = (f"100.64.{n_isp}.2/24", True)
            uplink[peer[0]] = f"100.64.{n_isp}.1"
            isp.setdefault(net_dev[0], []).append(
                {"peer": peer[0], "peer_ip": f"100.64.{n_isp}.2", "peer_role": role[peer[0]]})
            continue
        routers = [m for m in s["members"] if routes(m[0])]
        hosts = [m for m in s["members"] if role[m[0]] == "host"]
        if not s["members"]:
            continue  # switches only
        series = "10.1" if routers and hosts else "10.0" if routers else "10.2"
        count[series] += 1
        if count[series] > 250:
            raise BuildError("too many networks")
        net = f"{series}.{count[series]}"
        s["net"] = f"{net}.0/24"
        for k, m in enumerate(routers):
            addr[m] = (f"{net}.{k + 1}/24", len(routers) == 1)
        fixed = [m for m in hosts if m[0] not in dhcp_hosts]
        for k, m in enumerate(fixed):
            addr[m] = (f"{net}.{k + 10}/24", True)
            if routers:
                gateway[m[0]] = f"{net}.1"
        asking = [m for m in hosts if m[0] in dhcp_hosts]
        if asking:
            # The network's gateway (.1) is its DHCP server: fixed addresses stay
            # below .100, DHCP gives out .100 and up.
            names = ", ".join(m[0] for m in asking)
            if not routers:
                raise BuildError(f"{names} get{'s' * (len(asking) == 1)} an address by DHCP, so "
                                 f"{'its' if len(asking) == 1 else 'their'} network needs a router to give it out. "
                                 "Connect a router there, or give the host a fixed address.")
            srv = routers[0]
            if role[srv[0]] != "router":
                kind = "firewall" if role[srv[0]] == "firewall" else "layer 3 switch"
                raise BuildError(f"{names} get{'s' * (len(asking) == 1)} an address by DHCP from {srv[0]}, the "
                                 f"network's gateway, but only routers have a DHCP server so far, not a {kind}. "
                                 "Give the host a fixed address, or put a router there.")
            dhcp.setdefault(srv[0], []).append({"pool": f"LAN{count[series]}", "net": s["net"],
                                                "gw": f"{net}.1", "iface": srv[1], "hosts": [m[0] for m in asking]})
            for m in asking:
                dhcp_of[m[0]] = {"iface": m[1], "server": srv[0], "net": s["net"]}

    # nid -> [{name, addr, peer, lan, vlan?, parent?, mode?}]
    # mode (switch ports only): ("access", vlan) or ("trunk", [vlans], pruned?)
    stype = {n["id"]: n.get("type") for n in d["nodes"]}
    ifaces = {nid: [] for nid in order}
    links = []
    for (a, ia, b, ib), info in zip(ports, link_info):
        for n, ifn, peer in ((a, ia, b), (b, ib, a)):
            if role[n] == "switch" and info.get("routed"):  # L3 switch routed port
                ad, lan = addr.get((n, ifn), (None, True))
                ifaces[n].append({"name": ifn, "addr": ad, "peer": peer, "lan": lan, "routed": True})
            elif role[n] == "switch":
                if stype.get(peer) == "dumb":       # toward a dumb switch: plain VLAN 1
                    mode = ("access", 1)
                elif info.get("trunk"):
                    mode = ("trunk", carried(info["group"], info.get("allowed")), info.get("allowed") is not None)
                else:
                    mode = ("access", info.get("vlan", 1))
                ifaces[n].append({"name": ifn, "addr": None, "peer": peer, "lan": True, "mode": mode})
            elif (n, ifn) in subifs:                # router trunk: parent + subinterfaces
                for name, v in subifs[(n, ifn)]:
                    ad, lan = addr.get((n, name), (None, True))
                    e = {"name": name, "addr": ad, "peer": peer, "lan": lan, "vlan": v}
                    if name != ifn:
                        e["parent"] = ifn
                    ifaces[n].append(e)
                if not any(name == ifn for name, _ in subifs[(n, ifn)]):
                    ifaces[n].insert(len(ifaces[n]) - len(subifs[(n, ifn)]),
                                     {"name": ifn, "addr": None, "peer": peer, "lan": True})
            else:
                ad, lan = addr.get((n, ifn), (None, True))
                ifaces[n].append({"name": ifn, "addr": ad, "peer": peer, "lan": lan})
        s = info["seg"]
        if info.get("trunk"):
            vl = carried(info["group"], info.get("allowed"))
            note = "trunk" + (f", VLANs {', '.join(map(str, vl))}" if vl != [1] else "") \
                + (" (allowed list set)" if info.get("allowed") is not None else "")
            if not vl:
                note = "trunk carrying no VLANs"
        elif s:
            note = (f"VLAN {info['vlan']}, " if info.get("vlan", 1) != 1 else "") + (s["net"] or "")
        else:
            note = ""
        links.append({"a": a, "ia": ia, "b": b, "ib": ib, "net": s["net"] if s else None, "note": note})
    for s3, vl in svis.items():  # the SVIs, after the switch's ports
        for v in vl:
            ad, lan = addr.get((s3, f"vlan{v}"), (None, True))
            ifaces[s3].append({"name": f"vlan{v}", "addr": ad, "peer": f"VLAN {v}", "lan": lan, "svi": v})
    rid = {nid: ".".join([str(i + 1)] * 4) for i, nid in enumerate(n for n in order if routes(n))}
    # VLAN-aware switches only when needed: VLANs other than 1, or a trunk's allowed list
    pruned = {i["group"] for i in link_info if i.get("allowed") is not None}
    uses_vlans = {g: vl != {1} or g in pruned for g, vl in group_vlans.items()}
    # firewalls: each port's zone (a trunk's subinterfaces share their port's zone)
    zones: dict[str, dict[str, str]] = {nid: {} for nid in order if role[nid] == "firewall"}
    for l, (a, ia, b, ib) in zip(d["links"], ports):
        for n, ifn, other in ((a, ia, b), (b, ib, a)):
            if n in zones:
                z = l.get("zone") or ("outside" if role[other] == "internet" else "inside")
                for i in ifaces[n]:
                    if i["name"] == ifn or i.get("parent") == ifn:
                        zones[n][i["name"]] = z
    dns = next((i["addr"].split("/")[0] for nid in isp for i in ifaces[nid] if i["addr"]), None)

    def site(fw):
        """The networks behind a firewall's inside ports: everything reachable
        without passing another firewall or the Internet (its VPN local-networks)."""
        seen, todo, nets = {fw}, [], set()
        for i in ifaces[fw]:
            if zones[fw].get(i["name"]) == "inside":
                if i["addr"]:
                    nets.add(str(ipaddress.ip_interface(i["addr"]).network))
                if role[i["peer"]] not in ("firewall", "internet") and i["peer"] in role:
                    todo.append(i["peer"])
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            for i in ifaces[n]:
                if i["addr"]:
                    nets.add(str(ipaddress.ip_interface(i["addr"]).network))
                if i["peer"] in role and i["peer"] not in seen and role[i["peer"]] not in ("firewall", "internet"):
                    todo.append(i["peer"])
        return sorted(nets, key=ipaddress.ip_network)

    def wan(fw, other):  # fw's address on an Internet device it shares with other
        mine = {nid: i["peer_ip"] for nid, peers in isp.items() for i in peers if i["peer"] == fw}
        theirs = {nid for nid, peers in isp.items() for i in peers if i["peer"] == other}
        return next(mine[nid] for nid in sorted(mine) if nid in theirs)

    # per firewall: [{"peer", "remote", "psk", "local", "remote_nets"}]
    vpn: dict[str, list] = {}
    for k, v in enumerate(d.get("vpns") or []):
        a, b = v["a"], v["b"]
        psk = f"Lab-Vpn-Key-{k + 1}"
        for f in (a, b):
            if not site(f):
                raise BuildError(f"VPN {a}–{b}: {f} has no network behind it to share. Cable an inside port to "
                                 "a switch, host or router first.")
        vpn.setdefault(a, []).append({"peer": b, "remote": wan(b, a), "psk": psk,
                                      "local": site(a), "remote_nets": site(b)})
        vpn.setdefault(b, []).append({"peer": a, "remote": wan(a, b), "psk": psk,
                                      "local": site(b), "remote_nets": site(a)})
    return {"vpn": vpn, "ifaces": ifaces, "gateway": gateway, "links": links, "rid": rid, "role": role,
            "group": {s: find(s) for s in parent}, "uses_vlans": uses_vlans,
            "group_vlans": {g: sorted(v) for g, v in group_vlans.items()},
            "uplink": uplink, "isp": isp, "zones": zones, "dns": dns, "dhcp": dhcp, "dhcp_of": dhcp_of}


DHCP_FROM = 100  # DHCP gives out .100 and up; fixed addresses (routers .1…, hosts .10…) stay below

# Hosts' DHCP client (udhcpc, in the host image) reads this. Docker mounts
# /etc/resolv.conf, so it can be rewritten but not replaced: the DNS servers
# from DHCP are written into it in place.
DHCP_CLIENT_CONF = """# Network Incidents Lab: settings for udhcpc, the hosts' DHCP client (its stock script reads this
# at every event, $1 = the event).
# Docker mounts /etc/resolv.conf, so it can be rewritten but not replaced:
# the DNS servers from DHCP are written into it in place.
mv() {
\tif [ "$2" = /etc/resolv.conf ]; then cat "$1" > /etc/resolv.conf && rm -f "$1"; else command mv "$@"; fi
}
# The lease, for the PC console's `ipconfig /all` (DHCP server, obtained, expires).
case "$1" in
\tbound|renew) printf "server=%s\\nlease=%s\\nobtained=%s\\n" "$serverid" "$lease" "$(date +%s)" > "/tmp/netincidentlab-dhcp.$interface" ;;
\tdeconfig|nak|leasefail) rm -f "/tmp/netincidentlab-dhcp.$interface" ;;
esac
"""


def _dhcp_conf(nid: str, p: dict) -> str:
    """A router's starting DHCP config (images/frr-router/learn/dhcp.py), classic syntax."""
    out = [f"! {nid}: DHCP server, made with the Network Incidents Lab builder",
           "! Fixed addresses (routers, hosts without DHCP) stay below .100; DHCP gives out the rest."]
    for pl in p["dhcp"][nid]:
        base = pl["net"].rsplit(".", 1)[0]
        out.append(f"ip dhcp excluded-address {base}.1 {base}.{DHCP_FROM - 1}")
    out.append("!")
    for pl in p["dhcp"][nid]:
        out += [f"ip dhcp pool {pl['pool']}", f" network {_dotted(pl['net'])}", f" default-router {pl['gw']}"]
        if p["dns"]:
            out.append(f" dns-server {p['dns']}")
        out.append("!")
    return "\n".join(out) + "\n"


def _dotted(net: str) -> str:
    n = ipaddress.IPv4Network(net)
    return f"{n.network_address} {n.netmask}"


def _switch_conf(n: dict, p: dict, routing: str = "ospf") -> str:
    """A switch's startup config, in the same syntax its CLI shows (images/frr-router/learn/switch.py)."""
    nid = n["id"]
    if n.get("type") == "dumb":
        return f"! {nid}: unmanaged (dumb) switch, nothing to configure\nhostname {nid}\nend\n"
    l3 = n.get("type") == "l3"
    out = [f"! {nid}: {'layer 3' if l3 else 'managed'} switch, made with the Network Incidents Lab builder",
           f"hostname {nid}", "!"]
    if l3:
        out.append("! IP addresses and routing are in the FRR part (`show running-config` shows both)")
        if routing != "blank":  # blank labs: turning routing on is part of the exercise
            out += ["ip routing", "!"]
    # every VLAN of the switch group must exist here, or trunks won't carry it through
    for v in p["group_vlans"].get(p["group"][nid], [1]):
        if v != 1:
            out += [f"vlan {v}", "!"]
    for i in p["ifaces"][nid]:
        if i.get("svi"):
            out += [f"interface vlan{i['svi']}", "!"]
            continue
        out += [f"interface {i['name']}", f" description to {i['peer']}"]
        if i.get("routed"):
            out += [" no switchport", "!"]
            continue
        kind, *rest = i["mode"]
        if kind == "trunk":
            vl, pruned = rest
            if pruned:
                out.append(f" switchport trunk allowed vlan {','.join(map(str, vl)) or 'none'}")
            out.append(" switchport mode trunk")
        else:
            if rest[0] != 1:
                out.append(f" switchport access vlan {rest[0]}")
            out.append(" switchport mode access")
        out.append("!")
    out.append("end")
    return "\n".join(out) + "\n"


def _frr_conf(nid: str, p: dict, routing: str, l3: bool = False) -> str:
    # on a layer 3 switch, forwarding is the switch config's `ip routing`
    out = ["frr defaults traditional", f"hostname {nid}", "log stdout"] + ([] if l3 else ["ip forwarding"]) + ["!"]
    for i in p["ifaces"][nid]:
        if not i["addr"]:
            continue  # a trunk's parent port with no VLAN 1: only its subinterfaces have addresses
        out.append(f"interface {i['name']}")
        if routing == "ospf" and i["lan"]:
            out.append(" ip ospf passive")  # only hosts there: no OSPF neighbors to find
        if routing != "blank":
            out.append(f" ip address {i['addr']}")
        out.append("!")
    up = p["uplink"].get(nid)
    if up and routing == "ospf":  # plugged into the Internet: the way out for everyone
        out += [f"ip route 0.0.0.0/0 {up}", "!"]
    if routing == "ospf":
        out += ["router ospf", f" ospf router-id {p['rid'][nid]}", " network 10.0.0.0/8 area 0"]
        if up:
            out.append(" default-information originate")  # tell the other routers about the way out
        out.append("!")
    out += ["line vty", "!"]
    return "\n".join(out) + "\n"


def _firewall_conf(nid: str, p: dict, routing: str) -> str:
    """A firewall's startup config, in its CLI's syntax (images/frr-router/learn/firewall.py).
    Addresses and routes are FRR's (configs/<fw>.conf), like a router's."""
    out = [f"! {nid}: firewall, made with the Network Incidents Lab builder", f"hostname {nid}", "!"]
    if routing == "blank":  # zones, rules and NAT are the exercise
        return "\n".join(out + ["end"]) + "\n"
    zones: dict[str, list[str]] = {}
    for ifn, z in p["zones"][nid].items():
        zones.setdefault(z, []).append(ifn)
    for z in sorted(zones):
        out += [f"zone {z}"] + [f" interface {i}" for i in zones[z]] + ["!"]
    vpns = p["vpn"].get(nid, [])
    if routing == "ospf":
        rules = []
        if "inside" in zones and "outside" in zones:
            rules.append("allow from inside to outside")
        if "inside" in zones and "dmz" in zones:
            rules.append("allow from inside to dmz")
        if "dmz" in zones and "outside" in zones:
            rules.append("allow from dmz to outside")
        out += [f"rule {10 * (k + 1)} {r}" for k, r in enumerate(rules)]
        if vpns:  # the other office's networks, through the VPN, both ways
            out += ["rule 40 allow from inside to vpn", "rule 41 allow from vpn to inside"]
        out += ["!"] if rules or vpns else []
    if "outside" in zones:
        out.append("nat masquerade outside")
    if vpns:  # tunnel traffic keeps its own address (NAT would make it miss the tunnel)
        out.append("nat exempt vpn")
    if "outside" in zones or vpns:
        out.append("!")
    for v in vpns:
        out += [f"! site-to-site VPN to {v['peer']} (the mirror image of {v['peer']}'s)",
                f"vpn peer {v['peer']}", f" remote {v['remote']}", f" pre-shared-key {v['psk']}"]
        out += [f" local-network {n}" for n in v["local"]] + [f" remote-network {n}" for n in v["remote_nets"]]
        out.append("!")
    out.append("end")
    return "\n".join(out) + "\n"


def _topology(lab_id: str, d: dict, p: dict) -> str:
    out = [
        f"# {d['title']}: made with the Network Incidents Lab builder.",
        "# Plain containerlab: `containerlab deploy` works too (build",
        f"# {ROUTER_IMAGE} first, see images/frr-router/Dockerfile).",
        "# Re-open it in the builder to change it; edits here get overwritten then.",
        "# opt.* labels are read by the Network Incidents Lab app (position, role, console command).",
        f"name: {lab_id}",
        "",
        "topology:",
        "  defaults:",
        "    kind: linux",
        *([] if p["isp"] else ["    network-mode: none   # only the lab links, no Docker network"]),
        "    # Not privileged (containerlab's default is full access to this PC):",
        "    # NET_ADMIN is enough for addresses, bridges and VLANs. Routers add",
        "    # SYS_ADMIN (FRR needs it) and get forwarding from sysctls.",
        "    privileged: false",
        "    cap-add: [NET_ADMIN]",
        "  kinds:",
        "    linux:",
        f"      image: {ROUTER_IMAGE}",
        "",
        "  nodes:",
    ]
    online = bool(p["isp"])
    for n in d["nodes"]:
        nid = n["id"]
        out.append(f"    {nid}:")
        if online and n["role"] != "internet":
            out.append("      network-mode: none")
        if n["role"] in ("router", "firewall") or n.get("type") == "l3":
            out += ROUTING_NODE
        if n["role"] in ("router", "firewall"):
            fw = n["role"] == "firewall"
            if fw:
                # Our image in firewall mode: FRR routes (configs/<fw>.conf), and the
                # `firewall` CLI filters (zones, rules, NAT) from configs/<fw>-firewall.conf.
                # It forwards nothing until `firewall boot` has applied that.
                out.append("      env: { NETINCIDENTLAB_ROLE: firewall }")
            out += ["      binds:", f"        - configs/{nid}.conf:/etc/frr/frr.conf:ro"]
            if fw:
                out.append(f"        - configs/{nid}-firewall.conf:/etc/netincidentlab/firewall.conf:ro")
            serves = nid in p["dhcp"] and d["routing"] != "blank"  # blank labs: the pools are the exercise
            if serves:  # netincidentlab's DHCP server (FRR has none), started by `dhcp boot`
                out.append(f"        - configs/{nid}-dhcp.conf:/etc/netincidentlab/dhcp.conf:ro")
            # trunk to a switch: one VLAN subinterface per VLAN (FRR configures them once they appear)
            ex = []
            for i in p["ifaces"][nid]:
                if i.get("parent"):
                    ex += [f"ip link add link {i['parent']} name {i['name']} type vlan id {i['vlan']}",
                           f"ip link set {i['name']} up"]
            if fw:
                ex.append("firewall boot /etc/netincidentlab/firewall.conf")
            if serves:
                ex.append("dhcp boot /etc/netincidentlab/dhcp.conf")
            if ex:
                out += ["      exec:"] + [f"        - {c}" for c in ex]
            out.append(f"      labels: {{ opt.role: {n['role']}, opt.x: {n['x']}, opt.y: {n['y']}, "
                       f"opt.console: {'firewall' if fw else 'classic' if n.get('cli') == 'classic' else 'vtysh'} }}")
        elif n["role"] == "internet":
            # The lab's way out. Our image in Internet mode keeps Docker's network
            # (eth0, no network-mode: none), NATs the lab out through it, blocks
            # private addresses (your home network) and answers DNS. It has a cable per
            # site and routes between them (only their 100.64 addresses, like a real
            # ISP). It routes back to a plain router's networks; a firewall must NAT.
            ex = [f"ip addr add {a['addr']} dev {a['name']}" for a in p["ifaces"][nid] if a["addr"]]
            for i in p["isp"].get(nid, []):
                if i["peer_role"] == "router":
                    ex.append(f"ip route add {INTERNET_ROUTE} via {i['peer_ip']}")
            out += ["      env: { NETINCIDENTLAB_ROLE: internet }",
                    '      sysctls: { net.ipv4.ip_forward: "1" }']
            if ex:
                out += ["      exec:"] + [f"        - {c}" for c in ex]
            out.append(f"      labels: {{ opt.role: internet, opt.x: {n['x']}, opt.y: {n['y']}, opt.console: internet }}")
        elif n["role"] == "switch":
            # Our image in switch mode: a Linux bridge (STP on) driven by the
            # `switch` CLI, which applies configs/<switch>.conf once the links
            # exist. Its console is that CLI (show running-config, show vlan, …).
            # A layer 3 switch also runs FRR (its routing half) from configs/<switch>-routing.conf.
            kind = n.get("type") or "managed"
            flag = {"dumb": " --dumb", "l3": " --l3"}.get(kind, "")
            out += [f"      env: {{ NETINCIDENTLAB_ROLE: {'l3switch' if kind == 'l3' else 'switch'} }}",
                    "      binds:", f"        - configs/{nid}.conf:/etc/netincidentlab/switch.conf:ro"]
            if kind == "l3":
                out.append(f"        - configs/{nid}-routing.conf:/etc/frr/frr.conf:ro")
            out += ["      exec:", f"        - switch boot /etc/netincidentlab/switch.conf{flag}",
                    f"      labels: {{ opt.role: switch, opt.switch: {kind}, "
                    f"opt.x: {n['x']}, opt.y: {n['y']}, opt.console: switch }}"]
        else:
            out.append(f"      image: {HOST_IMAGE}")
            ex = [f"ip addr add {i['addr']} dev {i['name']}" for i in p["ifaces"][nid] if i["addr"]]
            if nid in p["gateway"]:
                ex.append(f"ip route add default via {p['gateway'][nid]}")
            if p["dns"] and ex:  # the Internet device answers DNS, like an ISP's resolver
                ex.append(f'sh -c "echo nameserver {p["dns"]} > /etc/resolv.conf"')
            if nid in p["dhcp_of"]:
                # Asks for its address, gateway and DNS server by DHCP; keeps asking
                # in the background until a server answers, then renews the lease.
                out += ["      binds:", "        - configs/dhcp-client.conf:/etc/udhcpc/udhcpc.conf:ro"]
                ex.append(f"udhcpc -i {p['dhcp_of'][nid]['iface']} -b -t 3 -T 2 -A 3 -x hostname:{nid}")
            if ex:
                out += ["      exec:"] + [f"        - {c}" for c in ex]
            out.append(f"      labels: {{ opt.role: host, opt.x: {n['x']}, opt.y: {n['y']}, "
                       f"opt.console: {'pc' if n.get('cli') == 'pc' else 'bash'} }}")
    out += ["", "  links:"] if p["links"] else ["", "  links: []"]
    for l in p["links"]:
        out.append(f'    - endpoints: ["{l["a"]}:{l["ia"]}", "{l["b"]}:{l["ib"]}"]   # {l["note"]}')
        out.append("      mtu: 1500")  # real Ethernet size (containerlab's default is 9500)
    return "\n".join(out) + "\n"


def _lab_yml(d: dict, p: dict) -> str:
    routers = [n["id"] for n in d["nodes"] if n["role"] in ("router", "firewall")]
    l3s = [n["id"] for n in d["nodes"] if n.get("type") == "l3"]
    hosts = [n["id"] for n in d["nodes"] if n["role"] == "host"]
    desc = {
        "ospf": "Built with the lab builder. Every router has its addresses and runs OSPF area 0, "
                "so the network should work as soon as it converges (about 40 seconds).",
        "addresses": "Built with the lab builder. The routers have their addresses but no routing: "
                     "each one only knows its own networks. Set up OSPF or static routes so every host can reach every other.",
        "blank": "Built with the lab builder. The routers are blank. Give each interface its address "
                 "from the plan below, then set up routing so every host can reach every other.",
    }[d["routing"]]
    obj = []
    classic = {n["id"] for n in d["nodes"] if n.get("cli") == "classic"}
    pcs = {n["id"] for n in d["nodes"] if n["role"] == "host" and n.get("cli") == "pc"}  # PC console hosts

    def port_addr(r: str, i: dict) -> str:
        if r not in classic:
            return f"{i['name']} {i['addr']}"
        m = re.match(r"^eth(\d+)(\.\d+)?$", i["name"])
        name = f"GigabitEthernet0/{int(m[1]) - 1}{m[2] or ''}" if m else i["name"]
        a = ipaddress.IPv4Interface(i["addr"])
        return f"{name} {a.ip} {a.netmask}"

    if d["routing"] == "blank":
        for r in routers + l3s:
            parts = [port_addr(r, i) for i in p["ifaces"][r] if i["addr"]]
            if parts:
                obj.append(f"{r}: " + ", ".join(f"`{x}`" for x in parts))
        if l3s:
            obj.append(f"On {l3s[0]}, turn routing on first: `conf t` → `ip routing`. SVIs get their address "
                       "under `interface vlan 10`.")
    if d["routing"] in ("addresses", "blank") and routers + l3s:
        first = (routers + l3s)[0]
        if first in classic:
            obj.append(f"On {first}, `enable` → `conf t` → `router ospf 1` → `network 10.0.0.0 0.255.255.255 area 0`, "
                       "and the same on every router. Or add static routes with `ip route`.")
        else:
            obj.append(f"On {first}, `conf t` → `router ospf` → `network 10.0.0.0/8 area 0`, "
                       "and the same on every router. Or add static routes with `ip route`.")
        if classic and first not in classic:
            obj.append(f"On Classic CLI routers ({', '.join(sorted(classic))}): `router ospf 1` → "
                       "`network 10.0.0.0 0.255.255.255 area 0`.")
    def ip(nid):
        a = p["ifaces"][nid][0]["addr"] if p["ifaces"][nid] else None
        return a.split("/")[0] if a else None

    def net(a):
        return a.rsplit(".", 1)[0]

    hosts_up = [h for h in hosts if ip(h)]
    if hosts_up:
        h = hosts_up[0]
        far = [o for o in hosts_up[1:] if net(ip(o)) != net(ip(h))]
        near = [o for o in hosts_up[1:] if net(ip(o)) == net(ip(h))]
        if near:
            obj.append(f"Open {h} and run `ping {ip(near[0])}` ({near[0]}, same LAN). "
                       "No router needed: the switch delivers it.")
        if far:
            obj.append(f"Open {h} and run `ping {ip(far[0])}` ({far[0]}). Which path do the packets take?")
    for r, pools in p["dhcp"].items():
        asking = [h for pl in pools for h in pl["hosts"]]
        h, iface = asking[0], p["dhcp_of"][asking[0]]["iface"]
        where = "its Classic CLI, after `enable`" if r in classic else \
            f"its Classic CLI: right-click {r}, Console (Classic CLI)"
        who = f"{', '.join(asking[:-1])} and {asking[-1]}" if len(asking) > 1 else h
        if d["routing"] == "blank":
            for pl in pools:
                base = pl["net"].rsplit(".", 1)[0]
                obj.append(f"{', '.join(pl['hosts'])} ask{'s' * (len(pl['hosts']) == 1)} for an address by DHCP, but "
                           f"nobody answers yet. On {r} ({where}), once its port has its address: `conf t` → "
                           f"`ip dhcp excluded-address {base}.1 {base}.{DHCP_FROM - 1}` → `ip dhcp pool {pl['pool']}` → "
                           f"`network {_dotted(pl['net'])}` → `default-router {pl['gw']}`"
                           + (f" → `dns-server {p['dns']}`" if p["dns"] else "")
                           + f". {'It keeps' if len(pl['hosts']) == 1 else 'They keep'} asking, so "
                           f"{'it gets' if len(pl['hosts']) == 1 else 'they get'} an address within seconds.")
        else:
            obj.append(f"{who} get{'s' * (len(asking) == 1)} {'its' if len(asking) == 1 else 'their'} address by DHCP "
                       f"from {r}. On {h}, " + ("`ipconfig /all`" if h in pcs else f"`ip addr show {iface}` and `ip route`")
                       + f". On {r} ({where}), "
                       "`show ip dhcp binding` and `show ip dhcp pool`.")
            if r == next(iter(p["dhcp"])):  # once per lab is enough
                obj.append(f"Capture {h}'s cable, then run `ipconfig /release` and `ipconfig /renew` on {h}: "
                           "Release, then Discover, Offer, Request, Ack." if h in pcs else
                           f"Capture {h}'s cable, then run `udhcpc -i {iface} -q` on {h} (ask again, quit once it "
                           "has an address): Discover, Offer, Request, Ack.")
    switches = [n["id"] for n in d["nodes"] if n["role"] == "switch"]
    if switches:
        obj.append(f"On {switches[0]}, run `show mac address-table` to see which MAC address it learned on "
                   "which port, and `show spanning-tree` to see each port's role and state.")
    vsw = [s for s in switches if p["uses_vlans"].get(p["group"][s])
           and next(n for n in d["nodes"] if n["id"] == s).get("type") != "dumb"]
    if vsw:
        obj.append(f"On {vsw[0]}, run `show vlan brief` and `show interfaces trunk`: access ports belong to one VLAN, "
                   "trunks carry several, tagged. Capture a trunk cable to see the VLAN tags.")
    if l3s:
        obj.append(f"On {l3s[0]}, run `show ip interface brief` and `show ip route`: it routes between its VLANs "
                   "itself, each VLAN's gateway is its `interface vlanN` (SVI).")
    plain = [r for r in routers if r not in [n["id"] for n in d["nodes"] if n["role"] == "firewall"]]
    if plain:
        obj.append(f"On {plain[0]} ({'Classic CLI, after `enable`' if plain[0] in classic else 'vtysh'}), run `show ip route`"
                   + (" and `show ip ospf neighbor`." if d["routing"] == "ospf" else "."))
    fws = [n["id"] for n in d["nodes"] if n["role"] == "firewall"]
    for fw in fws:
        if d["routing"] == "blank":
            obj.append(f"On {fw} (firewall CLI), put each interface in a zone (`conf t` → `zone inside` → "
                       "`interface eth2`), allow traffic with a rule (`rule 10 allow from inside to outside`) "
                       "and, toward the Internet, `nat masquerade outside`.")
        elif d["routing"] == "addresses":
            obj.append(f"On {fw}, `show rules`: nothing is allowed through yet (default deny). "
                       "Write the rules: `conf t` → `rule 10 allow from inside to outside`.")
        else:
            obj.append(f"On {fw}, run `show zones`, `show rules` and `show nat`. Then ping out from a host "
                       "and run `show connections`: that's the firewall remembering what it let out.")
    for nid, i in ((nid, i) for nid, peers in p["isp"].items() for i in peers):
        isp_ip = next(a["addr"].split("/")[0] for a in p["ifaces"][nid]
                      if a["addr"] and a["addr"].startswith(i["peer_ip"].rsplit(".", 1)[0] + "."))
        if d["routing"] != "ospf":
            obj.append(f"On {i['peer']}, add the way out: `ip route 0.0.0.0/0 {isp_ip}` (the Internet device"
                       + (", plus `default-information originate` under `router ospf` to share it)."
                          if len(routers) > 1 else ")."))
        if i["peer_role"] == "router":
            obj.append(f"{nid} is the real internet, through this PC. From a host, `ping 1.1.1.1` and "
                       f"`nslookup example.com`. {nid} lets your 10.x addresses out (it NATs them itself).")
        else:
            obj.append(f"{nid} is the real internet, through this PC. Like a real ISP it only routes "
                       f"{i['peer']}'s own address, so {i['peer']} must NAT the office (`nat masquerade outside`). "
                       f"From a host: `ping 1.1.1.1`, `nslookup example.com`, `curl http://{isp_ip}/`.")
    for nid, peers in p["isp"].items():
        if len(peers) > 1:
            sites = [i["peer"] for i in peers]
            obj.append(f"{nid} connects {len(sites)} sites ({', '.join(sites)}), like the internet between a company's "
                       f"offices: they reach each other's 100.64 addresses, but not the networks behind them "
                       f"(those are private{': only the VPN joins them' if d.get('vpns') else ''}). "
                       f"From {sites[0]}, `ping {peers[1]['peer_ip']}`.")
    for v in d.get("vpns") or []:
        a, b = v["a"], v["b"]
        va = next(x for x in p["vpn"][a] if x["peer"] == b)
        if d["routing"] == "blank":
            obj.append(f"Join {a} and {b} with a site-to-site VPN. On {a}: `conf t` → `vpn peer {b}` → "
                       f"`remote {va['remote']}`, `pre-shared-key {va['psk']}`, "
                       + ", ".join(f"`local-network {n}`" for n in va["local"]) + ", "
                       + ", ".join(f"`remote-network {n}`" for n in va["remote_nets"])
                       + f". Then the mirror image on {b}. Tunnel traffic needs rules "
                       "(`rule 40 allow from inside to vpn`, `rule 41 allow from vpn to inside`) and `nat exempt vpn`.")
        elif d["routing"] == "addresses":
            obj.append(f"{a} and {b} have a site-to-site VPN (`show vpn`), but no rule lets traffic into it yet. "
                       f"On both: `rule 40 allow from inside to vpn` and `rule 41 allow from vpn to inside`.")
        else:
            obj.append(f"On {a}, run `show vpn`: the tunnel to {b}, its state and packet counts. Compare the "
                       f"`vpn peer` blocks in both firewalls' `show running-config`: what's mirrored?")
        hs = [h for h in hosts_up if any(ipaddress.ip_address(ip(h)) in ipaddress.ip_network(n) for n in va["local"])]
        ht = [h for h in hosts_up if any(ipaddress.ip_address(ip(h)) in ipaddress.ip_network(n) for n in va["remote_nets"])]
        if hs and ht:
            obj.append(f"From {hs[0]}, `ping {ip(ht[0])}` ({ht[0]}, the other office). Capture it: on the office cables "
                       f"it's ICMP, on the internet cables it's ESP, encrypted.")
    meta = {
        "title": d["title"],
        "description": desc,
        "note": "Your router changes last until the lab is redeployed. Saving (write memory) "
                "is switched off to keep the lab clean, so it will say the write failed. That's expected.",
        "objectives": obj,
    }
    if d["routing"] == "ospf":
        # Same idea as ospf-triangle: lets incidents wait for a healthy network.
        meta["ready"] = [{"name": f"{r} has its OSPF neighbors", "node": r, "cmd": 'vtysh -c "show ip ospf neighbor"',
                          "expect": "".join(f"(?=.*Full[^\\n]*{re.escape(i['name'])}:)" for i in p["ifaces"][r] if not i["lan"])}
                         for r in routers + l3s if any(not i["lan"] and i["addr"] for i in p["ifaces"][r])]
        for h, info in p["dhcp_of"].items():
            meta["ready"].append({"name": f"{h} has its address from DHCP", "node": h,
                                  "cmd": f"ip -4 addr show {info['iface']}",
                                  "expect": "inet " + re.escape(info["net"].rsplit(".", 1)[0] + ".")})
        for v in d.get("vpns") or []:
            remote = next(x["remote"] for x in p["vpn"][v["a"]] if x["peer"] == v["b"])
            meta["ready"].append({"name": f"the VPN {v['a']}–{v['b']} is up", "node": v["a"],
                                  "cmd": 'firewall -c "show vpn"',
                                  "expect": f"{re.escape(v['b'])}\\s+{re.escape(remote)}\\s+UP"})
    return "# Made by the Network Incidents Lab builder.\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=100)


# ---------- saving ----------

def save(d: dict) -> str:
    """Write the lab folder. Returns the lab id. The caller makes sure the old
    lab isn't running."""
    clean = _clean(d)
    replace = d.get("replace")
    if replace is not None and not is_builder_lab(str(replace)):
        raise BuildError("only labs made with the builder can be changed; save a copy instead")
    lab_id = slug(clean["title"])
    target = labs.LABS_DIR / lab_id
    if target.exists() and lab_id != replace:
        if not is_builder_lab(lab_id):
            raise BuildError(f"there's already a lab called {lab_id}; pick another title")
        raise BuildError(f"there's already a builder lab called {lab_id}; pick another title or open that one")
    p = plan(clean)
    files = {
        "topology.clab.yml": _topology(lab_id, clean, p),
        "lab.yml": _lab_yml(clean, p),
        DRAWING: json.dumps(clean, indent=1) + "\n",
    }
    for n in clean["nodes"]:
        if n["role"] in ("router", "firewall"):
            files[f"configs/{n['id']}.conf"] = _frr_conf(n["id"], p, clean["routing"])
            if n["id"] in p["dhcp"] and clean["routing"] != "blank":
                files[f"configs/{n['id']}-dhcp.conf"] = _dhcp_conf(n["id"], p)
            if n["role"] == "firewall":
                files[f"configs/{n['id']}-firewall.conf"] = _firewall_conf(n["id"], p, clean["routing"])
        elif n["role"] == "switch":
            files[f"configs/{n['id']}.conf"] = _switch_conf(n, p, clean["routing"])
            if n.get("type") == "l3":
                files[f"configs/{n['id']}-routing.conf"] = _frr_conf(n["id"], p, clean["routing"], l3=True)
    if p["dhcp_of"]:
        files["configs/dhcp-client.conf"] = DHCP_CLIENT_CONF
    # Write next to the target, then swap, so a failure never leaves half a lab.
    tmp = labs.LABS_DIR / f".{lab_id}.saving"
    shutil.rmtree(tmp, ignore_errors=True)
    for rel, text in files.items():
        f = tmp / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    if replace:
        old = labs.LABS_DIR / str(replace)
        # keep containerlab's runtime folder only if the id is unchanged
        if old.exists():
            if replace == lab_id:
                for rt in old.glob("clab-*"):
                    shutil.move(str(rt), str(tmp / rt.name))
            shutil.rmtree(old)
    shutil.rmtree(target, ignore_errors=True)
    tmp.rename(target)
    return lab_id


def delete(lab_id: str) -> None:
    if not is_builder_lab(lab_id):
        raise BuildError("only labs made with the builder can be deleted here")
    shutil.rmtree(labs.LABS_DIR / lab_id)
