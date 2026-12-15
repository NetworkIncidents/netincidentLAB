"""Live-state tips: look at this router after a command and say what's off.

Called by the shell after a command's output, only for commands where it
helps (OSPF neighbors/interfaces, interfaces, routes, a failed ping). Uses
read-only `vtysh -c "… json"` queries plus the hello watcher's file. It
returns nothing when all looks healthy.

Two levels:
  full   (free practice)  name the problem and the fix
  nudge  (incident live)  say what's observed and where to look, never the
                          fault itself. netincidentlab creates INCIDENT_MARKER in
                          each router while an incident runs.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import time

INCIDENT_MARKER = "/run/netincidentlab/incident-live"
HELLOS = "/run/netincidentlab/hellos.json"
VTYSH = "/usr/bin/vtysh"
FORMING = ("Init", "ExStart", "Exchange", "Loading", "Attempt", "Down")


def nudge_only() -> bool:
    return os.path.exists(INCIDENT_MARKER)


def _json(cmd: str) -> dict:
    try:
        r = subprocess.run([VTYSH, "-c", cmd], capture_output=True, text=True, timeout=5)
        return json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def _hellos() -> dict:
    try:
        with open(HELLOS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _q(s: str) -> str:
    return f"`{s}`"


def _mask(prefixlen) -> str:
    try:
        return str(ipaddress.IPv4Network(f"0.0.0.0/{int(prefixlen)}").netmask)
    except ValueError:
        return "?"


# --- OSPF neighbors ------------------------------------------------------------------

def ospf_links(only: str | None = None) -> list[str]:
    nudge = nudge_only()
    ifaces = _json("show ip ospf interface json").get("interfaces", {})
    nbrs = _json("show ip ospf neighbor json").get("neighbors", {})
    states: dict[str, dict[str, str]] = {}  # iface -> {router id: state}
    for rid, entries in nbrs.items():
        for n in entries:
            iface = n.get("ifaceName", "").split(":")[0]
            states.setdefault(iface, {})[rid] = n.get("nbrState", "")
    now = time.time()
    # Still being heard = a hello within the last ~2.5 of that router's hello
    # intervals. (Not the dead interval: by the time the neighbor is declared
    # dead, its last hello is almost that old.)
    heard_on = {
        name: {rid: h for rid, h in hs.items() if now - h["seen"] <= h["hello"] * 2.5 + 2}
        for name, hs in _hellos().items()}

    tips: list[str] = []
    for name in sorted(set(ifaces) | set(heard_on)):
        if only and name != only or name == "lo":
            continue
        heard = heard_on.get(name, {})
        i = ifaces.get(name)
        if i is None or not i.get("ospfEnabled", True):
            if heard:
                rid = next(iter(heard))
                tips += ([f"OSPF hellos from router {rid} are arriving on {name}, but this "
                          f"router isn't answering them. See which interfaces OSPF runs on: "
                          f"{_q('show ip ospf interface')}"] if nudge else
                         [f"Router {rid} is sending OSPF hellos on {name}, but OSPF isn't turned "
                          f"on for {name} here: no {_q('network')} line under "
                          f"{_q('router ospf')} covers its address.",
                          f"Add one that covers it, e.g. {_q('network <its subnet> area 0')}."])
            continue
        if not i.get("ifUp"):
            continue  # interface tips cover down links
        if i.get("timerPassiveIface"):
            if heard:
                rid, h = next(iter(heard.items()))
                tips += ([f"Router {rid} is sending OSPF hellos on {name}, but no neighbor forms "
                          f"there. Look at how OSPF is set up on {name}: "
                          f"{_q('show ip ospf interface ' + name)}"] if nudge else
                         [f"{name} is passive, but router {rid} ({h['src']}) is sending OSPF hellos "
                          f"on it. A passive interface ignores hellos, so they can't become neighbors.",
                          f"If {name} connects to a router, turn passive off: "
                          f"{_q('no ip ospf passive')} under {_q('interface ' + name)}."])
            continue
        here = states.get(name, {})
        up = {rid for rid, s in here.items() if s.startswith(("Full", "2-Way"))}
        for rid, h in heard.items():
            if rid in up:
                continue
            state = here.get(rid, "")
            if state.startswith(FORMING[:4]) and state:
                tips.append(f"The neighbor {rid} on {name} is still forming ({state.split('/')[0]}). "
                            "If it stays there for more than a minute, check that the MTU matches "
                            f"on both ends: {_q('show interface ' + name)}")
                continue
            if nudge:
                tips += [f"Hellos from router {rid} are arriving on {name}, but no neighbor forms there.",
                         "Neighbors must agree on several settings. Compare "
                         f"{_q('show ip ospf interface ' + name)} here with the same command on that router."]
                continue
            ours = {"hello": round(i.get("timerMsecs", 10000) / 1000), "dead": i.get("timerDeadSecs"),
                    "area": i.get("area"), "mask": _mask(i.get("ipAddressPrefixlen", 32))}
            diffs = []
            if (h["hello"], h["dead"]) != (ours["hello"], ours["dead"]):
                diffs.append(f"timers: {rid} says hello every {h['hello']} s (dead {h['dead']} s), "
                             f"this router every {ours['hello']} s (dead {ours['dead']} s)")
            if h["area"] != ours["area"]:
                diffs.append(f"area: {rid} is in area {h['area']}, this interface in {ours['area']}")
            if h["mask"] != ours["mask"]:
                diffs.append(f"subnet mask: {rid} uses {h['mask']}, this router {ours['mask']}")
            if diffs:
                tips.append(f"Router {rid} ({h['src']}) is sending hellos on {name}, but they aren't "
                            "neighbors. They disagree on:")
                tips += ["  - " + d for d in diffs]
                tips.append("OSPF neighbors must match on these. Change one end to match the other"
                            + (f" (on this end, {_q('no ip ospf hello-interval')} under "
                               f"{_q('interface ' + name)} puts the default 10 s back)."
                               if diffs[0].startswith("timers") and ours["hello"] != 10 else "."))
            else:
                tips.append(f"Router {rid} is sending hellos on {name} and its timers, area and mask "
                            "match, yet no neighbor forms. Check MTU and authentication on both ends.")
        if not heard and not here and not only:
            tips += ([f"No OSPF hellos are arriving on {name}, so no neighbor can form there. "
                      "Look at the router on the other end of that link."] if nudge else
                     [f"No OSPF hellos are arriving on {name}. If a router is on the other end, its "
                      "interface may be passive, shut down or not running OSPF.",
                      f"If only hosts are on {name}, make it passive: {_q('ip ospf passive')} "
                      f"under {_q('interface ' + name)}."])
    return tips


# --- interfaces -------------------------------------------------------------------------

def interfaces(only: str | None = None) -> list[str]:
    nudge = nudge_only()
    tips = []
    for name, i in sorted(_json("show interface json").items()):
        if (only and name != only) or not re.match(r"eth\d", name):
            continue
        if i.get("administrativeStatus") == "down":
            tips.append(f"{name} is down. Check how it's configured: {_q('show running-config')}"
                        if nudge else
                        f"{name} is shut down in this router's configuration. Turn it back on with "
                        f"{_q('no shutdown')} under {_q('interface ' + name)}.")
        elif i.get("operationalStatus") == "down":
            tips.append(f"{name} is switched on here, but the link is down. "
                        "The other end may be shut down.")
    return tips


# --- a ping that failed ----------------------------------------------------------------

PING_FAILED = re.compile(r"100% packet loss|Network (is )?unreachable|Host (is )?unreachable",
                         re.IGNORECASE)


def ping_failed(target: str) -> list[str]:
    try:
        ipaddress.IPv4Address(target)
    except ValueError:
        return []
    routes = _json(f"show ip route {target} json")
    best = None
    for prefix, entries in routes.items():
        for e in entries:
            if e.get("selected") or best is None:
                best = (prefix, e)
    if not best:
        return [f"This router has no route to {target}, so it drops those packets. "
                f"{_q('show ip route')} lists every network it can reach."]
    prefix, e = best
    hops = e.get("nexthops") or [{}]
    nh = hops[0]
    if e.get("protocol") in ("connected", "local") or nh.get("directlyConnected"):
        return [f"{target} is on a network directly connected to this router "
                f"({prefix} on {nh.get('interfaceName', '?')}), so no route is needed.",
                "Check the device itself: is it up, with the right address and default gateway?"]
    via = nh.get("ip", "?")
    return [f"This router sends traffic for {prefix} to {via} on {nh.get('interfaceName', '?')}, "
            "so this hop looks fine.",
            "The problem is further along, or on the way back: the replies need a route too. "
            f"{_q('traceroute ' + target)} shows how far the packets get."]


# --- which tips after which command ---------------------------------------------------------

def after(words: list[str], output: str) -> list[str]:
    """Tips after a command ran. `words` is the command with full keywords."""
    cmd = " ".join(words)
    try:
        if cmd.startswith("show ip ospf neighbor"):
            return ospf_links() + interfaces()
        if cmd.startswith("show ip ospf interface"):
            rest = [w for w in words[4:] if w != "json"]
            return ospf_links(rest[0] if rest else None)
        if cmd.startswith("show interface"):
            rest = [w for w in words[2:] if re.match(r"eth\d", w)]
            return interfaces(rest[0] if rest else None)
        if cmd.startswith("show ip route"):
            return interfaces()
        if words and words[0] == "ping" and PING_FAILED.search(output):
            return ping_failed(words[-1])
    except Exception as e:  # tips must never break the console
        return [f"(live check unavailable: {e.__class__.__name__})"]
    return []
