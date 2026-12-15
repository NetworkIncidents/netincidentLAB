#!/usr/bin/env python3
"""netincidentlab DHCP: a DHCP server and relay for lab routers.

FRR has no DHCP, so this module keeps its own small configuration and runs
dnsmasq (DHCP only, its DNS switched off) to do the work:

  pools       ip dhcp pool NAME / network / default-router / dns-server /
              domain-name / lease, plus ip dhcp excluded-address
  relay       interface ethN / ip helper-address A  (several allowed)

The model lives in /run/netincidentlab/dhcp.json; every change rewrites
/run/netincidentlab/dhcp.conf and restarts dnsmasq only when that file changed.
Leases are dnsmasq's lease file (/run/netincidentlab/dhcp.leases). The Classic
CLI uses the functions here; this file is also a small command line:

  dhcp boot FILE        apply a lab's starting DHCP config (at deploy)
  dhcp -c LINE [-c …]   config or show lines, classic syntax (scripts, checks)
  dhcp show binding|pool|config
  dhcp json             the model plus leases, for tools

Addresses: a pool gives out its network's addresses minus the excluded ones,
lowest first. Before offering one, the server pings it, so a device already
using it (one with a fixed address) isn't handed out twice.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time

RUN = "/run/netincidentlab"
MODEL = f"{RUN}/dhcp.json"
CONF = f"{RUN}/dhcp.conf"
LEASES = f"{RUN}/dhcp.leases"
LOG = f"{RUN}/dhcp.log"
PID = f"{RUN}/dhcp.pid"
STARTUP = "/etc/netincidentlab/dhcp.conf"
DEFAULT_LEASE = 86400
MIN_LEASE = 120  # dnsmasq's shortest lease


USAGE = """usage:
  dhcp boot FILE        apply a lab's starting DHCP config
  dhcp -c LINE [-c …]   config or show lines, classic syntax:
                        dhcp -c "ip dhcp pool LAN" -c "network 10.1.1.0 255.255.255.0"
                        dhcp -c "show ip dhcp binding"
  dhcp show binding|pool|config
  dhcp json"""


class Refused(Exception):
    """A config line that can't be applied; the message says why."""


# ---------- the model ----------

def empty() -> dict:
    return {"excluded": [], "pools": {}, "helpers": {}}


def load() -> dict:
    try:
        with open(MODEL) as f:
            m = json.load(f)
    except (OSError, ValueError):
        return empty()
    for k, v in empty().items():
        m.setdefault(k, v)
    return m


def save(m: dict) -> None:
    os.makedirs(RUN, exist_ok=True)
    tmp = MODEL + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f, indent=1)
    os.replace(tmp, MODEL)
    apply(m)


NAME_OK = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
DOMAIN_OK = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,62}[A-Za-z0-9])?$")


def pool(m: dict, name: str) -> dict:
    if not NAME_OK.match(name):
        raise Refused("A pool name is letters, digits, dots, dashes or underscores (up to 32).")
    return m["pools"].setdefault(name, {"network": None, "routers": [], "dns": [], "domain": None,
                                        "lease": DEFAULT_LEASE})


# ---------- addresses ----------

def _ip(t: str) -> str | None:
    try:
        return str(ipaddress.IPv4Address(t))
    except ValueError:
        return None


def mask_len(t: str) -> int | None:
    t = t.lstrip("/")
    if t.isdigit():
        return int(t) if 0 <= int(t) <= 32 else None
    try:
        return ipaddress.IPv4Network(f"0.0.0.0/{t}").prefixlen
    except ValueError:
        return None


def dotted(net: str) -> str:
    n = ipaddress.IPv4Network(net)
    return f"{n.network_address} {n.netmask}"


def excluded_set(m: dict) -> list[tuple[int, int]]:
    return [(int(ipaddress.IPv4Address(a)), int(ipaddress.IPv4Address(b))) for a, b in m["excluded"]]


