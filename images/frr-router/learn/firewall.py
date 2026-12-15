#!/usr/bin/env python3
"""netincidentlab firewall CLI: a small, honest stateful firewall to learn on.

A netincidentlab firewall is our router image with NETINCIDENTLAB_ROLE=firewall: FRR
does the routing (addresses, static routes, OSPF) and this program is the
console and the filtering engine (nftables underneath):

  firewall                       interactive CLI (what the web console opens)
  firewall -c "show rules"       run commands and exit (scripts, incident checks)
  firewall boot FILE             at lab start: apply FILE (same syntax as
                                 `show running-config`)
  firewall init                  at container start, before the links exist:
                                 load the closed ruleset (nothing forwarded)

The model, in the words the CLI uses:

  zones        interfaces are grouped into zones (inside, outside, dmz, …).
               An interface in no zone forwards nothing.
  rules        `rule 10 allow tcp from inside to outside port 443`: checked
               in number order for each NEW connection, first match wins.
               Anything no rule allows is dropped (default deny).
  stateful     replies to a connection that was allowed always get back, so
               rules are written for the direction that starts the
               connection. Traffic within one zone is allowed.
  nat          `nat masquerade outside`: traffic leaving the outside zone
               gets the outside interface's address (how an office shares
               one public address).
  port-forward `port-forward outside tcp 80 to 10.2.2.10`: connections to
               the firewall's outside address on that port go to that
               server. A rule must still allow them (to the server's zone).
  the firewall itself: reachable from every zone except one named `outside`,
               which only gets ping. Ping and OSPF are always allowed.
  vpn          site-to-site IPsec (IKEv2, pre-shared key), strongSwan underneath:
                 vpn peer branch
                  remote 100.64.2.2
                  pre-shared-key Lab-Secret-1
                  local-network 10.1.1.0/24
                  remote-network 10.2.1.0/24
               Traffic between the two networks is encrypted between the two
               firewalls. Inside the rules it's a zone of its own, `vpn`
               (`rule 40 allow from inside to vpn`, `… from vpn to inside`),
               never `outside`. NAT would change the source address before the
               tunnel sees it, so `nat exempt vpn` keeps tunnel traffic out of
               NAT (forgetting it is a classic fault). The tunnel comes up when
               it's configured on both ends, and again whenever traffic needs it.

Anything this CLI doesn't know goes to FRR, so `interface eth1` +
`ip address …`, `ip route …`, `router ospf` and `show ip route` work from
the same prompt, like on the layer 3 switch.
"""
from __future__ import annotations

import difflib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import switch as g  # noqa: E402  the grammar engine, FRR helpers and tips are shared

STATE = "/run/netincidentlab/firewall.json"
STARTUP = "/etc/netincidentlab/firewall.conf"
UNTRUSTED = "outside"  # the zone that can't reach the firewall itself
VPN = "vpn"            # the built-in zone of traffic through VPN tunnels
SWANCTL = "/run/netincidentlab/swanctl.conf"
CHARON_LOG = "/run/netincidentlab/charon.log"
VICI = "/var/run/charon.vici"
ZONE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
PSK_RE = re.compile(r"^[A-Za-z0-9!#$%&()*+,\-./:;<=>?@\[\]^_{|}~]{6,64}$")
RESERVED = {"any", "from", "to", "port", "tcp", "udp", "icmp", "allow", "deny", "interface", "zone"}
PROTOS = ("any", "icmp", "tcp", "udp")
tip = g.tip


def ifaces() -> list[str]:
    try:
        names = os.listdir("/sys/class/net")
    except OSError:
        return []
    def key(n):
        m = re.match(r"eth(\d+)(?:\.(\d+))?$", n)
        return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
    return sorted((n for n in names if re.match(r"^eth\d+(\.\d+)?$", n)), key=key)


def addr_of(name: str) -> str | None:
    for e in g.jcmd("ip", "-j", "-4", "addr", "show", "dev", name):
        for a in e.get("addr_info", []):
            return f"{a['local']}/{a['prefixlen']}"
    return None


# ---------- placeholders ----------

def v_seq(t):
    return int(t) if t.isdigit() and 1 <= int(t) <= 9999 else None


def v_zone(t):
    t = t.lower()
    return t if ZONE_RE.match(t) and t not in RESERVED else None


def v_net(t):
    try:
        n = ipaddress.ip_network(t, strict=False)
    except ValueError:
        return None
    return str(n.network_address) if n.prefixlen == n.max_prefixlen else str(n)


def v_ep(t):
    if t.lower() == "any":
        return "any"
    return v_net(t) or v_zone(t)


def v_port(t):
    m = re.match(r"^(\d+)(?:-(\d+))?$", t)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2) or m.group(1))
    return t if 1 <= a <= b <= 65535 else None


def v_ip(t):
    try:
        return str(ipaddress.IPv4Address(t))
    except ValueError:
        return None


def v_if(t):
    m = re.match(r"^e(?:t(?:h(?:ernet)?)?)?(\d+(?:\.\d+)?)$", t, re.I)
    return f"eth{m.group(1)}" if m else None


def v_peer(t):
    t = t.lower()
    return t if ZONE_RE.match(t) else None


def v_lan(t):
    """A network for a VPN: always A.B.C.D/len (IPv4)."""
    try:
        n = ipaddress.IPv4Network(t, strict=False)
    except ValueError:
        return None
    return str(n)


def v_psk(t):
    return t if PSK_RE.match(t) else None


g.EXTRA_VALUES.update({"<seq>": v_seq, "<zone>": v_zone, "<ep>": v_ep, "<port>": v_port,
                       "<ip>": v_ip, "<fif>": v_if, "<peer>": v_peer, "<lan>": v_lan,
                       "<psk>": v_psk, "<peerip>": v_ip})
g.PLACE_HELP.update({"<seq>": "<1-9999>  rule number (rules are checked in number order)",
                     "<zone>": "WORD  zone name (inside, outside, dmz, …)",
                     "<ep>": "any | ZONE | vpn | A.B.C.D[/len]  where traffic comes from / goes to",
                     "<port>": "<1-65535>  port, or a range like 8000-8080",
                     "<ip>": "A.B.C.D  the server's address",
                     "<fif>": "eth1, eth2, …  an interface",
                     "<peer>": "WORD  a name for the other end (branch, hq, …)",
                     "<lan>": "A.B.C.D/len  a network, e.g. 10.1.1.0/24",
                     "<psk>": "WORD  the shared secret: 6-64 characters, no spaces, same on both ends",
                     "<peerip>": "A.B.C.D  the other firewall's outside address"})


# ---------- the model ----------

