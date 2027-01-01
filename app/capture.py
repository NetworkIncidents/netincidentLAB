"""Live packet capture on every lab link, streamed to browsers as JSON events.

For each link we run tcpdump on endpoint A's interface *inside that node's
network namespace* (nsenter -n), using our own tcpdump binary — so node images
don't need tcpdump installed. Direction is worked out by comparing the frame's
source MAC to the MACs of the cable's two ends. Between two switches that says
nothing (they pass on frames with the sender's MAC, and use one MAC of their own on
all their ports), so there the kernel tells: one tcpdump for what leaves A, one for
what reaches it.

Every event waits HOLD seconds and then leaves in the order of its timestamps, so a
packet crossing three cables shows up on them in the order it crossed them.

Event: {"link": 0, "from": "r1", "to": "r2", "proto": "ICMP",
        "summary": "10.1.1.10 > 10.3.3.10: ICMP echo request ...", "ts": 1700000000.12,
        "raw": "<base64 of the frame, up to SNAPLEN bytes>"}

tcpdump runs with -xx, so each packet line is followed by hex lines; `raw` lets
the UI ask /api/decode for the headers when someone clicks the packet.
"""
from __future__ import annotations

import asyncio
import base64
import heapq
import os
import random
import re
import time

from .clab import DEMO, container_pid, run

MAX_EVENTS_PER_SEC = int(os.environ.get("OPT_MAX_PPS", "150"))
SNAPLEN = 384  # enough for every header we decode; long payloads are cut
HOLD = 0.25    # seconds; packets reach us later than they happened, but hardly ever this late
HEX_RE = re.compile(r"^\s+0x[0-9a-f]{4}:\s+((?:[0-9a-f]{2,4} ?)+)")

LINE_RE = re.compile(
    r"^(?P<ts>\d+\.\d+)\s+(?P<src>[0-9a-f:]{17})\s+>\s+(?P<dst>[0-9a-f:]{17}),\s+"
    r"(?:ethertype\s+(?P<et>\S+)\s+\([^)]*\)|(?P<other>[^,]*)),\s+length\s+\d+:\s*(?P<sum>.*)$"
)


def classify(ethertype: str | None, summary: str) -> str:
    s = summary
    if ethertype == "ARP" or s.startswith(("ARP", "Request who-has", "Reply ")):
        return "ARP"
    if ethertype is None or ethertype == "LLDP" or s.startswith(("LLC", "STP", "LLDP")):
        return "L2"
    if "OSPF" in s:
        return "OSPF"
    if "ESP(" in s:   # IPsec VPN data, alone or in UDP 4500 ("UDP-encap: ESP(…)")
        return "ESP"
    if "isakmp" in s or re.search(r"\.(500|4500)[:\s]", s):  # the VPN ends negotiating
        return "IKE"
    if "ICMP" in s:
        return "ICMP"
    if re.search(r"\.179[:\s]", s) or " BGP" in s:
        return "BGP"
    if re.search(r"\.(67|68)[:\s]", s) or "BOOTP" in s or "DHCP" in s:
        return "DHCP"
    if re.search(r"\.53[:\s]", s):
        return "DNS"
    if "Flags [" in s:
        return "TCP"
    if "UDP" in s:
        return "UDP"
    if ethertype in (None, "LLDP") or "STP" in s or "LLC" in s:
        return "L2"
    return "OTHER"


# 802.1Q: "… ethertype 802.1Q (0x8100), length 102: vlan 10, p 0, ethertype IPv4 (0x0800), 10.1.1.10 > …"
VLAN_RE = re.compile(r"^vlan (?P<vid>\d+), p \d+, (?:ethertype (?P<et>\S+) \([^)]*\)|(?P<llc>LLC)),?\s*(?P<sum>.*)$")


def parse_line(line: str) -> dict | None:
    m = LINE_RE.match(line.strip())
    if not m:
        return None
    et = m.group("et")
    summary = m.group("sum")
    vlan = None
    v = VLAN_RE.match(summary) if et == "802.1Q" else None
    if v:  # classify the inner frame; keep the tag to show it
        vlan = int(v.group("vid"))
        et = v.group("et")
        summary = ("LLC, " if v.group("llc") else "") + v.group("sum")
    out = {
        "ts": float(m.group("ts")),
        "src": m.group("src"),
        "dst": m.group("dst"),
        "proto": classify(et, summary),
        "summary": summary[:300],
    }
    if vlan is not None:
        out["vlan"] = vlan
    return out


