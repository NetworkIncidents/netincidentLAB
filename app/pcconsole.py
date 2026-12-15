"""netincidentlab PC console: a lab host's console in the style of a desktop PC's command prompt.

Learners know `ipconfig`, `ping`, `tracert`, `nslookup` and `arp -a` from the PCs
they use every day and from networking courses. This console answers them for a
lab host, which stays a small Linux container: nothing runs on the host but its
own tools (`ip`, `ping`, `traceroute`, `dig`, `ss`, `udhcpc`), so it works for any
host image that has them, built-in, builder-made or imported.

It runs inside netincidentlab (hosts have no Python) on the console's PTY, and drives
the host with `docker exec <container> <argv…>`. Learner input never reaches a
shell: every value is checked (addresses, names, numbers) and passed as its own
argument; the few `sh -c` scripts below are fixed text that take values as "$1"….

Commands: ipconfig [/all|/release|/renew|/flushdns], ping, tracert, nslookup,
arp, route, netstat, netsh interface ip …, getmac, hostname, curl, cls, help, exit.

Wording is our own; only the layouts and field names learners need to recognise
follow the common desktop style. Live tips stay off during an incident (the
marker incidents.py writes for this lab), except plain "how to look" ones.

  python3 -m app.pcconsole CONTAINER HOSTNAME LAB
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time

DEMO = os.environ.get("OPT_DEMO") == "1"
INCIDENT_DIR = "/run/netincidentlab"
PROMPT = "C:\\> "
TIP, RESET, BOLD = "\033[36m", "\033[0m", "\033[1m"
NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
IFACE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,14}$")
MAC_OK = re.compile(r"^[0-9A-Fa-f]{2}([-:][0-9A-Fa-f]{2}){5}$")
CONTAINER_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,200}$")
LEASE_DIR = "/tmp/netincidentlab-dhcp."  # written by the DHCP client conf (builder.DHCP_CLIENT_CONF)

# Everything ipconfig needs, in one round trip. Fixed text, no learner input.
INFO = r"""
echo @hostname; hostname
echo @addr; ip -j addr
echo @route; ip -j -4 route
echo @resolv; cat /etc/resolv.conf 2>/dev/null
echo @procs
for p in /proc/[0-9]*; do
  [ -r "$p/cmdline" ] && { printf '%s ' "${p#/proc/}"; tr '\0\n' '  ' < "$p/cmdline"; echo; }
done 2>/dev/null
echo @lease
for f in /tmp/netincidentlab-dhcp.*; do [ -f "$f" ] && { echo "if=${f#/tmp/netincidentlab-dhcp.}"; cat "$f"; }; done
echo @end
"""

# Start a DHCP client on "$1" the way builder hosts do. The client conf (stdin) is
# installed only when the host has none (builder hosts get it bound read-only).
START_DHCP = r"""
ip -4 addr flush dev "$1"
if [ ! -e /etc/udhcpc/udhcpc.conf ]; then mkdir -p /etc/udhcpc && cat > /etc/udhcpc/udhcpc.conf; else cat > /dev/null; fi
udhcpc -i "$1" -b -t 3 -T 2 -A 3 -x "hostname:$2" >/dev/null 2>&1 </dev/null &
"""

NSLOOKUP = r"""
srv="$1"; name="$2"; kind="$3"
[ -n "$srv" ] || srv=$(awk '/^nameserver/ {print $2; exit}' /etc/resolv.conf 2>/dev/null)
echo "@server $srv"
[ -n "$srv" ] || exit 0
echo @ptr; dig +short +time=1 +tries=1 -x "$srv" @"$srv" 2>/dev/null | head -1
if [ "$kind" = ptr ]; then
  echo @PTR; dig +time=2 +tries=1 -x "$name" @"$srv" 2>&1
else
  echo @A; dig +time=2 +tries=1 "$name" A @"$srv" 2>&1
  echo @AAAA; dig +time=2 +tries=1 "$name" AAAA @"$srv" 2>&1
fi
"""

LINUX = {  # Linux commands learners type out of habit → what this console calls them
    "ip": "ipconfig (addresses), route print (routes), arp -a (neighbours)",
    "ifconfig": "ipconfig", "traceroute": "tracert", "dig": "nslookup", "host": "nslookup",
    "ss": "netstat -an", "udhcpc": "ipconfig /renew", "dhclient": "ipconfig /renew",
    "ls": "nothing: this console is for network commands", "clear": "cls", "cat": "nothing: this console has no files",
    "sudo": "nothing: you're already in charge here", "mtr": "tracert", "tracepath": "tracert",
}
NO_FILES = {"cd", "dir", "type", "copy", "del", "md", "mkdir", "notepad"}

HELP = """Network commands on this PC:
  ipconfig [/all]             its addresses, mask, gateway (and DHCP, DNS, MAC with /all)
  ipconfig /release | /renew  give back / ask again for a DHCP address [adapter]
  ping [-n N|-t] [-l size] [-i ttl] [-f] host
                              send echo requests (-t: until Ctrl+C, -f: don't fragment)
  tracert [-h hops] host      every router on the way to host
  nslookup name [server]      ask a DNS server for a name's address (or an address's name)
  arp -a | -d [addr|*] | -s addr mac
                              who it has found on its own network (MAC addresses)
  route print | add | delete | change
                              its routing table: route add 10.9.0.0 mask 255.255.0.0 10.1.1.1
  netstat [-an] [-r]          connections and listening ports (-r: routing table)
  netsh interface ip set address eth1 static 10.1.1.20 255.255.255.0 10.1.1.1
  netsh interface ip set address eth1 dhcp
  netsh interface ip set dns eth1 static 10.1.1.1   (add dns … to add another)
  netsh interface ip show config
  getmac, hostname, curl URL, cls, exit
Linux shell instead: Shift-click this host on the canvas."""

COMMANDS = ["ipconfig", "ping", "tracert", "nslookup", "arp", "route", "netstat", "netsh", "getmac",
            "hostname", "curl", "cls", "help", "exit", "ver"]


class Refused(Exception):
    """A learner mistake: printed as is, no traceback."""


# ---------- talking to the host ----------

class Host:
    def __init__(self, container: str, demo: bool = DEMO):
        if not CONTAINER_OK.match(container):
            raise SystemExit("bad container name")
        self.container, self.demo = container, demo

    def argv(self, args: list[str], tty: bool = False, stdin: bool = False) -> list[str]:
        if self.demo:  # demo mode: no lab, run the same tools locally
            return list(args)
        return ["docker", "exec", *(["-t"] if tty else []), *(["-i"] if stdin else []), self.container, *args]

    def run(self, *args: str, input: str | None = None, timeout: float = 20) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self.argv(list(args), stdin=input is not None), input=input, text=True,
                                  stdin=None if input is not None else subprocess.DEVNULL,
                                  capture_output=True, timeout=timeout, start_new_session=True)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 124, "", "timed out")
        except OSError as e:
            return subprocess.CompletedProcess(args, 127, "", str(e))

    def sh(self, script: str, *args: str, input: str | None = None, timeout: float = 20):
        return self.run("sh", "-c", script, "sh", *args, input=input, timeout=timeout)

    def stream(self, *args: str):
        """Start a long command; yields its output lines. First line read is the remote pid.
        A remote tty keeps the tool's output line by line (pipes would buffer it)."""
        argv = self.argv(["sh", "-c", 'echo "@pid $$"; exec "$@"', "sh", *args], tty=True)
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)

    def interrupt(self, pid: int) -> None:
        if pid > 1:
            self.run("kill", "-INT", str(pid), timeout=5)