class Firewall:
    def __init__(self):
        try:
            with open(STATE) as f:
                self.s = json.load(f)
        except (OSError, ValueError):
            self.s = {}
        self.s.setdefault("hostname", socket.gethostname())
        self.s.setdefault("zones", {})      # name -> [interfaces]
        self.s.setdefault("rules", [])      # [{seq, action, proto, src, dst, port}]
        self.s.setdefault("nat", [])        # zones that masquerade
        self.s.setdefault("forwards", [])   # [{zone, proto, port, to, to_port}]
        self.s.setdefault("vpns", {})       # name -> {remote, psk, local: [], remote_nets: [], shutdown}
        self.s.setdefault("nat_exempt", False)  # `nat exempt vpn`

    def save(self) -> None:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, STATE)

    def zone_of(self, ifname: str) -> str | None:
        return next((z for z, members in self.s["zones"].items() if ifname in members), None)

    def unzoned(self) -> list[str]:
        return [i for i in ifaces() if not self.zone_of(i)]

    # ----- nftables -----
    def ruleset(self) -> str:
        z = self.s["zones"]
        tunnels = any(vpn_ready(p) for p in self.s["vpns"].values())

        def ifset(zone):
            return "{ " + ", ".join(f'"{i}"' for i in z.get(zone, [])) + " }"

        def side(ep, d):  # d = "i" (from) or "o" (to)
            if ep == "any":
                return ""
            if ep == VPN:
                # decrypted on the way in / about to be encrypted on the way out
                return "meta ipsec exists " if d == "i" else "rt ipsec exists "
            if ep in z:
                if not z[ep]:
                    return None
                # tunnel traffic uses the outside cable but belongs to `vpn`, not to that zone
                extra = ("meta ipsec missing " if d == "i" else "rt ipsec missing ") if tunnels else ""
                return f"{d}ifname {ifset(ep)} {extra}"
            if "." in ep or ":" in ep:
                fam = "ip6" if ":" in ep else "ip"
                return f"{fam} {'saddr' if d == 'i' else 'daddr'} {ep} "
            return None  # a zone that doesn't exist (any more): this rule can't match

        fwd = ['ct state established,related counter accept comment "stateful"',
               "ct state invalid drop"]
        for zone, members in sorted(z.items()):
            if members:
                fwd.append(f'iifname {ifset(zone)} oifname {ifset(zone)} counter accept comment "same zone"')
        for r in sorted(self.s["rules"], key=lambda r: r["seq"]):
            a, b = side(r["src"], "i"), side(r["dst"], "o")
            if a is None or b is None:
                continue
            m = a + b
            if r["proto"] == "icmp":
                m += "meta l4proto { icmp, ipv6-icmp } "
            elif r["proto"] in ("tcp", "udp"):
                m += f"{r['proto']} dport {r['port']} " if r.get("port") else f"meta l4proto {r['proto']} "
            fwd.append(f'{m}counter {"accept" if r["action"] == "allow" else "drop"} comment "rule {r["seq"]}"')
        fwd.append('counter drop comment "default"')

        inp = ["ct state established,related accept", 'iifname "lo" accept',
               "meta l4proto { icmp, ipv6-icmp } accept", "meta l4proto 89 accept  # OSPF"]
        if tunnels:
            inp += ['udp dport { 500, 4500 } counter accept comment "vpn ike"',
                    'meta l4proto esp counter accept comment "vpn esp"',
                    'meta ipsec exists accept comment "from vpn"']
        if z.get(UNTRUSTED):
            inp.append(f'iifname {ifset(UNTRUSTED)} counter drop comment "outside to firewall"')

        pre, post = [], []
        if self.s["nat_exempt"]:
            post.append('rt ipsec exists counter accept comment "nat exempt vpn"')
        for f in self.s["forwards"]:
            if z.get(f["zone"]):
                to = f["to"] + (f":{f['to_port']}" if f.get("to_port") else "")
                pre.append(f'iifname {ifset(f["zone"])} {f["proto"]} dport {f["port"]} counter dnat to {to} '
                           f'comment "fwd {f["zone"]} {f["proto"]} {f["port"]}"')
        for zone in self.s["nat"]:
            if z.get(zone):
                post.append(f'oifname {ifset(zone)} counter masquerade comment "nat {zone}"')

        def chain(name, head, rules):
            return [f"  chain {name} {{", f"    {head}"] + [f"    {r}" for r in rules] + ["  }"]

        out = ["table inet netincidentlab", "delete table inet netincidentlab", "table inet netincidentlab {"]
        out += chain("input", "type filter hook input priority filter; policy accept;", inp)
        out += chain("forward", "type filter hook forward priority filter; policy drop;", fwd)
        out += ["}", "table ip netincidentlab_nat", "delete table ip netincidentlab_nat", "table ip netincidentlab_nat {"]
        out += chain("prerouting", "type nat hook prerouting priority dstnat; policy accept;", pre)
        out += chain("postrouting", "type nat hook postrouting priority srcnat; policy accept;", post)
        out.append("}")
        return "\n".join(out) + "\n"

    def apply(self) -> str:
        """Load the ruleset (atomically: nft applies the whole file or nothing).
        Counters start again from zero. Returns nft's error text, if any."""
        r = subprocess.run(["nft", "-f", "-"], input=self.ruleset(), capture_output=True, text=True)
        return r.stderr.strip()

    def commit(self) -> bool:
        err = self.apply()
        if err:
            print("% Couldn't load the rules into the kernel:\n" + err)
            return False
        self.save()
        return True


def counters() -> dict[str, int]:
    """Packet counters by rule comment (`rule 10`, `default`, `nat outside`, …)."""
    out: dict[str, int] = {}
    for table in (["inet", "netincidentlab"], ["ip", "netincidentlab_nat"]):
        data = g.jcmd("nft", "-j", "list", "table", *table)
        for item in (data.get("nftables", []) if isinstance(data, dict) else []):
            rule = item.get("rule")
            if not rule or not rule.get("comment"):
                continue
            for e in rule.get("expr", []):
                if "counter" in e:
                    out[rule["comment"]] = out.get(rule["comment"], 0) + e["counter"].get("packets", 0)
    return out


def nudge_only() -> bool:
    """During an incident, tips only say what's observed (see learn/diagnose.py)."""
    return os.path.exists("/run/netincidentlab/incident-live")


def shadowed(rules: list[dict]) -> list[tuple[dict, dict]]:
    """(later, earlier) pairs where an earlier rule with a different action
    covers everything the later one matches, so the later one never fires."""
    out, rs = [], sorted(rules, key=lambda r: r["seq"])
    for i, b in enumerate(rs):
        for a in rs[:i]:
            if (a["action"] != b["action"] and a["src"] in ("any", b["src"]) and a["dst"] in ("any", b["dst"])
                    and a["proto"] in ("any", b["proto"]) and (not a.get("port") or a.get("port") == b.get("port"))):
                out.append((b, a))
                break
    return out


def rule_text(r: dict) -> str:
    out = f"rule {r['seq']} {r['action']}"
    if r["proto"] != "any":
        out += f" {r['proto']}"
    out += f" from {r['src']} to {r['dst']}"
    if r.get("port"):
        out += f" port {r['port']}"
    return out


def forward_text(f: dict) -> str:
    return (f"port-forward {f['zone']} {f['proto']} {f['port']} to {f['to']}"
            + (f" {f['to_port']}" if f.get("to_port") else ""))


def vpn_state(name: str, p: dict, sa: dict) -> str:
    if vpn_missing(p):
        return "incomplete"
    if p.get("shutdown"):
        return "shutdown"
    if sa.get("child") == "INSTALLED" and sa.get("ike") == "ESTABLISHED":
        return "UP"
    if sa.get("ike") == "ESTABLISHED" and vpn_last_problem(name):
        return "IKE only"   # the firewalls trust each other, the tunnel for the networks failed
    if sa.get("ike") in ("CONNECTING", "ESTABLISHED") or sa.get("child"):
        return "connecting"
    return "down"


# ---------- VPN (strongSwan) ----------
#
# The CLI's `vpn peer` blocks become one swanctl.conf (a connection and a
# pre-shared key per peer), loaded into charon. charon only runs once some
# peer is complete. start_action=trap: the kernel holds traffic for the
# remote networks until the tunnel is up (never sends it in the clear), and
# traffic brings the tunnel up; after a change we also start it right away.