def ranges(m: dict, net: str) -> list[tuple[str, str]]:
    """The addresses a pool can give out, as (first, last) runs."""
    n = ipaddress.IPv4Network(net)
    if n.prefixlen >= 31:
        return []
    lo, hi = int(n.network_address) + 1, int(n.broadcast_address) - 1
    cut = sorted((max(a, lo), min(b, hi)) for a, b in excluded_set(m) if b >= lo and a <= hi)
    out, cur = [], lo
    for a, b in cut:
        if a > cur:
            out.append((cur, a - 1))
        cur = max(cur, b + 1)
    if cur <= hi:
        out.append((cur, hi))
    return [(str(ipaddress.IPv4Address(a)), str(ipaddress.IPv4Address(b))) for a, b in out]


def pool_size(m: dict, net: str) -> tuple[int, int]:
    """(addresses in the network, how many of them can be given out)."""
    n = ipaddress.IPv4Network(net)
    total = max(n.num_addresses - 2, 0)
    free = sum(int(ipaddress.IPv4Address(b)) - int(ipaddress.IPv4Address(a)) + 1 for a, b in ranges(m, net))
    return total, free


def iface_addrs() -> dict[str, list[str]]:
    """{ifname: ["10.1.1.1/24", …]} from the kernel."""
    try:
        data = json.loads(subprocess.run(["ip", "-j", "addr", "show"], capture_output=True, text=True,
                                         timeout=5).stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return {i["ifname"]: [f"{a['local']}/{a['prefixlen']}" for a in i.get("addr_info", [])
                          if a.get("family") == "inet"] for i in data}


def lease_text(sec: int | None) -> str:
    if not sec:
        return "infinite"
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    mins = r // 60
    parts = [f"{d} day{'s' * (d != 1)}"] if d else []
    parts += [f"{h} hour{'s' * (h != 1)}"] if h else []
    parts += [f"{mins} minute{'s' * (mins != 1)}"] if mins else []
    return ", ".join(parts) or f"{sec} seconds"


# ---------- dnsmasq ----------

def render(m: dict, addrs: dict[str, list[str]] | None = None) -> str:
    """dnsmasq's config for this model (empty string: nothing to run)."""
    addrs = iface_addrs() if addrs is None else addrs
    body = []
    for i, (name, p) in enumerate(m["pools"].items()):
        if not p.get("network"):
            continue
        tag, net = f"p{i}", ipaddress.IPv4Network(p["network"])
        lease = p.get("lease")
        lt = "infinite" if not lease else str(max(int(lease), MIN_LEASE))
        body.append(f"# pool {name}")
        runs = ranges(m, p["network"])
        # a pool with nothing left to give still has to claim its network,
        # so requests from it are refused instead of ignored: a zero-length run
        for a, b in runs or [(str(net.network_address), str(net.network_address))]:
            body.append(f"dhcp-range=set:{tag},{a},{b},{net.netmask},{lt}" if runs
                        else f"dhcp-range=set:{tag},{a},static,{net.netmask},{lt}")
        # Only what the pool says: no default router or DNS server unless configured
        body.append(f"dhcp-option=tag:{tag},option:router" + "".join(f",{r}" for r in p.get("routers", [])))
        body.append(f"dhcp-option=tag:{tag},option:dns-server" + "".join(f",{d}" for d in p.get("dns", [])))
        if p.get("domain"):
            body.append(f"dhcp-option=tag:{tag},option:domain-name,{p['domain']}")
    for ifname, helpers in sorted(m["helpers"].items()):
        local = (addrs.get(ifname) or [None])[0]
        if not local:
            continue  # no address on that interface yet: nothing to relay from
        for h in helpers:
            body.append(f"dhcp-relay={local.split('/')[0]},{h}")
    if not body:
        return ""
    head = ["# written by netincidentlab (learn/dhcp.py): DHCP only, no DNS",
            "port=0", "no-resolv", "no-hosts", "bind-dynamic", "except-interface=lo",
            f"dhcp-leasefile={LEASES}", "dhcp-authoritative", "dhcp-sequential-ip",
            f"log-facility={LOG}", f"pid-file={PID}"]
    return "\n".join(head + body) + "\n"


def running_pid() -> int | None:
    try:
        with open(PID) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        with open(f"/proc/{pid}/comm") as f:
            return pid if f.read().strip() == "dnsmasq" else None
    except (OSError, ValueError):
        return None


def stop() -> None:
    pid = running_pid()
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    for _ in range(50):
        if not running_pid():
            break
        time.sleep(0.05)


def apply(m: dict | None = None, force: bool = False) -> None:
    """Make dnsmasq match the model: start, restart (only if its config changed) or stop."""
    m = load() if m is None else m
    text = render(m)
    try:
        with open(CONF) as f:
            old = f.read()
    except OSError:
        old = None
    if not text:
        stop()
        if old:
            os.remove(CONF)
        return
    if text == old and running_pid() and not force:
        return
    with open(CONF, "w") as f:
        f.write(text)
    stop()
    open(LOG, "w").close()  # the log covers the config that's running now
    subprocess.run(["dnsmasq", f"--conf-file={CONF}"], capture_output=True, timeout=10, start_new_session=True)


def refresh() -> None:
    """After an interface address changed: the relay's own address may have too."""
    m = load()
    if m["helpers"]:
        time.sleep(0.3)  # FRR hands the new address to the kernel just after it answers
        apply(m)


# ---------- leases ----------

def leases() -> list[dict]:
    out = []
    try:
        with open(LEASES) as f:
            for line in f:
                p = line.split()
                if len(p) >= 4 and _ip(p[2]):
                    out.append({"expires": int(p[0]), "mac": p[1], "ip": p[2],
                                "host": "" if p[3] == "*" else p[3]})
    except OSError:
        pass
    return sorted(out, key=lambda l: int(ipaddress.IPv4Address(l["ip"])))


def clear(ip: str | None = None) -> int:
    """Forget leases (all, or one address). Returns how many were removed."""
    have = leases()
    gone = [l for l in have if ip in (None, l["ip"])]
    if not gone:
        return 0
    running = running_pid()
    stop()
    keep = [l for l in have if l not in gone]
    try:
        with open(LEASES) as f:
            lines = [ln for ln in f if any(ln.split()[2:3] == [l["ip"]] for l in keep)]
        with open(LEASES, "w") as f:
            f.writelines(lines)
    except OSError:
        pass
    if running:
        apply(force=True)
    return len(gone)


def pool_of(m: dict, ip: str) -> str | None:
    a = ipaddress.IPv4Address(ip)
    for name, p in m["pools"].items():
        if p.get("network") and a in ipaddress.IPv4Network(p["network"]):
            return name
    return None


def recent_log(lines: int = 200, minutes: int = 10) -> list[str]:
    """The server's last log lines from the past few minutes."""
    try:
        with open(LOG, errors="replace") as f:
            tail = f.readlines()[-lines:]
    except OSError:
        return []
    now, out = time.time(), []
    for line in tail:
        try:
            t = time.mktime(time.strptime(f"{time.localtime().tm_year} {line[:15]}", "%Y %b %d %H:%M:%S"))
        except ValueError:
            continue
        if now - t < minutes * 60:
            out.append(line)
    return out


def unanswered() -> list[str]:
    """Recent requests the server couldn't answer, from its log (newest last, at most 3)."""
    out = []
    for line in recent_log():
        m = re.search(r"no address range available for DHCP request via (\S+)", line)
        if m:
            out.append(f"requests via {m[1]} matched no pool's network")
            continue
        m = re.search(r"DHCP\w*\((\S+)\) (?:\S+ )?(\S+) no address available", line)
        if m:
            out.append(f"a request from {m[2]} (arriving on {m[1]}) found no free address in its pool")
    out = list(dict.fromkeys(reversed(out)))[:3]
    return out[::-1]


# ---------- shows ----------

def mac_dotted(mac: str) -> str:
    h = mac.replace(":", "").lower()
    return ".".join(h[i:i + 4] for i in range(0, 12, 4)) if len(h) == 12 else mac


def show_binding(name_of=lambda n: n) -> list[str]:
    rows = [f"{'IP address':<17}{'Client MAC':<17}{'Lease expires':<24}{'Type':<11}Host"]
    for l in leases():
        exp = "never" if l["expires"] == 0 else time.strftime("%b %d %Y %I:%M %p", time.localtime(l["expires"]))
        rows.append(f"{l['ip']:<17}{mac_dotted(l['mac']):<17}{exp:<24}{'Automatic':<11}{l['host']}")
    return rows


def show_pool() -> list[str]:
    m = load()
    if not m["pools"]:
        return []
    have = leases()
    rows = []
    for name, p in m["pools"].items():
        rows.append(f"Pool {name} :")
        if not p.get("network"):
            rows.append(" Network          : not set yet (`network A.B.C.D M.M.M.M`)")
            rows.append("")
            continue
        total, free = pool_size(m, p["network"])
        mine = [l for l in have if pool_of(m, l["ip"]) == name]
        rows += [f" Network          : {dotted(p['network'])}",
                 f" Default router   : {' '.join(p.get('routers', [])) or 'none'}",
                 f" DNS server       : {' '.join(p.get('dns', [])) or 'none'}"]
        if p.get("domain"):
            rows.append(f" Domain name      : {p['domain']}")
        rows += [f" Lease time       : {lease_text(p.get('lease'))}",
                 f" Addresses        : {total} in the network, {total - free} excluded, {free} to give out",
                 f" Leased           : {len(mine)}"]
        for a, b in ranges(m, p["network"])[:4]:
            rows.append(f"   gives out {a} - {b}")
        rows.append("")
    return rows


def config_lines(m: dict | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """(global lines, {ifname: interface lines}), written the classic way."""
    m = load() if m is None else m
    top = []
    for a, b in m["excluded"]:
        top.append(f"ip dhcp excluded-address {a}" + (f" {b}" if b != a else ""))
    if m["excluded"]:
        top.append("!")
    for name, p in m["pools"].items():
        top.append(f"ip dhcp pool {name}")
        if p.get("network"):
            top.append(f" network {dotted(p['network'])}")
        if p.get("routers"):
            top.append(f" default-router {' '.join(p['routers'])}")
        if p.get("dns"):
            top.append(f" dns-server {' '.join(p['dns'])}")
        if p.get("domain"):
            top.append(f" domain-name {p['domain']}")
        lease = p.get("lease")
        if lease != DEFAULT_LEASE:
            if not lease:
                top.append(" lease infinite")
            else:
                d, r = divmod(int(lease), 86400)
                h, r = divmod(r, 3600)
                top.append(f" lease {d}" + (f" {h}" if h or r else "") + (f" {r // 60}" if r else ""))
        top.append("!")
    per_if = {n: [f"ip helper-address {h}" for h in hs] for n, hs in m["helpers"].items() if hs}
    return top, per_if


# ---------- changes (used by the Classic CLI and by `dhcp -c`) ----------

def set_network(m: dict, name: str, ip: str, plen: int) -> None:
    net = ipaddress.IPv4Network(f"{ip}/{plen}", strict=False)
    if str(net.network_address) != ip:
        raise Refused(f"{ip} isn't the start of a network with that mask: did you mean "
                      f"{net.network_address} {net.netmask}?")
    if plen > 30:
        raise Refused("That network is too small to give addresses out of.")
    for other, p in m["pools"].items():
        if other != name and p.get("network") and ipaddress.IPv4Network(p["network"]).overlaps(net):
            raise Refused(f"Pool {other} already covers {dotted(p['network'])}.")
    pool(m, name)["network"] = str(net)


def set_lease(m: dict, name: str, days: int, hours: int = 0, mins: int = 0) -> None:
    sec = days * 86400 + hours * 3600 + mins * 60
    if sec == 0:
        raise Refused("A lease can't be 0. For one that never ends: `lease infinite`.")
    if sec < MIN_LEASE:
        raise Refused("The shortest lease here is 2 minutes.")
    pool(m, name)["lease"] = sec


def exclude(m: dict, a: str, b: str | None, no: bool = False) -> None:
    b = b or a
    if int(ipaddress.IPv4Address(b)) < int(ipaddress.IPv4Address(a)):
        raise Refused("The second address must not be lower than the first.")
    if no:
        if [a, b] not in m["excluded"]:
            raise Refused("There's no exclusion with exactly those addresses (see `show running-config`).")
        m["excluded"].remove([a, b])
    elif [a, b] not in m["excluded"]:
        m["excluded"].append([a, b])


def helper(m: dict, ifname: str, ip: str, no: bool = False) -> None:
    hs = m["helpers"].setdefault(ifname, [])
    if no:
        if ip in hs:
            hs.remove(ip)
        if not hs:
            del m["helpers"][ifname]
    elif ip not in hs:
        hs.append(ip)


# ---------- a tiny line interpreter: boot files and `dhcp -c` ----------

GI = re.compile(r"^g\w*?(\d+)/(\d+)(\.\d+)?$", re.I)


def ifname(tok: str) -> str | None:
    m = GI.match(tok)
    if m and m[1] == "0":
        return f"eth{int(m[2]) + 1}{m[3] or ''}"
    return tok if re.match(r"^(eth\d+(\.\d+)?|vlan\d+|loopback\d+)$", tok) else None


class Lines:
    """Reads classic-style DHCP lines, keeping the pool / interface context."""

    def __init__(self, model: dict | None = None, dry: bool = False):
        self.pool: str | None = None
        self.iface: str | None = None
        self.m = load() if model is None else model
        self.dry = dry  # just build the model (reading a startup file), change nothing

    def run(self, line: str) -> list[str]:
        """Apply one line. Returns output lines; raises Refused."""
        t = line.split()
        if not t or t[0].startswith("!"):
            return []
        no = t[0] == "no"
        w = t[1:] if no else t
        indented = line[:1].isspace()
        if w[:2] == ["show", "ip"] or w[:1] == ["show"]:
            what = w[-1]
            if what.startswith("bind"):
                return show_binding()
            if what.startswith("pool"):
                return show_pool()
            if what.startswith("conf") or what.startswith("run"):
                top, per = config_lines(self.m)
                return top + [f"interface {n}\n " + "\n ".join(ls) for n, ls in per.items()]
            raise Refused(f"Unknown show: {line.strip()}")
        if w[:3] == ["clear", "ip", "dhcp"] and len(w) >= 4:
            n = clear(None if w[4:5] in ([], ["*"]) else w[4])
            return [f"{n} lease(s) cleared"]
        if w[:3] == ["ip", "dhcp", "pool"] and len(w) == 4:
            self.pool, self.iface = w[3], None
            if no:
                self.m["pools"].pop(w[3], None)
                self.pool = None
            else:
                pool(self.m, w[3])
            return self._save()
        if w[:3] == ["ip", "dhcp", "excluded-address"] and len(w) in (4, 5) and all(_ip(x) for x in w[3:]):
            self.pool = self.iface = None
            exclude(self.m, w[3], w[4] if len(w) == 5 else None, no)
            return self._save()
        if w[:1] == ["interface"] and len(w) == 2:
            self.pool, self.iface = None, ifname(w[1])
            if not self.iface:
                raise Refused(f"Unknown interface {w[1]}")
            return []
        if w[:2] == ["ip", "helper-address"] and len(w) == 3 and _ip(w[2]):
            if not self.iface:
                raise Refused("`ip helper-address` goes under an interface.")
            helper(self.m, self.iface, w[2], no)
            return self._save()
        if self.pool and (indented or w[0] in ("network", "default-router", "dns-server", "domain-name", "lease")):
            return self._pool_line(w, no)
        if w[:1] in (["exit"], ["end"]):
            self.pool = self.iface = None
            return []
        if self.iface and indented:
            return []  # other interface settings belong to the router, not DHCP
        raise Refused(f"Not a DHCP command: {line.strip()}")

    def _pool_line(self, w: list[str], no: bool) -> list[str]:
        p = pool(self.m, self.pool)
        if w[0] == "network":
            if no:
                p["network"] = None
            else:
                plen = mask_len(w[2]) if len(w) == 3 else (int(w[1].split("/")[1]) if "/" in w[1] else None)
                ip = w[1].split("/")[0]
                if plen is None or not _ip(ip):
                    raise Refused("Usage: network A.B.C.D M.M.M.M")
                set_network(self.m, self.pool, ip, plen)
        elif w[0] == "default-router":
            if not no and not all(_ip(x) for x in w[1:]) or (not no and len(w) < 2):
                raise Refused("Usage: default-router A.B.C.D [A.B.C.D …]")
            p["routers"] = [] if no else w[1:9]
        elif w[0] == "dns-server":
            if not no and not all(_ip(x) for x in w[1:]) or (not no and len(w) < 2):
                raise Refused("Usage: dns-server A.B.C.D [A.B.C.D …]")
            p["dns"] = [] if no else w[1:9]
        elif w[0] == "domain-name":
            if not no and (len(w) != 2 or not DOMAIN_OK.match(w[1])):
                raise Refused("Usage: domain-name NAME  (letters, digits, dots and dashes)")
            p["domain"] = None if no else w[1]
        elif w[0] == "lease":
            if no:
                p["lease"] = DEFAULT_LEASE
            elif w[1:] == ["infinite"]:
                p["lease"] = None
            elif 2 <= len(w) <= 4 and all(x.isdigit() for x in w[1:]):
                set_lease(self.m, self.pool, *[int(x) for x in w[1:]])
            else:
                raise Refused("Usage: lease DAYS [HOURS [MINUTES]] | infinite")
        else:
            raise Refused(f"Not a pool setting: {' '.join(w)}")
        return self._save()

    def _save(self) -> list[str]:
        if not self.dry:
            save(self.m)
        return []


def boot(path: str) -> int:
    """Apply a lab's starting DHCP config (every line), starting from nothing."""
    try:
        with open(path) as f:
            text = f.read()
    except OSError as e:
        print(f"dhcp: can't read {path}: {e}", file=sys.stderr)
        return 1
    save(empty())
    r, bad = Lines(), 0
    for n, line in enumerate(text.splitlines(), 1):
        try:
            r.run(line)
        except (Refused, ValueError) as e:
            print(f"dhcp: {path}:{n}: {e}", file=sys.stderr)
            bad += 1
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if argv[1:2] == ["boot"] and len(argv) == 3:
        return boot(argv[2])
    if argv[1:2] == ["-c"]:
        r, ok = Lines(), True
        for i in range(1, len(argv) - 1, 2):
            if argv[i] != "-c":
                continue
            try:
                for line in r.run(argv[i + 1]):
                    print(line)
            except (Refused, ValueError) as e:
                print(f"% {e}")
                ok = False
        return 0 if ok else 1
    if argv[1:2] == ["show"] and len(argv) == 3:
        return main([argv[0], "-c", f"show ip dhcp {argv[2]}"])
    if argv[1:2] == ["json"]:
        print(json.dumps({**load(), "leases": leases(), "running": bool(running_pid())}, indent=1))
        return 0
    if argv[1:2] == ["stop"]:
        stop()
        return 0
    print(USAGE if len(argv) < 2 else f"dhcp: unknown command {' '.join(argv[1:])}")
    return 0 if len(argv) < 2 else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