# ---------- small helpers ----------

def mask_of(plen: int) -> str:
    return str(ipaddress.IPv4Network(f"0.0.0.0/{plen}").netmask)


def plen_of(mask: str) -> int:
    try:
        return ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
    except ValueError:
        raise Refused(f"{mask} isn't a subnet mask (it must be ones then zeros, like 255.255.255.0).")


def ipv4(s: str, what: str = "address") -> str:
    try:
        return str(ipaddress.IPv4Address(s))
    except ValueError:
        raise Refused(f"{s} isn't an IPv4 {what} (four numbers 0–255, like 10.1.1.1).")


def dashes(mac: str) -> str:
    return mac.replace(":", "-").upper()


def field(label: str, value: str = "", width: int = 39) -> str:
    """`   IPv4 Address. . . . . : value`, the dots on fixed columns so they line up."""
    s = "   " + label
    s += "".join("." if (width - col) % 2 else " " for col in range(len(s), width))
    return f"{s} : {value}"


def natural(name: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def opt(word: str) -> str | None:
    """`-n`, `/n` → 'n' (lower case); anything else → None."""
    return word[1:].lower() if len(word) > 1 and word[0] in "-/" else None


class Info:
    """What ipconfig needs, from one INFO round trip."""

    def __init__(self, text: str):
        sec: dict[str, list[str]] = {}
        cur = None
        for line in text.splitlines():
            if line.startswith("@"):
                cur = line[1:].strip()
                sec[cur] = []
            elif cur:
                sec[cur].append(line)
        self.hostname = (sec.get("hostname") or ["?"])[0].strip()
        try:
            self.links = json.loads("\n".join(sec.get("addr", [])) or "[]")
            self.routes = json.loads("\n".join(sec.get("route", [])) or "[]")
            self.ok = True
        except ValueError:
            self.links, self.routes, self.ok = [], [], False
        self.dns = [l.split()[1] for l in sec.get("resolv", []) if l.startswith("nameserver") and len(l.split()) > 1]
        self.dhcp: dict[str, int] = {}  # iface → udhcpc pid
        for l in sec.get("procs", []):
            parts = l.split()
            if len(parts) > 1 and os.path.basename(parts[1]) == "udhcpc":
                for i, a in enumerate(parts[2:], 2):
                    if a == "-i" and i + 1 < len(parts):
                        self.dhcp[parts[i + 1]] = int(parts[0])
                    elif a.startswith("-i") and len(a) > 2:
                        self.dhcp[a[2:]] = int(parts[0])
                    elif a.startswith("--interface="):
                        self.dhcp[a.split("=", 1)[1]] = int(parts[0])
        self.lease: dict[str, dict] = {}
        cur_if = None
        for l in sec.get("lease", []):
            k, _, v = l.partition("=")
            if k == "if":
                cur_if = v
                self.lease[cur_if] = {}
            elif cur_if:
                self.lease[cur_if][k] = v

    def adapters(self) -> list[dict]:
        return sorted((l for l in self.links if l.get("ifname") != "lo" and l.get("link_type") != "loopback"),
                      key=lambda l: natural(l["ifname"]))

    def v4(self, link: dict) -> list[dict]:
        return [a for a in link.get("addr_info", []) if a.get("family") == "inet"]

    def gateway(self, ifname: str) -> str:
        for r in self.routes:
            if r.get("dst") == "default" and r.get("dev") == ifname and r.get("gateway"):
                return r["gateway"]
        return ""

    def up(self, link: dict) -> bool:
        return "LOWER_UP" in link.get("flags", []) and "UP" in link.get("flags", [])


# ---------- ping / tracert output, translated line by line ----------

UNREACH = {
    "destination host unreachable": "Destination host unreachable.",
    "destination net unreachable": "Destination net unreachable.",
    "time to live exceeded": "TTL expired in transit.",
    "destination port unreachable": "Destination port unreachable.",
    "destination protocol unreachable": "Destination protocol unreachable.",
    "packet filtered": "Communication administratively prohibited.",
    "destination host prohibited": "Communication administratively prohibited.",
    "destination net prohibited": "Communication administratively prohibited.",
}
NAME_FAIL = re.compile(r"^(?:ping|traceroute): (?:bad address '([^']+)'|(.+?): (?:Name does not resolve|Try again|"
                       r"Temporary failure in name resolution|Name or service not known|"
                       r"No address associated with hostname|Unknown host|unknown host))", re.I)


class PingTally:
    """Turns iputils `ping -n -O` lines into desktop-style lines; keeps the counts."""

    def __init__(self, size: int):
        self.size, self.target, self.addr = size, "", ""
        self.sent = 0
        self.replies: list[float] = []
        self.done: set[int] = set()
        self.max_seq = 0
        self.unreach_self = False
        self.no_route = False
        self.name_failed = ""

    def line(self, l: str) -> list[str]:
        m = re.match(r"^PING (\S+) \(([\d.]+)\)", l)
        if m:
            self.target, self.addr = m.groups()
            shown = self.addr if self.target == self.addr else f"{self.target} [{self.addr}]"
            return ["", f"Pinging {shown} with {self.size} bytes of data:"]
        m = re.match(r"^\d+ bytes from ([\d.]+): icmp_seq=(\d+) ttl=(\d+) time=([\d.]+) ms", l)
        if m:
            src, seq, ttl, t = m.group(1), int(m.group(2)), m.group(3), float(m.group(4))
            if seq in self.done:  # duplicate
                return []
            self.done.add(seq)
            self.max_seq = max(self.max_seq, seq)
            self.replies.append(t)
            ms = "time<1ms" if t < 1 else f"time={round(t)}ms"
            return [f"Reply from {src}: bytes={self.size} {ms} TTL={ttl}"]
        m = re.match(r"^no answer yet for icmp_seq=(\d+)", l)
        if m:
            seq = int(m.group(1))
            self.max_seq = max(self.max_seq, seq)
            if seq in self.done:
                return []
            self.done.add(seq)
            return ["Request timed out."]
        m = re.match(r"^From ([\d.]+)(?: \([\d.]+\))? icmp_seq=(\d+) (.+)$", l)
        if m:
            src, seq, why = m.group(1), int(m.group(2)), m.group(3).strip()
            self.max_seq = max(self.max_seq, seq)
            if seq in self.done:
                return []
            self.done.add(seq)
            if why.lower().startswith("frag needed"):
                return ["Packet needs to be fragmented but DF set."
                        + (f" (the next link's MTU is {m2.group(1)})" if (m2 := re.search(r"mtu = (\d+)", why)) else "")]
            text = UNREACH.get(why.lower(), why[:1].upper() + why[1:].lower() + ".")
            if text.startswith("Destination host unreachable"):
                self.unreach_self = True
            return [f"Reply from {src}: {text}"]
        m = re.match(r"^(\d+) packets transmitted", l)
        if m:
            self.sent = int(m.group(1))
            return []
        if re.match(r"^ping: (?:connect|sendmsg|sendto): Network (?:is )?unreachable", l, re.I):
            if not self.no_route:
                self.no_route = True
                return ["Can't send: this PC has no route to that address."]
            return []
        m = re.match(r"^ping: local error: [Mm]essage too long, mtu=(\d+)", l)
        if m:
            return [f"Packet needs to be fragmented but DF set. (this PC's own link MTU is {m.group(1)})"]
        m = NAME_FAIL.match(l)
        if m:
            self.name_failed = m.group(1) or m.group(2)
            return []
        if l.startswith(("---", "rtt ", "round-trip", "PING", "WARNING")) or not l.strip():
            return []
        if l.startswith("ping: "):
            return [l[6:][:1].upper() + l[7:]]
        return []

    def missing(self) -> list[str]:
        """Echo requests that got no line at all (the last ones): timed out."""
        upto = max(self.sent, self.max_seq)
        return ["Request timed out." for s in range(1, upto + 1) if s not in self.done]

    def summary(self) -> list[str]:
        sent = max(self.sent, self.max_seq, len(self.done))
        got = len(self.replies)
        if not sent:
            return []
        out = ["", f"Ping statistics for {self.addr or self.target}:",
               f"    Packets: Sent = {sent}, Received = {got}, Lost = {sent - got} ({round(100 * (sent - got) / sent)}% loss)"]
        if got:
            out += ["Round trip times in milliseconds:",
                    f"    Minimum = {round(min(self.replies))}ms, Maximum = {round(max(self.replies))}ms, "
                    f"Average = {round(sum(self.replies) / got)}ms"]
        return out + [""]


ANNOT = {"!H": "Destination host unreachable.", "!N": "Destination net unreachable.",
         "!P": "Destination protocol unreachable.", "!F": "Packet needs to be fragmented but DF set.",
         "!X": "Communication administratively prohibited.", "!A": "Communication administratively prohibited.",
         "!C": "Communication administratively prohibited.", "!S": "Source route failed."}


def trace_line(l: str) -> str | None:
    """One busybox `traceroute -n` hop line → a desktop-style hop line (None: not a hop line)."""
    m = re.match(r"^\s*(\d+)\s+(.*)$", l)
    if not m:
        return None
    hop, rest = int(m.group(1)), m.group(2).split()
    probes, addr, note = [], "", ""
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "*":
            probes.append("*")
        elif re.match(r"^\d+(\.\d+)?$", t) and i + 1 < len(rest) and rest[i + 1] == "ms":
            v = float(t)
            probes.append("<1 ms" if v < 1 else f"{round(v)} ms")
            i += 1
        elif t.startswith("!"):
            note = ANNOT.get(t, "")
        else:
            try:
                ipaddress.ip_address(t.strip("()"))
                addr = t.strip("()")
            except ValueError:
                pass
        i += 1
    cols = "".join(f"{p:>6}   " for p in probes[:3])
    if not addr:
        return f"{hop:>3}  {cols} Request timed out."
    return f"{hop:>3}  {cols} {addr}" + (f"  reports: {note}" if note else "")


# ---------- nslookup ----------

def dig_parse(text: str) -> dict:
    out = {"status": "", "aa": False, "answers": [], "timeout": False}
    sect = ""
    for l in text.splitlines():
        if "timed out" in l or "no servers could be reached" in l:
            out["timeout"] = True
        m = re.search(r"status: ([A-Z]+)", l)
        if m:
            out["status"] = m.group(1)
        m = re.match(r";; flags: ([a-z ]+);", l)
        if m:
            out["aa"] = "aa" in m.group(1).split()
        if l.startswith(";; ANSWER SECTION"):
            sect = "answer"
            continue
        if l.startswith(";;") or not l.strip():
            if not l.strip():
                sect = ""
            continue
        if sect == "answer":
            p = l.split()
            if len(p) >= 5:
                out["answers"].append((p[0].rstrip("."), p[3], p[4].rstrip(".")))
    return out


# ---------- the console ----------

class Console:
    def __init__(self, host: Host, name: str, lab: str = ""):
        self.host, self.name, self.lab = host, name, lab
        self.out = sys.stdout

    # output
    def p(self, *lines: str) -> None:
        for l in lines:
            print(l, file=self.out)
        self.out.flush()

    def nudge_only(self) -> bool:
        return bool(self.lab) and os.path.exists(f"{INCIDENT_DIR}/incident-live-{self.lab}")

    def tip(self, text: str, nudge: str | None = None) -> None:
        """A learning tip. During an incident only `nudge` (where to look) is shown, if any."""
        if self.nudge_only():
            if not nudge:
                return
            text = nudge
        self.p(f"{TIP}  tip: {text}{RESET}")

    def info(self) -> Info:
        r = self.host.sh(INFO)
        i = Info(r.stdout)
        if not i.ok:
            raise Refused("This host's `ip` command can't report its settings (it needs iproute2's `ip -j`).")
        return i

    # dispatch
    def run_line(self, line: str) -> bool:
        """Run one command line. False = exit."""
        line = line.strip()
        if not line:
            return True
        try:
            words = shlex.split(line, posix=True)
        except ValueError:
            self.p("Those quotes don't close. Try again without them, or close them.")
            return True
        cmd = words[0].lower()
        if cmd.endswith(".exe"):
            cmd = cmd[:-4]
        args = words[1:]
        try:
            if cmd in ("exit", "logout", "quit"):
                return False
            fn = getattr(self, f"c_{cmd}", None) if cmd in COMMANDS or cmd == "?" else None
            if cmd == "?":
                fn = self.c_help
            if fn:
                fn(args)
            elif cmd in LINUX:
                self.p(f"'{words[0]}' is a Linux command; this is the PC console.")
                self.tip(f"Here: {LINUX[cmd]}. For a Linux shell, Shift-click the host on the canvas.",
                         f"Here: {LINUX[cmd]}. For a Linux shell, Shift-click the host on the canvas.")
            elif cmd in NO_FILES:
                self.p("This console has no files or folders: it's for network commands. Type help for the list.")
            else:
                self.p(f"'{words[0]}' isn't a command here. Type help for the list.")
        except Refused as e:
            self.p(str(e))
        return True

    # ----- simple ones -----
    def c_help(self, args):
        self.p(HELP)

    def c_ver(self, args):
        self.p("", "PC console (a Linux host underneath)", "")

    def c_cls(self, args):
        self.out.write("\033[2J\033[3J\033[H")
        self.out.flush()

    def c_hostname(self, args):
        self.p(self.host.run("hostname").stdout.strip() or self.name)

    def c_getmac(self, args):
        i = self.info()
        self.p("", f"{'Physical Address':<22}Adapter", f"{'=' * 19:<22}{'=' * 7}")
        for l in i.adapters():
            self.p(f"{dashes(l.get('address', '')):<22}{l['ifname']}")
        self.p("")

    def c_curl(self, args):
        if not args:
            raise Refused("curl needs an address, like: curl http://10.2.2.10")
        self._stream(["curl", "-sS", "-m", "15", *args], lambda l: [l])
        self.p("")

    # ----- ipconfig -----
    def c_ipconfig(self, args):
        flags = [opt(a) for a in args if opt(a)]
        names = [a for a in args if not opt(a)]
        if not flags:
            return self.show_ipconfig(full=False)
        f = flags[0]
        if f in ("all",):
            return self.show_ipconfig(full=True)
        if f in ("release", "renew"):
            return self.dhcp_action(f, names[0] if names else None)
        if f in ("flushdns", "displaydns", "registerdns"):
            self.p("", "This PC keeps no DNS cache: every lookup asks the DNS server again, so there's nothing to "
                   "show or clear.", "")
            return
        if f in ("?", "help", "h"):
            self.p("ipconfig [/all | /release [adapter] | /renew [adapter] | /flushdns]")
            return
        raise Refused(f"ipconfig doesn't know /{f}. Try: ipconfig /all, /release, /renew")

    def show_ipconfig(self, full: bool, only: str | None = None, info: Info | None = None):
        i = info or self.info()
        out = ["", "IP Configuration", ""]
        if full:
            out += [field("Host Name", i.hostname), field("Primary DNS Suffix", ""), field("Node Type", "Hybrid"),
                    field("IP Routing Enabled", "No"), ""]
        dhcp_waiting = []
        no_gw = []
        for l in i.adapters():
            name = l["ifname"]
            if only and name != only:
                continue
            out.append(f"Ethernet adapter {name}:")
            out.append("")
            if not i.up(l):
                out += [field("Media State", "Media disconnected"), field("Connection-specific DNS Suffix", "")]
                if full:
                    out += [field("Physical Address", dashes(l.get("address", ""))),
                            field("DHCP Enabled", "Yes" if name in i.dhcp else "No")]
                out.append("")
                continue
            v4 = i.v4(l)
            v6 = [a for a in l.get("addr_info", []) if a.get("family") == "inet6"]
            lease = i.lease.get(name, {})
            out.append(field("Connection-specific DNS Suffix", ""))
            if full:
                out += [field("Physical Address", dashes(l.get("address", ""))),
                        field("DHCP Enabled", "Yes" if name in i.dhcp else "No")]
            for a in v6:
                label = "Link-local IPv6 Address" if a.get("scope") == "link" else "IPv6 Address"
                out.append(field(label, f"{a['local']}%{l.get('ifindex', '')}" if a.get("scope") == "link" else a["local"]))
            if v4:
                for a in v4:
                    out.append(field("IPv4 Address", a["local"]))
                    out.append(field("Subnet Mask", mask_of(a["prefixlen"])))
            elif name in i.dhcp:
                out.append(field("IPv4 Address", "(none yet: asking a DHCP server)"))
                dhcp_waiting.append(name)
            else:
                out.append(field("IPv4 Address", "(none)"))
            if full and name in i.dhcp and v4 and lease.get("obtained", "").isdigit():
                got = int(lease["obtained"])
                secs = int(lease["lease"]) if lease.get("lease", "").isdigit() else 0
                zone = " UTC" if time.timezone == 0 and not time.daylight else ""  # netincidentlab's clock
                out.append(field("Lease Obtained", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(got)) + zone))
                out.append(field("Lease Expires", "never" if secs >= 0xFFFFFFFF or not secs else
                                 time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(got + secs)) + zone))
            gw = i.gateway(name)
            out.append(field("Default Gateway", gw))
            if v4 and not gw:
                no_gw.append(name)
            if full:
                if name in i.dhcp and lease.get("server"):
                    out.append(field("DHCP Server", lease["server"]))
                if i.dns:
                    out.append(field("DNS Servers", i.dns[0]))
                    out += [" " * 42 + d for d in i.dns[1:]]
            out.append("")
        if only and not any(l["ifname"] == only for l in i.adapters()):
            raise Refused(f"This PC has no adapter called {only}. It has: "
                          + ", ".join(l["ifname"] for l in i.adapters()))
        self.p(*out)
        if dhcp_waiting:
            self.tip(f"No DHCP server has answered {', '.join(dhcp_waiting)} yet, and the PC keeps asking. "
                     "A desktop PC would show a 169.254.x.x address now: it means the same thing. Look at the "
                     "router's `show ip dhcp pool`, or its `ip helper-address` if the server is on another network.",
                     "No DHCP answer yet (a desktop PC would show 169.254.x.x here). Capture on this host's "
                     "cable shows whether its requests get any reply.")
        elif no_gw and not only:
            self.tip("No default gateway: this PC can reach its own network only. Anything else needs a "
                     "gateway (a router on this network).")

    def dhcp_action(self, what: str, only: str | None):
        i = self.info()
        names = [l["ifname"] for l in i.adapters() if not only or l["ifname"] == only]
        if only and not names:
            raise Refused(f"This PC has no adapter called {only}.")
        dhcp = [n for n in names if n in i.dhcp]
        if not dhcp:
            fixed = ", ".join(names) or "its adapters"
            self.p("", f"DHCP isn't on for {fixed}: the address is fixed (set when the lab starts), so there's "
                   f"nothing to {what}.", "")
            self.tip(f"To let it ask for one: netsh interface ip set address {names[0] if names else 'eth1'} dhcp")
            return
        for n in dhcp:
            self.host.run("kill", "-USR2" if what == "release" else "-USR1", str(i.dhcp[n]), timeout=5)
        if what == "release":
            time.sleep(0.8)
            self.p("", f"Released the DHCP address of {', '.join(dhcp)}. `ipconfig /renew` asks for one again.")
            for n in dhcp:
                self.show_ipconfig(False, only=n)
            return
        self.p(f"Asking a DHCP server for {', '.join(dhcp)}…")
        self.wait_address(dhcp)

    def wait_address(self, names: list[str], seconds: float = 12) -> None:
        t0 = time.time()
        got = []
        while time.time() - t0 < seconds:
            i = self.info()
            got = [l["ifname"] for l in i.adapters() if l["ifname"] in names and i.v4(l)]
            if len(got) == len(names):
                break
            time.sleep(0.5)
        else:
            i = self.info()
        for n in names:
            self.show_ipconfig(False, only=n, info=i)
        if len(got) < len(names):
            missing = [n for n in names if n not in got]
            self.p(f"No DHCP answer for {', '.join(missing)} within {int(seconds)} s. The PC keeps asking in the "
                   "background; `ipconfig` shows when it gets one.")

    # ----- ping -----
    def c_ping(self, args):
        count, forever, size, ttl, wait, df, target = 4, False, 32, None, 4000, False, None
        it = iter(args)
        for a in it:
            o = opt(a)
            if o is None:
                if target:
                    raise Refused(f"ping takes one target; got {target} and {a}.")
                target = a
                continue
            try:
                if o == "t":
                    forever = True
                elif o == "n":
                    count = int(next(it))
                    if not 1 <= count <= 1000:
                        raise Refused("ping -n takes 1 to 1000.")
                elif o == "l":
                    size = int(next(it))
                    if not 0 <= size <= 65500:
                        raise Refused("ping -l takes a size from 0 to 65500 bytes.")
                elif o == "i":
                    ttl = int(next(it))
                    if not 1 <= ttl <= 255:
                        raise Refused("ping -i takes a TTL from 1 to 255.")
                elif o == "w":
                    wait = int(next(it))
                    if not 1 <= wait <= 60000:
                        raise Refused("ping -w takes a timeout in milliseconds, 1 to 60000.")
                elif o == "f":
                    df = True
                elif o in ("4", "a"):
                    pass
                elif o in ("?", "h", "help"):
                    self.p("ping [-t] [-n count] [-l size] [-i TTL] [-w timeout-ms] [-f] host")
                    return
                else:
                    raise Refused(f"ping doesn't know -{o}. Try: ping -n 10 10.1.1.1, ping -t 10.1.1.1")
            except (StopIteration, ValueError):
                raise Refused(f"ping -{o} needs a number after it.")
        if not target:
            raise Refused("ping needs an address or a name, like: ping 10.1.1.1")
        self.check_target(target)
        argv = ["ping", "-n", "-O", "-s", str(size), "-W", str(max(1, math.ceil(wait / 1000)))]
        if not forever:
            argv += ["-c", str(count)]
        if ttl:
            argv += ["-t", str(ttl)]
        if df:
            argv += ["-M", "do"]
        argv.append(target)
        tally = PingTally(size)
        stopped = self._stream(argv, tally.line)
        if tally.name_failed:
            self.p(f"Couldn't find host {tally.name_failed}: no DNS answer for that name.")
            self.tip("Check the name, and the DNS Servers line in `ipconfig /all`; `nslookup NAME` asks the "
                     "DNS server directly.", "`ipconfig /all` and `nslookup NAME` show where names get looked up.")
            return
        if not stopped:
            self.p(*tally.missing())
        else:
            self.p("Control-C")
        self.p(*tally.summary())
        if tally.no_route:
            self.tip("This PC sends anything outside its own networks to its default gateway. "
                     "`ipconfig` shows whether it has one, `route print` shows all its routes.",
                     "`route print` shows where this PC sends traffic.")
        elif tally.unreach_self:
            self.tip("'Destination host unreachable' from this PC's own address: nobody answered its ARP "
                     "request, so it never sent the ping. The target (or the gateway, for other networks) is "
                     "off, unplugged or not on this subnet. `arp -a` shows who did answer.",
                     "`arp -a` shows which neighbours answered this PC's ARP requests.")
        elif not stopped and tally.addr and not tally.replies:
            self.tip("No replies. Work outward: ping your default gateway first (see `ipconfig`), then "
                     f"`tracert {target}` shows how far packets get.",
                     f"Work outward: ping the gateway first, then `tracert {target}`.")

    def check_target(self, target: str) -> None:
        try:
            ipaddress.IPv4Address(target)
            return
        except ValueError:
            pass
        if not NAME_OK.match(target) or re.match(r"^[\d.]+$", target):
            raise Refused(f"{target} isn't an address or a host name.")

    def _stream(self, argv: list[str], translate) -> bool:
        """Run argv on the host, printing translate(line) as lines arrive. True = stopped with Ctrl+C."""
        proc = self.host.stream(*argv)
        pid, stopped = 0, False
        while True:
            try:
                raw = proc.stdout.readline()
                if not raw:
                    break
                l = raw.decode(errors="replace").rstrip("\r\n")
            except KeyboardInterrupt:
                if stopped:  # second Ctrl+C: stop waiting
                    proc.kill()
                    break
                stopped = True
                self.host.interrupt(pid)
                continue
            if l.startswith("@pid ") and not pid:
                try:
                    pid = int(l[5:])
                except ValueError:
                    pass
                continue
            self.p(*translate(l))
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return stopped

    # ----- tracert -----
    def c_tracert(self, args):
        hops, wait, target = 30, 2000, None
        it = iter(args)
        for a in it:
            o = opt(a)
            if o is None:
                target = a
                continue
            try:
                if o == "h":
                    hops = int(next(it))
                    if not 1 <= hops <= 64:
                        raise Refused("tracert -h takes 1 to 64 hops.")
                elif o == "w":
                    wait = int(next(it))
                elif o in ("d", "4"):
                    pass
                elif o in ("?", "help"):
                    self.p("tracert [-d] [-h maximum_hops] [-w timeout-ms] host")
                    return
                else:
                    raise Refused(f"tracert doesn't know -{o}. Try: tracert -h 10 10.3.3.10")
            except (StopIteration, ValueError):
                raise Refused(f"tracert -{o} needs a number after it.")
        if not target:
            raise Refused("tracert needs an address or a name, like: tracert 10.3.3.10")
        self.check_target(target)
        wsec = max(1, min(10, math.ceil(wait / 1000)))
        state = {"name_failed": "", "no_route": False, "started": False}

        def translate(l: str) -> list[str]:
            m = re.match(r"^traceroute to (\S+) \(([\d.]+)\), (\d+) hops max", l)
            if m:
                state["started"] = True
                shown = m.group(2) if m.group(1) == m.group(2) else f"{m.group(1)} [{m.group(2)}]"
                return ["", f"Tracing route to {shown}", f"over a maximum of {m.group(3)} hops "
                        "(Ctrl+C stops it):", ""]
            m = NAME_FAIL.match(l)
            if m:
                state["name_failed"] = m.group(1) or m.group(2)
                return []
            if re.search(r"Network (is )?unreachable", l):
                state["no_route"] = True
                return []
            h = trace_line(l)
            return [h] if h else []

        stopped = self._stream(["traceroute", "-n", "-I", "-q", "3", "-w", str(wsec), "-m", str(hops), target],
                               translate)
        if state["name_failed"]:
            self.p(f"Couldn't find host {state['name_failed']}: no DNS answer for that name.")
            self.tip("`nslookup NAME` asks the DNS server directly; `ipconfig /all` shows which one this PC uses.")
            return
        if state["no_route"]:
            self.p("Can't send: this PC has no route to that address.")
            self.tip("This PC sends anything outside its own networks to its default gateway: see `ipconfig`.",
                     "`route print` shows where this PC sends traffic.")
            return
        self.p("", "Stopped." if stopped else "Trace complete.", "")

    # ----- nslookup -----
    def c_nslookup(self, args):
        args = [a for a in args if not opt(a)]  # -type=… etc. aren't supported; ignore quietly
        if not args:
            raise Refused("nslookup needs a name, like: nslookup example.com (or nslookup NAME SERVER)")
        name, server = args[0], (args[1] if len(args) > 1 else "")
        if server:
            server = ipv4(server, "DNS server address")
        kind = "a"
        try:
            ipaddress.IPv4Address(name)
            kind = "ptr"
        except ValueError:
            if not NAME_OK.match(name):
                raise Refused(f"{name} isn't a host name.")
        r = self.host.sh(NSLOOKUP, server, name, kind, timeout=15)
        sec: dict[str, list[str]] = {}
        cur, srv = None, ""
        for l in r.stdout.splitlines():
            if l.startswith("@server"):
                srv = l[7:].strip()
            elif l.startswith("@"):
                cur = l[1:].strip()
                sec[cur] = []
            elif cur:
                sec[cur].append(l)
        if not srv:
            self.p("This PC has no DNS server set.")
            self.tip("`ipconfig /all` shows its DNS servers; set one with "
                     "netsh interface ip set dns eth1 static ADDRESS (or get one by DHCP).",
                     "`ipconfig /all` shows its DNS servers.")
            return
        ptr = (sec.get("ptr") or [""])[0].strip().rstrip(".")
        if ";" in ptr or " " in ptr:
            ptr = ""
        self.p(f"Server:  {ptr or '(no name)'}", f"Address:  {srv}", "")
        if kind == "ptr":
            d = dig_parse("\n".join(sec.get("PTR", [])))
            names = [v for _, t, v in d["answers"] if t == "PTR"]
            if names:
                self.p(f"Name:    {names[0]}", f"Address:  {name}", "")
            else:
                self.no_answer(d, name, srv)
            return
        a, aaaa = dig_parse("\n".join(sec.get("A", []))), dig_parse("\n".join(sec.get("AAAA", [])))
        addrs = [v for _, t, v in aaaa["answers"] if t == "AAAA"] + [v for _, t, v in a["answers"] if t == "A"]
        if not addrs:
            self.no_answer(a, name, srv)
            return
        final = next((n for n, t, _ in a["answers"] + aaaa["answers"] if t in ("A", "AAAA")), name)
        aliases = sorted({n for n, t, _ in a["answers"] if t == "CNAME"} - {final})
        out = [] if a["aa"] else ["Non-authoritative answer:"]
        out.append(f"Name:    {final}")
        out.append(f"{'Addresses' if len(addrs) > 1 else 'Address'}:  {addrs[0]}")
        out += [" " * 12 + x for x in addrs[1:]]
        if aliases:
            out.append(f"Aliases:  {aliases[0]}")
            out += [" " * 10 + x for x in aliases[1:]]
        self.p(*out, "")

    def no_answer(self, d: dict, name: str, srv: str) -> None:
        if d["timeout"]:
            self.p(f"*** The DNS server {srv} didn't answer (timed out).", "")
            self.tip(f"Can this PC reach {srv} at all? Try `ping {srv}`.")
        elif d["status"] == "NXDOMAIN":
            self.p(f"*** {name}: no such name (the server says it doesn't exist).", "")
        elif d["status"] == "SERVFAIL":
            self.p(f"*** The DNS server {srv} couldn't look up {name} (it failed while asking further).", "")
        elif d["status"] == "REFUSED":
            self.p(f"*** The DNS server {srv} refused to answer.", "")
        else:
            self.p(f"*** {name} has no address records.", "")

    # ----- arp -----
    def c_arp(self, args):
        flags = [opt(a) for a in args if opt(a)]
        rest = [a for a in args if not opt(a)]
        f = flags[0] if flags else "a"
        if f in ("a", "g"):
            return self.show_arp(rest[0] if rest else None)
        if f == "d":
            target = rest[0] if rest else "*"
            if target == "*":
                for l in self.info().adapters():
                    self.host.run("ip", "neigh", "flush", "dev", l["ifname"])
                self.p("Cleared the ARP cache.")
                return
            ip = ipv4(target)
            r = self.host.run("ip", "neigh", "show", "to", ip)
            devs = re.findall(r"\bdev (\S+)", r.stdout)
            if not devs:
                raise Refused(f"{ip} isn't in the ARP cache.")
            for d in devs:
                if IFACE_OK.match(d):
                    self.host.run("ip", "neigh", "del", ip, "dev", d)
            self.p(f"Removed {ip} from the ARP cache.")
            return
        if f == "s":
            if len(rest) < 2:
                raise Refused("arp -s needs an address and a MAC address: arp -s 10.1.1.1 aa-bb-cc-dd-ee-ff")
            ip, mac = ipv4(rest[0]), rest[1]
            if not MAC_OK.match(mac):
                raise Refused(f"{mac} isn't a MAC address (six pairs like aa-bb-cc-dd-ee-ff).")
            dev = self.dev_for(ip)
            r = self.host.run("ip", "neigh", "replace", ip, "lladdr", mac.replace("-", ":").lower(),
                              "nud", "permanent", "dev", dev)
            self.p(r.stderr.strip() or f"Added a static ARP entry: {ip} is {dashes(mac)} (on {dev}).")
            return
        raise Refused("arp -a shows the cache; arp -d [address|*] clears; arp -s address mac adds a static entry.")

    def dev_for(self, ip: str) -> str:
        r = self.host.run("ip", "-j", "route", "get", ip)
        try:
            dev = json.loads(r.stdout)[0]["dev"]
        except (ValueError, IndexError, KeyError):
            raise Refused(f"This PC has no route to {ip}.")
        if not IFACE_OK.match(dev):
            raise Refused(f"Unexpected adapter name {dev!r}.")
        return dev

    def show_arp(self, only: str | None):
        if only:
            only = ipv4(only)
        i = self.info()
        r = self.host.run("ip", "-j", "-4", "neigh")
        try:
            neigh = json.loads(r.stdout or "[]")
        except ValueError:
            neigh = []
        out, any_rows, waiting = [], False, []
        for l in i.adapters():
            rows = [n for n in neigh if n.get("dev") == l["ifname"] and (not only or n.get("dst") == only)]
            v4 = i.v4(l)
            if not rows or not v4:
                continue
            any_rows = True
            out += ["", f"Interface: {v4[0]['local']} --- {l['ifname']}",
                    f"  {'Internet Address':<22}{'Physical Address':<22}Type"]
            for n in sorted(rows, key=lambda n: ipaddress.IPv4Address(n["dst"])):
                st = n.get("state") or []
                if "FAILED" in st or "INCOMPLETE" in st or not n.get("lladdr"):
                    out.append(f"  {n['dst']:<22}{'(no answer)':<22}-")
                    waiting.append(n["dst"])
                else:
                    out.append(f"  {n['dst']:<22}{dashes(n['lladdr']):<22}"
                               f"{'static' if 'PERMANENT' in st else 'dynamic'}")
        if not any_rows:
            self.p("No ARP entries found." if not only else f"{only} isn't in the ARP cache.")
            self.tip("The ARP cache fills as this PC talks: `ping` a neighbour, then look again.")
            return
        self.p(*out, "")
        if waiting:
            self.tip(f"'(no answer)': this PC asked who has {', '.join(waiting)} and nobody replied.",
                     f"'(no answer)': nobody replied to this PC's ARP request for {', '.join(waiting)}.")

    # ----- route -----
    def c_route(self, args):
        words = [a for a in args if a.lower() not in ("-p", "/p", "-4", "/4", "-f", "/f")]
        persistent = any(a.lower() in ("-p", "/p") for a in args)
        if not words or words[0].lower() == "print":
            return self.route_print()
        verb, rest = words[0].lower(), words[1:]
        if verb not in ("add", "delete", "change"):
            raise Refused("route print | add DEST mask MASK GATEWAY [metric N] | delete DEST | change …")
        if not rest:
            raise Refused(f"route {verb} needs a destination, like: route {verb} 10.9.0.0 mask 255.255.0.0 10.1.1.1")
        dest = ipv4(rest[0], "destination")
        mask, gw, metric = None, None, None
        it = iter(rest[1:])
        for w in it:
            lw = w.lower()
            try:
                if lw == "mask":
                    mask = next(it)
                elif lw == "metric":
                    metric = int(next(it))
                    if not 1 <= metric <= 9999:
                        raise Refused("A metric is 1 to 9999.")
                elif lw == "if":
                    next(it)  # adapter number: the gateway decides the adapter here
                elif gw is None:
                    gw = ipv4(w, "gateway")
                else:
                    raise Refused(f"Didn't expect {w} there.")
            except (StopIteration, ValueError):
                raise Refused(f"route: '{w}' needs a value after it.")
        if verb == "delete":
            return self.route_delete(dest, mask, gw)
        if not gw:
            raise Refused(f"route {verb} needs a gateway: route {verb} {dest} mask {mask or '255.255.255.0'} GATEWAY")
        plen = plen_of(mask) if mask else 32
        net = ipaddress.IPv4Network(f"{dest}/{plen}", strict=False)
        if str(net.network_address) != dest:
            raise Refused(f"{dest} with mask {mask_of(plen)} has host bits set; the network is {net.network_address}.")
        argv = ["ip", "route", "add" if verb == "add" else "replace", str(net), "via", gw]
        if metric:
            argv += ["metric", str(metric)]
        r = self.host.run(*argv)
        err = r.stderr.strip()
        if r.returncode:
            if "File exists" in err:
                raise Refused("That route already exists (route change replaces it).")
            if "unreachable" in err.lower() or "invalid gateway" in err.lower():
                raise Refused(f"The gateway {gw} isn't on any of this PC's networks: a gateway must be a "
                              "neighbour (see `ipconfig`).")
            raise Refused(f"The route wasn't added: {err}")
        self.p(" OK!" + ("  (kept until the lab is redeployed)" if persistent else ""))

    def route_delete(self, dest: str, mask: str | None, gw: str | None):
        i = self.info()
        hit = []
        for r in i.routes:
            dst = "0.0.0.0/0" if r.get("dst") == "default" else r.get("dst", "")
            net = ipaddress.IPv4Network(dst if "/" in dst else dst + "/32", strict=False)
            if str(net.network_address) != dest:
                continue
            if mask and net.prefixlen != plen_of(mask):
                continue
            if gw and r.get("gateway") != gw:
                continue
            hit.append((r.get("dst"), r.get("dev"), r.get("gateway")))
        if not hit:
            raise Refused(f"No route to {dest}{' mask ' + mask if mask else ''} in the table (see `route print`).")
        for dst, dev, g in hit:
            argv = ["ip", "route", "del", dst or ""]
            if g:
                argv += ["via", g]
            if dev and IFACE_OK.match(dev):
                argv += ["dev", dev]
            self.host.run(*argv)
        self.p(" OK!")

    def route_print(self):
        i = self.info()
        bar = "=" * 75
        out = [bar, "Interface List"]
        for l in i.adapters():
            out.append(f"  {l.get('ifindex', ''):>2}...{dashes(l.get('address', '')).replace('-', ' ')} ......{l['ifname']}")
        out += [bar, "", "IPv4 Route Table", bar, "Active Routes:",
                f"{'Network Destination':>19}{'Netmask':>17}{'Gateway':>17}{'Interface':>17}{'Metric':>8}"]
        src = {l["ifname"]: (i.v4(l)[0]["local"] if i.v4(l) else "") for l in i.adapters()}
        rows = []
        for r in i.routes:
            dst = "0.0.0.0/0" if r.get("dst") == "default" else r.get("dst", "")
            try:
                net = ipaddress.IPv4Network(dst if "/" in dst else dst + "/32", strict=False)
            except ValueError:
                continue
            rows.append((net.prefixlen, f"{str(net.network_address):>19}{str(net.netmask):>17}"
                                        f"{r.get('gateway') or 'On-link':>17}{r.get('prefsrc') or src.get(r.get('dev'), ''):>17}"
                                        f"{r.get('metric', 0):>8}"))
        out += [row for _, row in sorted(rows, key=lambda x: x[0])]
        out += [bar, ""]
        self.p(*out)
        if not any(r.get("dst") == "default" for r in i.routes):
            self.tip("No 0.0.0.0 route (a default gateway): this PC only reaches the networks listed here.")

    # ----- netstat -----
    def c_netstat(self, args):
        flags = "".join(a[1:].lower() for a in args if opt(a))
        if "r" in flags:
            return self.route_print()
        r = self.host.run("ss", "-tuan")
        states = {"ESTAB": "ESTABLISHED", "LISTEN": "LISTENING", "TIME-WAIT": "TIME_WAIT", "SYN-SENT": "SYN_SENT",
                  "SYN-RECV": "SYN_RECEIVED", "CLOSE-WAIT": "CLOSE_WAIT", "FIN-WAIT-1": "FIN_WAIT_1",
                  "FIN-WAIT-2": "FIN_WAIT_2", "LAST-ACK": "LAST_ACK", "CLOSING": "CLOSING", "UNCONN": ""}
        out = ["", "Active Connections", "", f"  {'Proto':<7}{'Local Address':<24}{'Foreign Address':<24}State"]
        for l in r.stdout.splitlines()[1:]:
            p = l.split()
            if len(p) < 6:
                continue
            proto, st, local, peer = p[0].upper(), p[1], p[4], p[5]
            if "a" not in flags and st in ("LISTEN", "UNCONN"):
                continue
            local, peer = local.replace("*:", "0.0.0.0:"), peer.replace("*:*", "*:*")
            out.append(f"  {proto:<7}{local:<24}{peer if proto == 'TCP' else '*:*':<24}{states.get(st, st)}")
        self.p(*out, "")

    # ----- netsh -----
    def c_netsh(self, args):
        w = [a for a in args]
        low = [a.lower() for a in w]
        if len(low) < 3 or low[0] not in ("interface", "int") or low[1] not in ("ip", "ipv4"):
            raise Refused("Supported: netsh interface ip set address | set dns | add dns | show config "
                          "(type help for examples)")
        verb, what = low[2], (low[3] if len(low) > 3 else "")
        rest = w[4:]
        kv, pos = {}, []
        for a in rest:
            if "=" in a:
                k, _, v = a.partition("=")
                kv[k.lower()] = v
            else:
                pos.append(a)
        if verb == "show" and what in ("config", "addresses", "address", "dnsservers", "dns", ""):
            return self.show_ipconfig(full=True)
        name = kv.get("name") or (pos.pop(0) if pos else "")
        if not name:
            raise Refused("Which adapter? e.g. netsh interface ip set address eth1 dhcp")
        if not IFACE_OK.match(name):
            raise Refused(f"{name} isn't an adapter name (see `ipconfig`).")
        i = self.info()
        if name not in [l["ifname"] for l in i.adapters()]:
            raise Refused(f"This PC has no adapter called {name}. It has: "
                          + ", ".join(l["ifname"] for l in i.adapters()))
        source = (kv.get("source") or (pos.pop(0) if pos else "")).lower()
        if verb == "set" and what == "address":
            if source == "dhcp":
                return self.netsh_dhcp(name, i)
            if source != "static":
                raise Refused("set address needs static or dhcp: netsh interface ip set address eth1 static "
                              "10.1.1.20 255.255.255.0 10.1.1.1")
            addr = kv.get("address") or kv.get("addr") or (pos.pop(0) if pos else "")
            mask = kv.get("mask") or (pos.pop(0) if pos else "")
            gw = kv.get("gateway") or (pos.pop(0) if pos else "")
            if not addr or not mask:
                raise Refused("static needs an address and a mask: … static 10.1.1.20 255.255.255.0 [gateway]")
            addr = ipv4(addr)
            if "/" in mask:
                raise Refused("Give the mask dotted, like 255.255.255.0.")
            plen = plen_of(mask)
            if gw and gw.lower() != "none":
                gw = ipv4(gw, "gateway")
                if ipaddress.IPv4Address(gw) not in ipaddress.IPv4Network(f"{addr}/{plen}", strict=False):
                    raise Refused(f"The gateway {gw} isn't in {addr}'s network "
                                  f"({ipaddress.IPv4Network(f'{addr}/{plen}', strict=False)}): it must be a neighbour.")
            else:
                gw = ""
            if name in i.dhcp:
                self.host.run("kill", str(i.dhcp[name]), timeout=5)
                time.sleep(0.3)
            self.host.run("ip", "-4", "addr", "flush", "dev", name)
            r = self.host.run("ip", "addr", "add", f"{addr}/{plen}", "dev", name)
            if r.returncode:
                raise Refused(f"The address wasn't set: {r.stderr.strip()}")
            self.host.run("ip", "route", "del", "default", "dev", name)
            if gw:
                r = self.host.run("ip", "route", "replace", "default", "via", gw, "dev", name)
                if r.returncode:
                    self.p(f"The default gateway wasn't set: {r.stderr.strip()}")
            self.p("Ok." + (" (DHCP is now off for this adapter.)" if name in i.dhcp else ""))
            self.tip("This change lasts until the lab is redeployed.")
            return
        if what in ("dns", "dnsservers", "dnsserver"):
            if verb == "set" and source == "dhcp":
                if name not in i.dhcp:
                    raise Refused(f"DHCP isn't on for {name}, so there's no DHCP DNS server to use.")
                self.host.run("kill", "-USR1", str(i.dhcp[name]), timeout=5)
                self.p("Ok. (The next DHCP answer sets the DNS server.)")
                return
            addr = kv.get("address") or kv.get("addr") or (pos.pop(0) if pos else "")
            if verb == "set" and source != "static":
                if source and not addr:  # `set dns eth1 10.1.1.1` (source left out)
                    addr = source
                elif source:
                    raise Refused("set dns needs static or dhcp: netsh interface ip set dns eth1 static 10.1.1.1")
            if verb == "add" and source and not addr:
                addr = source
            if not addr:
                raise Refused("Which DNS server? e.g. netsh interface ip set dns eth1 static 10.1.1.1")
            if addr.lower() == "none" and verb == "set":
                self.host.sh(': > /etc/resolv.conf')
                self.p("Ok. (No DNS server now.)")
                return
            addr = ipv4(addr, "DNS server address")
            if verb == "set":
                r = self.host.sh('printf "nameserver %s\\n" "$1" > /etc/resolv.conf', addr)
            elif verb == "add":
                r = self.host.sh('printf "nameserver %s\\n" "$1" >> /etc/resolv.conf', addr)
            else:
                raise Refused("Use set dns or add dns.")
            self.p("Ok." if not r.returncode else f"Couldn't change the DNS server: {r.stderr.strip()}")
            return
        raise Refused("Supported: netsh interface ip set address | set dns | add dns | show config")

    def netsh_dhcp(self, name: str, i: Info):
        from .builder import DHCP_CLIENT_CONF
        if name in i.dhcp:
            self.p(f"DHCP is already on for {name}. `ipconfig /renew` asks again.")
            return
        host = i.hostname if NAME_OK.match(i.hostname) else self.name
        self.host.run("ip", "route", "del", "default", "dev", name)
        self.host.sh(START_DHCP, name, host, input=DHCP_CLIENT_CONF, timeout=10)
        self.p(f"Ok. DHCP is on for {name}; asking a DHCP server…")
        self.wait_address([name])