def vpn_missing(p: dict) -> list[str]:
    need = [("remote", p.get("remote")), ("pre-shared-key", p.get("psk")),
            ("local-network", p.get("local")), ("remote-network", p.get("remote_nets"))]
    return [k for k, v in need if not v]


def vpn_ready(p: dict) -> bool:
    return not vpn_missing(p) and not p.get("shutdown")


def vpn_text(name: str, p: dict) -> list[str]:
    out = [f"vpn peer {name}"]
    if p.get("remote"):
        out.append(f" remote {p['remote']}")
    if p.get("psk"):
        out.append(f" pre-shared-key {p['psk']}")
    out += [f" local-network {n}" for n in p.get("local", [])]
    out += [f" remote-network {n}" for n in p.get("remote_nets", [])]
    if p.get("shutdown"):
        out.append(" shutdown")
    return out


def swan(*args: str, timeout: float = 10) -> tuple[int, str]:
    try:
        r = subprocess.run(["swanctl", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return r.returncode, r.stdout + r.stderr


def charon_running() -> bool:
    return os.path.exists(VICI) and swan("--stats", timeout=3)[0] == 0


def ensure_charon() -> bool:
    if charon_running():
        return True
    subprocess.Popen(["/usr/lib/strongswan/charon"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(50):
        if charon_running():
            return True
        time.sleep(0.1)
    return False


def swanctl_conf(vpns: dict) -> str:
    conns, secrets = [], []
    for name, p in sorted(vpns.items()):
        if not vpn_ready(p):
            continue
        conns.append(f"""  {name} {{
    remote_addrs = {p['remote']}
    version = 2
    dpd_delay = 10s
    local {{
      auth = psk
    }}
    remote {{
      auth = psk
      id = {p['remote']}
    }}
    children {{
      {name} {{
        local_ts = {', '.join(p['local'])}
        remote_ts = {', '.join(p['remote_nets'])}
        start_action = trap
        dpd_action = trap
        close_action = trap
      }}
    }}
  }}""")
        secrets.append(f"""  ike-{name} {{
    id = {p['remote']}
    secret = "{p['psk']}"
  }}""")
    return ("# written by the firewall CLI from its `vpn peer` settings\nconnections {\n" + "\n".join(conns)
            + "\n}\nsecrets {\n" + "\n".join(secrets) + "\n}\n")


def vpn_sync(vpns: dict, restart=()) -> str:
    """Load the peers into charon; tear down and restart the named ones (a
    changed key or network must take effect now, not at the next rekey).
    Returns an error message, or ''."""
    if not any(vpn_ready(p) for p in vpns.values()) and not charon_running():
        return ""
    if not ensure_charon():
        return "% The VPN service (strongSwan) didn't start. Its log: /run/netincidentlab/charon.log"
    os.makedirs(os.path.dirname(SWANCTL), exist_ok=True)
    with open(SWANCTL, "w") as f:
        f.write(swanctl_conf(vpns))
    rc, out = swan("--load-all", "--clear", "--noprompt", "--file", SWANCTL)
    if rc != 0:
        return "% The VPN service refused the settings:\n" + out.strip()
    for name in restart:
        swan("--terminate", "--ike", name, "--force", "--timeout", "2", timeout=5)
        if name in vpns and vpn_ready(vpns[name]):
            subprocess.Popen(["swanctl", "--initiate", "--child", name, "--timeout", "30"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    return ""


def vpn_sas() -> dict[str, dict]:
    """name -> {ike, child, in, out} from `swanctl --list-sas` (packet counts summed)."""
    if not charon_running():
        return {}
    _, out = swan("--list-sas", timeout=5)
    sas: dict[str, dict] = {}
    cur = None
    for line in out.splitlines():
        m = re.match(r"^(\S+): #\d+, (\w+),", line)
        if m:
            cur = sas.setdefault(m.group(1), {"ike": None, "child": None, "in": 0, "out": 0})
            if cur["ike"] != "ESTABLISHED":
                cur["ike"] = m.group(2)
            continue
        m = re.match(r"^\s+\S+: #\d+, reqid \d+, (\w+),", line)
        if m and cur is not None:
            if cur["child"] != "INSTALLED":
                cur["child"] = m.group(1)
            continue
        m = re.match(r"^\s+(in|out)\s+\S+,\s+\d+ bytes,\s+(\d+) packets", line)
        if m and cur is not None:
            cur[m.group(1)] += int(m.group(2))
    return sas


# What charon's log says went wrong, newest event per peer: (code, plain words).
VPN_FAILS = [
    (r"AUTHENTICATION_FAILED|MAC mismatched|authentication of .* failed|no shared key found",
     "auth", "authentication failed (AUTHENTICATION_FAILED)"),
    (r"TS_UNACCEPTABLE|no acceptable traffic selectors", "ts",
     "the other end refused the networks (TS_UNACCEPTABLE)"),
    (r"NO_PROPOSAL_CHOSEN|no acceptable proposal", "proposal", "no matching encryption settings (NO_PROPOSAL_CHOSEN)"),
    (r"giving up after \d+ retransmits|peer not responding", "silent", "no answer from the other end"),
    (r"retransmit \d+ of request", "waiting", "waiting for an answer from the other end"),
]
VPN_OK = re.compile(r"CHILD_SA \S+\{\d+\} established|IKE_SA \S+\[\d+\] established")


def vpn_last_problem(name: str) -> tuple[str, str] | None:
    try:
        with open(CHARON_LOG, errors="replace") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return None
    for line in reversed(lines):
        if f"<{name}|" not in line and f" {name}[" not in line and f" {name}{{" not in line:
            continue
        if VPN_OK.search(line):
            return None
        for pat, code, words in VPN_FAILS:
            if re.search(pat, line):
                return code, words
    return None


# ---------- commands ----------

class Done(Exception):
    pass


class Session:
    def __init__(self):
        self.fw = Firewall()
        self.mode = "exec"           # exec | config | config-zone | config-vpn | frr
        self.ctx = None              # zone name / VPN peer name
        self.frr: list[str] = []

    def prompt(self) -> str:
        h = self.fw.s["hostname"]
        if self.mode == "frr":
            last = self.frr[-1].split()[0]
            label = {"router": "config-router", "address-family": "config-router-af",
                     "interface": "config-if"}.get(last, f"config-{last}")
            return f"{h}({label})#"
        return {"exec": f"{h}#", "config": f"{h}(config)#", "config-zone": f"{h}(config-zone)#",
                "config-vpn": f"{h}(config-vpn)#"}[self.mode]

    def cmds(self, mode=None):
        return MODES.get(mode or self.mode, [])

    failed = False

    def err(self, msg: str) -> None:
        """An error: printed, and the command counts as failed (exit code, boot errors)."""
        print(msg)
        self.failed = True

    def commit(self) -> bool:
        ok = self.fw.commit()
        self.failed = self.failed or not ok
        return ok

    # ----- show -----
    def show_run(self, *_):
        s = self.fw.s
        out = ["Building configuration...", "", "Current configuration:", "!", f"hostname {s['hostname']}", "!"]
        for zone in sorted(s["zones"]):
            out += [f"zone {zone}"] + [f" interface {i}" for i in s["zones"][zone]] + ["!"]
        for r in sorted(s["rules"], key=lambda r: r["seq"]):
            out.append(rule_text(r))
        if s["rules"]:
            out.append("!")
        for zone in s["nat"]:
            out.append(f"nat masquerade {zone}")
        if s["nat_exempt"]:
            out.append("nat exempt vpn")
        for f in s["forwards"]:
            out.append(forward_text(f))
        if s["nat"] or s["forwards"] or s["nat_exempt"]:
            out.append("!")
        for name, p in sorted(s["vpns"].items()):
            out += vpn_text(name, p) + ["!"]
        frr_if, frr_other = g.frr_config()
        for i in ifaces():
            if frr_if.get(i):
                out += [f"interface {i}"] + frr_if[i] + ["!"]
        for block in frr_other:
            out += block + ["!"]
        out.append("end")
        print("\n".join(out))

    def show_startup(self, *_):
        try:
            with open(self.fw.s.get("startup", STARTUP)) as f:
                print(f.read().rstrip())
            print("! (plus the routing part: `show running-config` shows the live version of both)")
        except OSError:
            self.err("% No startup configuration")

    def show_zones(self, *_):
        s = self.fw.s
        print(f"{'Zone':<12}{'Interface':<11}{'Address':<20}Status")
        for zone in sorted(s["zones"]):
            members = s["zones"][zone] or [None]
            for i in members:
                if i is None:
                    print(f"{zone:<12}{'(none)':<11}")
                    continue
                st = "missing" if i not in ifaces() else "up" if "UP" in (
                    g.jcmd("ip", "-j", "link", "show", "dev", i) or [{}])[0].get("flags", []) else "down"
                print(f"{zone:<12}{i:<11}{addr_of(i) or '-':<20}{st}")
        loose = self.fw.unzoned()
        for i in loose:
            print(f"{'(no zone)':<12}{i:<11}{addr_of(i) or '-':<20}")
        if loose:
            tip(f"{', '.join(loose)} {'is' if len(loose) == 1 else 'are'} in no zone, so nothing is forwarded "
                f"through {'it' if len(loose) == 1 else 'them'}. Add one: `configure terminal` → `zone inside` → "
                f"`interface {loose[0]}`.")
        if UNTRUSTED in s["zones"]:
            tip(f"The `{UNTRUSTED}` zone can't reach the firewall itself (only ping). Every other zone can.")

    def show_rules(self, *_):
        s, c = self.fw.s, counters()
        print("Forwarding rules: checked for each new connection, in number order; the first match wins.")
        print(f"{'Seq':>5}  {'Action':<7}{'Proto':<6}{'From':<18}{'To':<18}{'Port':<12}{'Hits':>7}")

        def row(seq, act, proto, a, b, port, hits):
            print(f"{seq:>5}  {act:<7}{proto:<6}{a:<18}{b:<18}{port:<12}{hits:>7}")

        def special(act, text, hits):
            print(f"{'·':>5}  {act:<7}{text:<54}{hits:>7}")

        special("allow", "replies to allowed connections (stateful)", c.get("stateful", 0))
        if any(s["zones"].values()):
            special("allow", "within one zone (e.g. inside to inside)", c.get("same zone", 0))
        dead = []
        for r in sorted(s["rules"], key=lambda r: r["seq"]):
            row(r["seq"], r["action"], r["proto"], r["src"], r["dst"], r.get("port") or "-",
                c.get(f"rule {r['seq']}", 0))
            for ep in (r["src"], r["dst"]):
                if v_net(ep) is None and ep not in ("any", VPN) and not s["zones"].get(ep):
                    dead.append((r["seq"], ep))
        special("deny", "everything else (default deny)", c.get("default", 0))
        for later, earlier in shadowed(s["rules"]):
            if nudge_only():
                tip("Rules are checked top to bottom and the first match wins. Is there one that never gets a hit?")
            else:
                tip(f"Rule {later['seq']} can never match: rule {earlier['seq']} comes first and matches "
                    f"everything rule {later['seq']} would. Give it a lower number to check it first.")
            break
        for seq, ep in dead:
            tip(f"Rule {seq} names zone `{ep}`, which " + ("has no interfaces" if ep in s["zones"] else "doesn't exist")
                + ", so it never matches. `show zones` lists them.")
        if not s["rules"]:
            tip("No rules yet: only replies and traffic within a zone get through. Add one in config mode, "
                "e.g. `rule 10 allow from inside to outside`.")

    def show_nat(self, *_):
        s, c = self.fw.s, counters()
        print("Source NAT (masquerade): traffic leaving the zone gets that interface's address")
        if not s["nat"]:
            print("  (none)")
        for zone in s["nat"]:
            members = s["zones"].get(zone, [])
            addrs = ", ".join(f"{i} {addr_of(i) or '(no address)'}" for i in members) or "(zone has no interfaces)"
            print(f"  leaving {zone:<10} → {addrs:<36} {c.get(f'nat {zone}', 0):>6} connections")
        if s["nat_exempt"]:
            print(f"  except traffic into a VPN tunnel (nat exempt vpn)        {c.get('nat exempt vpn', 0):>6} connections")
        print("Port forwards: connections to this firewall's port go to a server inside")
        if not s["forwards"]:
            print("  (none)")
        for f in s["forwards"]:
            to = f["to"] + f":{f.get('to_port') or f['port']}"
            hits = c.get(f"fwd {f['zone']} {f['proto']} {f['port']}", 0)
            print(f"  {f['zone']:<10} {f['proto']} {f['port']:<6} → {to:<22} {hits:>6} connections")
        if s["forwards"]:
            tip("A port forward only changes the destination. A rule must still allow the connection: "
                "`rule … allow tcp from outside to <the server's zone> port …`.")

    def show_conns(self, *_):
        r = subprocess.run(["conntrack", "-L"], capture_output=True, text=True)
        rows = []
        for line in r.stdout.splitlines():
            toks = line.split()
            if not toks:
                continue
            kv = [t.split("=", 1) for t in toks if "=" in t]
            orig, reply, cur = {}, {}, None
            for k, v in kv:
                if k == "src":
                    cur = orig if not orig else reply
                if cur is not None and k not in cur:
                    cur[k] = v
            state = next((t for t in toks[3:] if t.isupper() and "=" not in t and not t.startswith("[")), "")
            if orig.get("src", "").startswith("127."):
                continue

            def ep(d, a, p):
                return d.get(a, "?") + (f":{d[p]}" if p in d else "")

            nat = []
            if reply.get("src") and reply["src"] != orig.get("dst"):
                nat.append(f"destination → {ep(reply, 'src', 'sport')}")
            if reply.get("dst") and reply["dst"] != orig.get("src"):
                nat.append(f"source → {reply['dst']}")
            rows.append((toks[0], ep(orig, "src", "sport"), ep(orig, "dst", "dport"), state, ", ".join(nat)))
        if r.returncode != 0 and not rows:
            self.err("% Couldn't read the connection table: " + (r.stderr.strip() or "conntrack failed"))
            return
        print(f"{'Proto':<6}{'From':<24}{'To':<24}{'State':<13}NAT")
        for row in rows:
            print(f"{row[0]:<6}{row[1]:<24}{row[2]:<24}{row[3] or '-':<13}{row[4]}")
        print(f"{len(rows)} connection{'s' if len(rows) != 1 else ''}")
        if rows:
            tip("Each line is a connection the firewall is tracking. Replies to these get through "
                "whatever the rules say: that's what stateful means.")

    def show_ip_brief(self, *_):
        print(f"{'Interface':<12}{'Zone':<12}{'IP-Address':<20}Status")
        for i in ifaces():
            info = (g.jcmd("ip", "-j", "link", "show", "dev", i) or [{}])[0]
            st = "up" if "UP" in info.get("flags", []) and info.get("operstate") != "DOWN" else "down"
            print(f"{i:<12}{self.fw.zone_of(i) or '-':<12}{addr_of(i) or 'unassigned':<20}{st}")

    def clear_conns(self, *_):
        subprocess.run(["conntrack", "-F"], capture_output=True)
        print("Connection table cleared: every connection now starts again and meets the rules.")

    def clear_counters(self, *_):
        self.fw.apply()

    def ping(self, args):
        subprocess.run(["ping", "-c", "4", "-W", "1", args[0]])

    def traceroute(self, args):
        subprocess.run(["traceroute", "-n", "-w", "1", args[0]])

    def conf_t(self, *_):
        self.mode = "config"
        if g.INTERACTIVE:
            print("Enter configuration commands, one per line.  End with CNTL/Z.")

    def write(self, *_):
        print("% Configuration not saved.")
        tip(g.SAVE_NOTE)

    def help_(self, *_):
        print("Type a command, or `?` after a word to see what can come next (e.g. `show ?`).\n"
              "Words can be shortened while they're unique: `sh ru`, `conf t`, `sh rul`.\n"
              "Start with `show zones`, `show rules`, `show nat` and `show connections`.\n"
              "VPNs: `show vpn`; set one up with `vpn peer NAME` in config mode.")

    def leave(self, *_):
        raise Done

    def noop(self, *_):
        pass

    def end(self, *_):
        self.mode, self.ctx, self.frr = "exec", None, []

    def up(self, *_):
        self.mode, self.ctx = ("exec", None) if self.mode == "config" else ("config", None)

    # ----- config -----
    def hostname(self, args):
        if not re.match(r"^[A-Za-z][A-Za-z0-9-]{0,62}$", args[0]):
            self.err("% Invalid hostname")
            return
        self.fw.s["hostname"] = args[0]
        self.fw.save()

    def no_hostname(self, *_):
        self.fw.s["hostname"] = socket.gethostname()
        self.fw.save()

    def zone(self, args):
        if args[0] == VPN:
            self.err("% `vpn` is the built-in zone of traffic through VPN tunnels: it has no interfaces")
            return
        self.fw.s["zones"].setdefault(args[0], [])
        self.fw.save()
        self.mode, self.ctx = "config-zone", args[0]

    def no_zone(self, args):
        z = args[0]
        if z not in self.fw.s["zones"]:
            self.err(f"% Zone {z} doesn't exist")
            return
        del self.fw.s["zones"][z]
        self.commit()
        used = [r["seq"] for r in self.fw.s["rules"] if z in (r["src"], r["dst"])]
        if used:
            tip(f"Rule{'s' if len(used) > 1 else ''} {', '.join(map(str, used))} still name{'' if len(used) > 1 else 's'} "
                f"`{z}` and won't match any more.")

    def zone_if(self, args):
        i = args[0]
        if i not in ifaces():
            self.err(f"% {i} doesn't exist on this firewall")
            tip(f"Interfaces here: {', '.join(ifaces()) or 'none'}")
            return
        old = self.fw.zone_of(i)
        if old == self.ctx:
            return
        if old:
            self.fw.s["zones"][old].remove(i)
            tip(f"{i} moved from zone {old} to {self.ctx} (an interface is in one zone).")
        self.fw.s["zones"][self.ctx].append(i)
        self.fw.s["zones"][self.ctx].sort(key=lambda n: ifaces().index(n) if n in ifaces() else 99)
        self.commit()

    def zone_no_if(self, args):
        members = self.fw.s["zones"][self.ctx]
        if args[0] not in members:
            self.err(f"% {args[0]} isn't in zone {self.ctx}")
            return
        members.remove(args[0])
        self.commit()

    def add_rule(self, action, proto, args):
        seq, src, dst = args[0], args[1], args[2]
        port = args[3] if len(args) > 3 else None
        for ep in (src, dst):
            if v_net(ep) is None and ep not in ("any", VPN) and ep not in self.fw.s["zones"]:
                self.err(f"% Zone {ep} doesn't exist")
                tip(f"Create it first: `zone {ep}`, then `interface ethN` for each of its interfaces. "
                    "Zones here: " + (", ".join(sorted(self.fw.s["zones"])) or "none"))
                return
        rules = [r for r in self.fw.s["rules"] if r["seq"] != seq]
        replaced = len(rules) != len(self.fw.s["rules"])
        rules.append({"seq": seq, "action": action, "proto": proto, "src": src, "dst": dst, "port": port})
        self.fw.s["rules"] = sorted(rules, key=lambda r: r["seq"])
        if not self.commit():
            return
        if replaced:
            tip(f"Rule {seq} replaced.")
        if action == "deny":
            tip("Connections that are already open keep going (stateful). `clear connections` makes every "
                "connection start again and meet the new rules.")

    def no_rule(self, args):
        before = len(self.fw.s["rules"])
        self.fw.s["rules"] = [r for r in self.fw.s["rules"] if r["seq"] != args[0]]
        if len(self.fw.s["rules"]) == before:
            self.err(f"% Rule {args[0]} doesn't exist")
            return
        self.commit()

    def nat(self, args):
        z = args[0]
        if z not in self.fw.s["zones"]:
            self.err(f"% Zone {z} doesn't exist")
            return
        if z not in self.fw.s["nat"]:
            self.fw.s["nat"].append(z)
        self.commit()

    def no_nat(self, args):
        if args[0] not in self.fw.s["nat"]:
            self.err(f"% No NAT on zone {args[0]}")
            return
        self.fw.s["nat"].remove(args[0])
        self.commit()

    def add_forward(self, proto, args):
        zone, port, to = args[0], args[1], args[2]
        to_port = args[3] if len(args) > 3 else None
        if zone not in self.fw.s["zones"]:
            self.err(f"% Zone {zone} doesn't exist")
            return
        if "-" in port or (to_port and "-" in to_port):
            self.err("% Port forwards take one port, not a range")
            return
        fw = [f for f in self.fw.s["forwards"] if not (f["zone"], f["proto"], f["port"]) == (zone, proto, port)]
        fw.append({"zone": zone, "proto": proto, "port": port, "to": to, "to_port": to_port})
        self.fw.s["forwards"] = fw
        if self.commit():
            tip(f"Now allow it: a rule like `rule 30 allow {proto} from {zone} to <the server's zone> "
                f"port {to_port or port}` (rules see the server's address, after the forward).")

    def no_forward(self, proto, args):
        zone, port = args[0], args[1]
        before = len(self.fw.s["forwards"])
        self.fw.s["forwards"] = [f for f in self.fw.s["forwards"]
                                 if (f["zone"], f["proto"], f["port"]) != (zone, proto, port)]
        if len(self.fw.s["forwards"]) == before:
            self.err(f"% No port forward for {zone} {proto} {port}")
            return
        self.commit()

    # ----- VPN -----
    batch = False  # during `firewall boot`: load the VPNs once at the end

    def vpn_commit(self, *names: str) -> None:
        if not self.commit() or self.batch:
            return
        e = vpn_sync(self.fw.s["vpns"], names)
        if e:
            self.err(e)

    def peer(self) -> dict:
        return self.fw.s["vpns"][self.ctx]

    def vpn_peer(self, args):
        name = args[0]
        if name not in self.fw.s["vpns"]:
            self.fw.s["vpns"][name] = {"remote": None, "psk": None, "local": [], "remote_nets": [], "shutdown": False}
            self.fw.save()
            if g.INTERACTIVE:
                tip("A VPN peer needs four things, the same on both ends (mirrored): `remote` (the other firewall's "
                    "outside address), `pre-shared-key`, `local-network` (yours) and `remote-network` (theirs).")
        self.mode, self.ctx = "config-vpn", name

    def no_vpn_peer(self, args):
        if args[0] not in self.fw.s["vpns"]:
            self.err(f"% VPN peer {args[0]} doesn't exist")
            return
        del self.fw.s["vpns"][args[0]]
        self.vpn_commit(args[0])

    def vpn_set(self, key, args):
        p = self.peer()
        p[key] = args[0] if args else None
        self.vpn_commit(self.ctx)
        if key == "remote" and args and not self.batch:
            mine = [a.split("/")[0] for a in filter(None, (addr_of(i) for i in self.fw.s["zones"].get(UNTRUSTED, [])))]
            if args[0] in mine:
                tip("That's this firewall's own address: `remote` is the other end's outside address.")

    def vpn_net(self, key, add, args):
        p, net = self.peer(), args[0]
        if add:
            if net in p[key]:
                return
            p[key].append(net)
        else:
            if net not in p[key]:
                self.err(f"% {net} isn't one of this peer's {'local' if key == 'local' else 'remote'} networks")
                return
            p[key].remove(net)
        self.vpn_commit(self.ctx)

    def vpn_shutdown(self, on):
        self.peer()["shutdown"] = on
        self.vpn_commit(self.ctx)

    def nat_exempt(self, on):
        self.fw.s["nat_exempt"] = on
        self.commit()

    def clear_vpn(self, args):
        names = [args[0]] if args else sorted(self.fw.s["vpns"])
        if args and args[0] not in self.fw.s["vpns"]:
            self.err(f"% VPN peer {args[0]} doesn't exist")
            return
        e = vpn_sync(self.fw.s["vpns"], names)
        if e:
            self.err(e)
            return
        print("Tunnel" + ("s" if len(names) != 1 else "") + " closed; starting again (`show vpn` in a few seconds).")

    def show_vpn(self, *_):
        s = self.fw.s
        vpns = s["vpns"]
        print("Site-to-site VPNs (IPsec, IKEv2, pre-shared key)")
        if not vpns:
            print("  (none)")
            tip("Set one up in config mode: `vpn peer branch`, then `remote`, `pre-shared-key`, "
                "`local-network` and `remote-network`.")
            return
        sas = vpn_sas()
        print(f"{'Peer':<10}{'Remote':<16}{'State':<12}{'Local networks':<20}{'Remote networks':<20}{'In/Out packets':>15}")
        rows = []
        for name, p in sorted(vpns.items()):
            sa = sas.get(name) or {}
            state = vpn_state(name, p, sa)
            loc, rem = p.get("local") or ["-"], p.get("remote_nets") or ["-"]
            counts = f"{sa.get('in', 0)} / {sa.get('out', 0)}" if state == "UP" else "-"
            for k in range(max(len(loc), len(rem))):
                first = k == 0
                print(f"{name if first else '':<10}{(p.get('remote') or '-') if first else '':<16}"
                      f"{state if first else '':<12}{loc[k] if k < len(loc) else '':<20}"
                      f"{rem[k] if k < len(rem) else '':<20}{counts if first else '':>15}")
            problem = vpn_last_problem(name) if state in ("down", "connecting", "IKE only") else None
            if problem:
                print(f"{'':<10}last attempt: {problem[1]}")
            rows.append((name, p, state, sa, problem))
        self.vpn_tips(rows)

    def vpn_tips(self, rows):
        s, nudge = self.fw.s, nudge_only()
        for name, p, state, sa, problem in rows:
            if state == "IKE only":
                tip("IKE only: the two firewalls reached and trusted each other (phase 1), but the tunnel "
                    "that carries the networks (phase 2) wasn't set up.")
            if state == "incomplete":
                tip(f"Peer {name} is missing {', '.join(vpn_missing(p))}, so it isn't started yet.")
            elif problem and problem[0] == "auth":
                tip(f"The two ends of {name} couldn't prove who they are to each other. Compare the peer's "
                    "settings on both firewalls." if nudge else
                    f"Authentication failed: the pre-shared keys on the two ends of {name} aren't identical "
                    "(they're case-sensitive). Set the same `pre-shared-key` on both.")
            elif problem and problem[0] == "ts":
                tip(f"The ends of {name} don't agree on which networks the tunnel carries. Compare "
                    "local-network and remote-network on both firewalls." if nudge else
                    "The networks must mirror each other: this end's local-network is the other end's "
                    "remote-network, and the other way round, exactly (same prefix lengths).")
            elif problem and problem[0] in ("silent", "waiting"):
                tip(f"No answer from {p['remote']}. Can this firewall reach it (`ping {p['remote']}`)? And does "
                    "the other firewall have a VPN peer pointing at this firewall's outside address?")
            elif state == "UP" and sa.get("out", 0) == 0:
                tip(f"Tunnel {name} is up but nothing from this end has gone into it yet. If you've sent "
                    "traffic, something on this firewall stopped or changed it first: `show rules`, `show nat`.")
                if not nudge and s["nat"] and not s["nat_exempt"]:
                    tip("NAT changes the source address of traffic leaving the outside zone, so it no longer "
                        "matches local-network and skips the tunnel. `nat exempt vpn` keeps tunnel traffic out of NAT.")
        if not nudge and any(r[2] == "UP" for r in rows) and not any(VPN in (r["src"], r["dst"]) for r in s["rules"]):
            tip("No rule mentions the `vpn` zone, so traffic through the tunnel meets the default deny. "
                "For example: `rule 40 allow from inside to vpn` and `rule 41 allow from vpn to inside`.")


# ---------- grammar ----------

S = Session
EXEC = [
    ("show running-config", S.show_run, "Current configuration (firewall and routing)"),
    ("show startup-config", S.show_startup, "The lab's startup configuration"),
    ("show zones", S.show_zones, "Zones and their interfaces"),
    ("show rules", S.show_rules, "Forwarding rules, in order, with hit counts"),
    ("show nat", S.show_nat, "Source NAT and port forwards"),
    ("show connections", S.show_conns, "Connections the firewall is tracking (stateful)"),
    ("show vpn", S.show_vpn, "VPN tunnels: up or down, why, packets through them"),
    ("clear vpn", S.clear_vpn, "Close every VPN tunnel and start it again"),
    ("clear vpn <peer>", S.clear_vpn, "Close one VPN tunnel and start it again"),
    ("show ip interface brief", S.show_ip_brief, "Interfaces: zone, address, up/down"),
    ("clear connections", S.clear_conns, "Forget tracked connections (they start again)"),
    ("clear counters", S.clear_counters, "Reset the hit counts"),
    ("configure terminal", S.conf_t, "Enter configuration mode"),
    ("write memory", S.write, "Save the configuration"),
    ("write", S.write, "Save the configuration"),
    ("copy running-config startup-config", S.write, "Save the configuration"),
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
    ("hostname <word>", S.hostname, "Set the firewall's name"),
    ("no hostname", S.no_hostname, "Reset the name"),
    ("zone <zone>", S.zone, "Create a zone / change its interfaces"),
    ("no zone <zone>", S.no_zone, "Delete a zone"),
    ("no rule <seq>", S.no_rule, "Delete a rule"),
    ("nat masquerade <zone>", S.nat, "Traffic leaving this zone gets the firewall's address"),
    ("no nat masquerade <zone>", S.no_nat, "Stop translating"),
    ("nat exempt vpn", lambda s, a: s.nat_exempt(True), "Traffic into a VPN tunnel keeps its own address"),
    ("no nat exempt vpn", lambda s, a: s.nat_exempt(False), "NAT tunnel traffic too (it then misses the tunnel)"),
    ("vpn peer <peer>", S.vpn_peer, "Set up a site-to-site VPN to another firewall"),
    ("no vpn peer <peer>", S.no_vpn_peer, "Delete a VPN peer (its tunnel closes)"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back one level"),
]
for _act in ("allow", "deny"):
    _help = "Allow connections" if _act == "allow" else "Drop connections"
    CONFIG.append((f"rule <seq> {_act} from <ep> to <ep>",
                   lambda s, a, _x=_act: s.add_rule(_x, "any", a), _help))
    for _p in PROTOS:
        CONFIG.append((f"rule <seq> {_act} {_p} from <ep> to <ep>",
                       lambda s, a, _x=_act, _y=_p: s.add_rule(_x, _y, a), f"{_help} ({_p})"))
    for _p in ("tcp", "udp"):
        CONFIG.append((f"rule <seq> {_act} {_p} from <ep> to <ep> port <port>",
                       lambda s, a, _x=_act, _y=_p: s.add_rule(_x, _y, a), f"{_help} to one port or range"))
for _p in ("tcp", "udp"):
    CONFIG += [
        (f"port-forward <zone> {_p} <port> to <ip>", lambda s, a, _y=_p: s.add_forward(_y, a),
         "Send connections to this port on to a server"),
        (f"port-forward <zone> {_p} <port> to <ip> <port>", lambda s, a, _y=_p: s.add_forward(_y, a),
         "… on a different port"),
        (f"no port-forward <zone> {_p} <port>", lambda s, a, _y=_p: s.no_forward(_y, a), "Remove a port forward"),
    ]
ZONE_MODE = [
    ("interface <fif>", S.zone_if, "Put an interface in this zone"),
    ("no interface <fif>", S.zone_no_if, "Take an interface out of this zone"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
VPN_MODE = [
    ("remote <peerip>", lambda s, a: s.vpn_set("remote", a), "The other firewall's outside address"),
    ("no remote", lambda s, a: s.vpn_set("remote", []), "Remove the remote address"),
    ("pre-shared-key <psk>", lambda s, a: s.vpn_set("psk", a), "The shared secret (same on both ends)"),
    ("no pre-shared-key", lambda s, a: s.vpn_set("psk", []), "Remove the key"),
    ("local-network <lan>", lambda s, a: s.vpn_net("local", True, a), "A network on this side, through the tunnel"),
    ("no local-network <lan>", lambda s, a: s.vpn_net("local", False, a), "Remove a local network"),
    ("remote-network <lan>", lambda s, a: s.vpn_net("remote_nets", True, a), "A network on the other side"),
    ("no remote-network <lan>", lambda s, a: s.vpn_net("remote_nets", False, a), "Remove a remote network"),
    ("shutdown", lambda s, a: s.vpn_shutdown(True), "Close this tunnel and keep it down"),
    ("no shutdown", lambda s, a: s.vpn_shutdown(False), "Bring this tunnel back"),
    ("end", S.end, "Back to the main prompt"),
    ("exit", S.up, "Back to config mode"),
]
MODES = {"exec": EXEC, "config": CONFIG, "config-zone": ZONE_MODE, "config-vpn": VPN_MODE}


# ---------- running a line ----------

def frr_pass(sess: Session, raw: str) -> bool | None:
    """Hand a line this CLI doesn't know to FRR. True = done, False = FRR
    refused it (and said why), None = FRR doesn't know it either."""
    line = g.cidr(raw.strip())
    if sess.mode == "exec":
        out = g.vtysh(line)
    elif sess.mode == "config":
        out = g.vtysh("configure terminal", line)
    elif sess.mode == "frr":
        out = g.vtysh("configure terminal", *sess.frr, line)
    else:
        return None
    if any(out.startswith(e) or f"\n{e}" in out for e in g.FRR_SYNTAX_ERROR):
        return None
    if g.frr_failed(out):
        print(out)
        return False
    if out:
        print(out)
    if sess.mode == "config" and g.FRR_NODE.match(line):
        sess.mode, sess.frr = "frr", [line]
    elif sess.mode == "frr" and line.startswith("address-family"):
        sess.frr.append(line)
    return True


def execute(sess: Session, line: str, show_caret: bool = True) -> bool:
    raw = line.rstrip()
    if not raw.strip() or raw.strip().startswith("!"):
        return True
    toks = raw.split()
    if raw.endswith("?"):
        body = raw[:-1]
        words = (g.next_words(sess.cmds(), body.split(), "") if body.endswith(" ") or not body
                 else g.next_words(sess.cmds(), body.split()[:-1], body.split()[-1]))
        for w, h in words:
            print(f"  {w:<22} {h}")
        if sess.mode in ("exec", "config", "frr"):
            tip("Routing commands (`interface eth1` → `ip address …`, `ip route …`, `router ospf`, "
                "`show ip route`) work here too: they go to the routing engine (FRR).")
        return True
    if sess.mode != "exec" and toks[0].lower() == "do" and len(toks) > 1:
        saved = sess.mode, sess.ctx, list(sess.frr)
        sess.mode = "exec"
        try:
            return execute(sess, " ".join(toks[1:]), show_caret=False)
        finally:
            if (sess.mode, sess.ctx) == ("exec", None):
                sess.mode, sess.ctx, sess.frr = saved
    if sess.mode == "frr":
        word = toks[0].lower()
        if word in ("exit", "exit-address-family") and len(toks) == 1:
            sess.frr.pop()
            if not sess.frr:
                sess.mode = "config"
            return True
        if word == "end" and len(toks) == 1:
            sess.end()
            return True
    tries = ["config"] if sess.mode == "frr" else [sess.mode] + (["config"] if sess.mode in ("config-zone", "config-vpn") else [])
    first = None
    for i, mode in enumerate(tries):
        r = g.match(sess.cmds(mode), toks)
        if r[0] == "ok":
            _, pat, args, fn = r
            if i or sess.mode == "frr":
                sess.mode, sess.ctx, sess.frr = "config", None, []
            sess.failed = False
            fn(sess, args)
            return not sess.failed
        if first is None:
            first = r
    # `interface eth1` from config mode is FRR's (addresses); in a zone it's membership (handled above)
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
        words = [w for w, _ in g.next_words(sess.cmds(), toks, "") if w != "<cr>"]
        if words:
            tip(f"What can come next: {', '.join(words[:8])}. Or type `{raw.strip()} ?`")
    else:
        pos = r[1]
        if show_caret and g.INTERACTIVE:
            col = len(sess.prompt()) + len(" ".join(toks[:pos])) + (1 if pos else 0)
            print(" " * col + "^")
        print("% Invalid input detected at '^' marker.")
        advise(sess, toks, pos, r[2])
    return False


def advise(sess: Session, toks: list[str], pos: int, expected: list[str]) -> None:
    word = toks[pos] if pos < len(toks) else ""
    cands = [w for w, _ in g.next_words(sess.cmds(), toks[:pos], "")
             if w != "<cr>" and w not in g.PLACE_HELP.values()]
    close = difflib.get_close_matches(word.lower(), cands, n=1, cutoff=0.6)
    if close:
        tip(f"Did you mean `{' '.join(toks[:pos] + [close[0]] + toks[pos + 1:])}` ?")
    elif "<ep>" in expected:
        tip("From/to is `any`, a zone (" + (", ".join(sorted(sess.fw.s["zones"])) or "none yet")
            + ") or an address like 10.1.1.10 or 10.1.1.0/24.")
    elif toks[0].lower() == "rule":
        tip("A rule reads: `rule 10 allow tcp from inside to outside port 443`. "
            "The protocol (any, icmp, tcp, udp) and the port are optional; a port needs tcp or udp.")
    elif sess.mode != "exec" and toks[0].lower().startswith("sh"):
        tip(f"`show` commands run at the main prompt. From here, put `do` in front: `do {' '.join(toks)}`")
    elif sess.mode == "exec" and g.match(CONFIG, toks)[0] == "ok":
        tip("That's a configuration command: type `configure terminal` first.")
    elif cands:
        tip(f"What can come here: {', '.join(cands[:10])}")


# ---------- boot ----------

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


def init() -> int:
    """Container start: no zones, nothing forwarded, until `boot` applies the config."""
    try:
        os.unlink(STATE)
    except OSError:
        pass
    fw = Firewall()
    err = fw.apply()
    if err:
        print(err, file=sys.stderr)
        return 1
    fw.save()
    if charon_running():  # a re-boot: close tunnels the old config had
        vpn_sync({}, [n for n in vpn_sas()])
    return 0


def boot(path: str) -> int:
    init()
    sess = Session()
    sess.fw.s["startup"] = path
    sess.fw.save()
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return 0
    sess.batch = True
    errors = apply_config(sess, text)
    e = vpn_sync(sess.fw.s["vpns"], sorted(sess.fw.s["vpns"]))
    if e:
        print(e, file=sys.stderr)
        errors += 1
    return 1 if errors else 0


# ---------- for the web panel ----------

def state_json() -> dict:
    """Everything the show commands show, as data (`firewall json`), for
    netincidentlab's firewall panel. Its tips follow the same rules as the CLI's:
    nudges only while an incident is live."""
    fw = Firewall()
    s, c, nudge = fw.s, counters(), nudge_only()
    links = {}
    for i in ifaces():
        info = (g.jcmd("ip", "-j", "link", "show", "dev", i) or [{}])[0]
        links[i] = "up" if "UP" in info.get("flags", []) and info.get("operstate") != "DOWN" else "down"
    tips = []
    for later, earlier in shadowed(s["rules"])[:1]:
        tips.append("Rules are checked top to bottom and the first match wins. Is there one that never gets a hit?"
                    if nudge else f"Rule {later['seq']} can never match: rule {earlier['seq']} comes first and "
                    f"matches everything rule {later['seq']} would. Give it a lower number to check it first.")
    rules = []
    for r in sorted(s["rules"], key=lambda r: r["seq"]):
        rules.append({**r, "port": r.get("port") or "", "text": rule_text(r), "hits": c.get(f"rule {r['seq']}", 0)})
        for ep in (r["src"], r["dst"]):
            if v_net(ep) is None and ep not in ("any", VPN) and not s["zones"].get(ep):
                tips.append(f"Rule {r['seq']} names zone `{ep}`, which "
                            + ("has no interfaces" if ep in s["zones"] else "doesn't exist") + ", so it never matches.")
    loose = fw.unzoned()
    if loose:
        tips.append(f"{', '.join(loose)} {'is' if len(loose) == 1 else 'are'} in no zone, so nothing is forwarded "
                    f"through {'it' if len(loose) == 1 else 'them'}.")
    if s["forwards"]:
        tips.append("A port forward only changes the destination. A rule must still allow the connection.")
    sas = vpn_sas() if s["vpns"] and charon_running() else {}
    vpns = []
    for name, p in sorted(s["vpns"].items()):
        sa = sas.get(name) or {}
        state = vpn_state(name, p, sa)
        problem = vpn_last_problem(name) if state in ("down", "connecting", "IKE only") else None
        vpns.append({"name": name, "remote": p.get("remote") or "", "psk": p.get("psk") or "",
                     "local": p.get("local", []), "remote_nets": p.get("remote_nets", []),
                     "shutdown": bool(p.get("shutdown")), "state": state, "missing": vpn_missing(p),
                     "in": sa.get("in", 0) if state == "UP" else None, "out": sa.get("out", 0) if state == "UP" else None,
                     "problem": problem[1] if problem else None})
    return {
        "hostname": s["hostname"], "nudge": nudge,
        "interfaces": [{"name": i, "addr": addr_of(i), "zone": fw.zone_of(i), "link": links[i]} for i in ifaces()],
        "zones": {z: m for z, m in sorted(s["zones"].items())},
        "rules": rules,
        "counts": {"stateful": c.get("stateful", 0), "same_zone": c.get("same zone", 0), "default": c.get("default", 0)},
        "nat": [{"zone": z, "hits": c.get(f"nat {z}", 0)} for z in s["nat"]],
        "nat_exempt": s["nat_exempt"], "nat_exempt_hits": c.get("nat exempt vpn", 0),
        "forwards": [{**f, "to_port": f.get("to_port") or "", "text": forward_text(f),
                      "hits": c.get(f"fwd {f['zone']} {f['proto']} {f['port']}", 0)} for f in s["forwards"]],
        "vpns": vpns,
        "tips": tips,
    }


# ---------- interactive ----------

BANNER = (f"{g.TIP}Lab firewall · Learning mode: tips appear under mistakes. "
          f"Start with `show zones`, `show rules`, `show nat`. Type ? for help.{g.RESET}")


def interactive() -> None:
    g.INTERACTIVE = True
    import readline
    sess = Session()

    def complete(text, state):
        buf = readline.get_line_buffer()
        toks = buf[:readline.get_begidx()].split()
        cmds = sess.cmds()
        if sess.mode != "exec" and toks[:1] == ["do"]:
            cmds, toks = EXEC, toks[1:]
        nw = g.next_words(cmds, toks, text)
        words = [w for w, _ in nw if w != "<cr>" and w not in g.PLACE_HELP.values()]
        helps = {w for w, _ in nw}
        if g.PLACE_HELP["<fif>"] in helps:
            words += [i for i in ifaces() if i.startswith(text)]
        if g.PLACE_HELP["<zone>"] in helps or g.PLACE_HELP["<ep>"] in helps:
            words += [z for z in sorted(sess.fw.s["zones"]) if z.startswith(text)]
        if g.PLACE_HELP["<ep>"] in helps and VPN.startswith(text):
            words.append(VPN)
        if g.PLACE_HELP["<peer>"] in helps:
            words += [p for p in sorted(sess.fw.s["vpns"]) if p.startswith(text)]
        return (words + [None])[state] if state < len(words) + 1 else None

    readline.set_completer(complete)
    readline.set_completer_delims(" ")
    readline.parse_and_bind("tab: complete")
    print(BANNER)
    while True:
        try:
            line = input(sess.prompt())
        except EOFError:
            print()
            if sess.mode == "exec":
                return
            sess.end()
            continue
        except KeyboardInterrupt:
            print()
            continue
        sess.fw = Firewall()  # another console may have changed things
        try:
            execute(sess, line)
        except Done:
            return


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "init":
        return init()
    if len(argv) > 1 and argv[1] == "json":
        print(json.dumps(state_json()))
        return 0
    if len(argv) > 1 and argv[1] == "boot":
        return boot(argv[2] if len(argv) > 2 else STARTUP)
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