def demo_frame(proto: str) -> bytes:
    """A real-format frame matching the demo summaries, so packet details work in demo mode."""
    import struct
    mac_a, mac_b = bytes.fromhex("aac1ab000001"), bytes.fromhex("aac1ab000002")

    def ip(src, dst, p, payload, ttl=64):
        hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(payload), 0x1c46, 0x4000, ttl, p, 0,
                          bytes(map(int, src.split("."))), bytes(map(int, dst.split("."))))
        return hdr + payload

    if proto == "ARP":
        return (b"\xff" * 6 + mac_a + b"\x08\x06" + bytes.fromhex("0001080006040001") + mac_a
                + bytes([10, 0, 12, 1]) + b"\x00" * 6 + bytes([10, 0, 12, 2]))
    if proto == "OSPF":
        hello = (bytes([255, 255, 255, 0]) + struct.pack("!HBBI", 10, 0x02, 1, 40)
                 + bytes([10, 0, 12, 2]) + bytes([10, 0, 12, 1]) + bytes([2, 2, 2, 2]))
        pkt = struct.pack("!BBH4s4sHH8s", 2, 1, 24 + len(hello), bytes([1, 1, 1, 1]), b"\0" * 4, 0, 0, b"\0" * 8) + hello
        return bytes.fromhex("01005e000005") + mac_a + b"\x08\x00" + ip("10.0.12.1", "224.0.0.5", 89, pkt, ttl=1)
    if proto == "TCP":
        seg = struct.pack("!HHIIBBHHH", 51514, 80, 1, 0, 0x60, 0x02, 64240, 0, 0) + bytes.fromhex("020405b4")
        return mac_b + mac_a + b"\x08\x00" + ip("10.1.1.10", "10.3.3.10", 6, seg)
    icmp = struct.pack("!BBHHH", 8, 0, 0, 7, 1) + bytes(range(16, 72))
    return mac_b + mac_a + b"\x08\x00" + ip("10.1.1.10", "10.3.3.10", 1, icmp)