# ---------- the interactive loop ----------

def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    container, name, lab = argv[0], argv[1], (argv[2] if len(argv) > 2 else "")
    if lab and not re.match(r"^[A-Za-z0-9._-]+$", lab):
        lab = ""
    con = Console(Host(container), name, lab)
    try:
        import readline  # line editing and history (↑ ↓), Tab completes commands

        def complete(text, state):
            buf = readline.get_line_buffer()
            if " " not in buf.lstrip():
                opts = [c for c in COMMANDS if c.startswith(text.lower())]
            elif buf.lstrip().lower().startswith("ipconfig"):
                opts = [o for o in ("/all", "/release", "/renew", "/flushdns") if o.startswith(text.lower())]
            else:
                opts = []
            return (opts[state] + " ") if state < len(opts) else None
        readline.set_completer(complete)
        readline.set_completer_delims(" ")
        readline.parse_and_bind("tab: complete")
    except ImportError:
        pass
    con.p(f"{BOLD}PC console: {name}{RESET}",
          "Type help for the commands (ipconfig, ping, tracert, nslookup, arp …). Linux shell: Shift-click the host.",
          "")
    while True:
        try:
            line = input(PROMPT)
        except KeyboardInterrupt:
            print("^C")
            continue
        except EOFError:
            print()
            return 0
        try:
            if not con.run_line(line):
                return 0
        except KeyboardInterrupt:
            print("^C")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