class LabCapture:
    def __init__(self, lab: dict):
        self.lab = lab
        self.subscribers: set[asyncio.Queue] = set()
        self.procs: list[asyncio.subprocess.Process] = []
        self.tasks: list[asyncio.Task] = []
        self._window = int(time.time())
        self._count = 0
        self.dropped = 0
        self._held: list[tuple[float, int, float, dict]] = []  # a heap: (ts, arrival number, when to let go, event)
        self._arrivals = 0

    def hold(self, ev: dict) -> None:
        """Publish it in a moment, after everything that happened before it.

        `hex` in the event is the list of its hex lines, still growing while it waits."""
        loop = asyncio.get_running_loop()
        # never longer than HOLD, even if the clock was set back, and a late one still gets its hex lines
        wait = min(HOLD, max(0.05, ev["ts"] + HOLD - time.time()))
        self._arrivals += 1
        heapq.heappush(self._held, (ev["ts"], self._arrivals, loop.time() + wait, ev))
        loop.call_later(wait, self._release)

    def _release(self) -> None:
        now = asyncio.get_running_loop().time() + 0.001
        while self._held and self._held[0][2] <= now:
            ev = heapq.heappop(self._held)[3]
            try:
                if hexbuf := ev.pop("hex", None):
                    ev["raw"] = base64.b64encode(bytes.fromhex("".join(hexbuf))).decode()
            except ValueError:
                pass
            self.publish(ev)

    def publish(self, ev: dict) -> None:
        now = int(time.time())
        if now != self._window:
            self._window, self._count = now, 0
        self._count += 1
        if self._count > MAX_EVENTS_PER_SEC:
            self.dropped += 1
            return
        for q in list(self.subscribers):
            if q.qsize() < 2000:
                q.put_nowait(ev)

    async def start(self) -> list[str]:
        """Start tcpdump on each link. Returns a list of warnings."""
        if DEMO:
            self.tasks.append(asyncio.create_task(self._demo()))
            return []
        warnings = []
        containers = {n["id"]: n["container"] for n in self.lab["nodes"]}
        switches = {n["id"] for n in self.lab["nodes"] if n.get("role") == "switch"}

        async def iface_mac(pid, iface) -> str | None:
            rc, out = await run("nsenter", "-t", str(pid), "-n", "ip", "-o", "link", "show", iface)
            m = re.search(r"link/ether ([0-9a-f:]{17})", out)
            return m.group(1) if rc == 0 and m else None

        for link in self.lab["links"]:
            a, b = link["a"], link["b"]
            pid = await container_pid(containers[a["node"]])
            if not pid:
                warnings.append(f"{a['node']} not running; link {a['node']}-{b['node']} not captured")
                continue
            mac_a = await iface_mac(pid, a["iface"])
            if not mac_a:
                warnings.append(f"{a['node']}:{a['iface']} not found")
                continue
            pid_b = await container_pid(containers[b["node"]])
            mac_b = await iface_mac(pid_b, b["iface"]) if pid_b else None
            for way in ("out", "in") if {a["node"], b["node"]} <= switches else (None,):
                proc = await asyncio.create_subprocess_exec(
                    "nsenter", "-t", str(pid), "-n",
                    "tcpdump", "-i", a["iface"], *(("-Q", way) if way else ()), "--immediate-mode",
                    "-l", "-nn", "-e", "-tt", "-U", "-xx", "-s", str(SNAPLEN),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                self.procs.append(proc)
                self.tasks.append(asyncio.create_task(self._reader(proc, link, mac_a, mac_b, way)))
        return warnings

    async def _reader(self, proc, link: dict, mac_a: str, mac_b: str | None, way: str | None = None) -> None:
        """Read one tcpdump. `way`: it only sees frames going "out" of or "in" to the cable's A end."""
        a, b = link["a"]["node"], link["b"]["node"]
        roles = {n["id"]: n.get("role") for n in self.lab["nodes"]}
        assert proc.stdout

        def direction(src: str, dst: str):
            """(from, to, src MAC is the sender's own, dst MAC is the receiver's own)."""
            if way == "out":
                return a, b, src == mac_a, dst == mac_b
            if way == "in":
                return b, a, src == mac_b, dst == mac_a
            if src == mac_a:
                return a, b, True, dst == mac_b
            if src == mac_b:
                return b, a, True, dst == mac_a
            # Neither end's MAC: a switch passed it on (flooded or forwarded), so it
            # comes from the switch side of the cable.
            if roles.get(a) == "switch" and roles.get(b) != "switch":
                return a, b, False, dst == mac_b
            return b, a, False, dst == mac_a

        hexbuf: list[str] = []
        while raw := await proc.stdout.readline():
            line = raw.decode(errors="replace")
            if h := HEX_RE.match(line):  # more of the packet whose line came last
                hexbuf.append(h.group(1).replace(" ", ""))
                continue
            hexbuf = []
            if not (p := parse_line(line)):
                continue
            frm, to, src_own, dst_own = direction(p["src"], p["dst"])
            ev = {"link": link["id"], "from": frm, "to": to,
                  "proto": p["proto"], "summary": p["summary"], "ts": p["ts"], "hex": hexbuf}
            if "vlan" in p:
                ev["vlan"] = p["vlan"]
            # whose MACs these are, for the packet details' labels
            if src_own:
                ev["src_own"] = True
            if dst_own:
                ev["dst_own"] = True
            self.hold(ev)

    async def _demo(self) -> None:
        """Synthetic traffic so the UI can be built/tested without containerlab."""
        links = self.lab["links"]
        if not links:
            return
        while True:
            link = random.choice(links)
            a, b = link["a"]["node"], link["b"]["node"]
            if random.random() < 0.5:
                a, b = b, a
            proto = random.choices(["ICMP", "OSPF", "ARP", "TCP"], [5, 2, 1, 1])[0]
            summary = {
                "ICMP": "10.1.1.10 > 10.3.3.10: ICMP echo request, id 7, seq 1, length 64",
                "OSPF": "10.0.12.1 > 224.0.0.5: OSPFv2, Hello, length 48",
                "ARP": "Request who-has 10.0.12.2 tell 10.0.12.1, length 28",
                "TCP": "10.1.1.10.51514 > 10.3.3.10.80: Flags [S], seq 1, win 64240",
            }[proto]
            self.publish({"link": link["id"], "from": a, "to": b,
                          "proto": proto, "summary": f"[demo] {summary}", "ts": time.time(),
                          "raw": base64.b64encode(demo_frame(proto)).decode()})
            await asyncio.sleep(random.uniform(0.15, 0.6))

    async def stop(self) -> None:
        for p in self.procs:
            if p.returncode is None:
                p.kill()
        for t in self.tasks:
            t.cancel()
        self.procs.clear()
        self.tasks.clear()


class CaptureManager:
    def __init__(self):
        self.captures: dict[str, LabCapture] = {}
        self.lock = asyncio.Lock()

    async def subscribe(self, lab: dict) -> tuple[LabCapture, asyncio.Queue, list[str]]:
        async with self.lock:
            cap = self.captures.get(lab["id"])
            warnings: list[str] = []
            if not cap:
                cap = LabCapture(lab)
                warnings = await cap.start()
                self.captures[lab["id"]] = cap
            q: asyncio.Queue = asyncio.Queue()
            cap.subscribers.add(q)
            return cap, q, warnings

    async def unsubscribe(self, lab_id: str, q: asyncio.Queue) -> None:
        async with self.lock:
            cap = self.captures.get(lab_id)
            if not cap:
                return
            cap.subscribers.discard(q)
            if not cap.subscribers:
                await cap.stop()
                del self.captures[lab_id]

    async def restart_lab(self, lab: dict) -> None:
        """The lab's cables were made again: capture on the new ones, same viewers."""
        async with self.lock:
            cap = self.captures.get(lab["id"])
            if cap:
                await cap.stop()
                cap.lab = lab
                for w in await cap.start():
                    for q in list(cap.subscribers):
                        q.put_nowait({"warning": w})

    async def stop_lab(self, lab_id: str) -> None:
        async with self.lock:
            cap = self.captures.pop(lab_id, None)
            if cap:
                await cap.stop()


manager = CaptureManager()
