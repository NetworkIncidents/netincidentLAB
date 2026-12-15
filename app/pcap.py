"""Record one device's traffic to a pcapng file for Wireshark.

Start runs one tcpdump per interface of the node (inside its network
namespace, like capture.py), each writing a classic pcap. Stop ends them and
merges the files into a single pcapng with one interface entry per port, so
Wireshark shows real Ethernet frames *and* which interface each packet used
(Frame → Interface name, e.g. "eth1", described as "r1 eth1 → r2").

A recording stops by itself after MAX_SECONDS or MAX_PACKETS per interface.
"""
from __future__ import annotations

import asyncio
import struct
import tempfile
import time
from pathlib import Path

from .clab import DEMO, container_pid, run

MAX_SECONDS = 600
MAX_PACKETS = 200_000           # per interface
DIR = Path(tempfile.gettempdir()) / "netincidentlab-pcap"

# (lab id, node id) -> recording
recordings: dict[tuple[str, str], dict] = {}
# (lab id, node id) -> finished file, kept until the next recording of that node
finished: dict[tuple[str, str], Path] = {}


class PcapError(Exception):
    pass


def _ports(lab: dict, node: str) -> list[tuple[str, str]]:
    """[(iface, peer node)] for every link of this node."""
    out = []
    for l in lab["links"]:
        if l["a"]["node"] == node:
            out.append((l["a"]["iface"], l["b"]["node"]))
        elif l["b"]["node"] == node:
            out.append((l["b"]["iface"], l["a"]["node"]))
    return sorted(out)


def _node(lab: dict, node: str) -> dict:
    n = next((x for x in lab["nodes"] if x["id"] == node), None)
    if not n:  # only nodes defined in the topology
        raise PcapError("unknown node")
    return n


def status(lab_id: str) -> dict:
    """{node: seconds recording} for the UI."""
    now = time.time()
    return {node: round(now - r["started"]) for (lid, node), r in recordings.items() if lid == lab_id}


async def start(lab: dict, node: str) -> dict:
    n = _node(lab, node)
    key = (lab["id"], node)
    if key in recordings:
        return {"recording": True}
    ports = _ports(lab, node)
    if not ports:
        raise PcapError(f"{node} has no links to record")
    DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rec = {"started": time.time(), "stamp": stamp, "ports": [], "procs": []}
    if not DEMO:
        pid = await container_pid(n["container"])
        if not pid:
            raise PcapError(f"{node} isn't running. Deploy the lab first.")
        for iface, peer in ports:
            path = DIR / f"{lab['id']}-{node}-{iface}.pcap"
            path.unlink(missing_ok=True)
            proc = await asyncio.create_subprocess_exec(
                "nsenter", "-t", str(pid), "-n",
                "tcpdump", "-i", iface, "-U", "-s", "0", "-c", str(MAX_PACKETS), "-w", str(path),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            rec["procs"].append(proc)
            rec["ports"].append((iface, peer, path))
    else:
        rec["ports"] = [(iface, peer, None) for iface, peer in ports]
    rec["timer"] = asyncio.get_running_loop().call_later(MAX_SECONDS, _expire, key)
    recordings[key] = rec
    return {"recording": True}


def _expire(key) -> None:
    rec = recordings.get(key)
    if rec:
        for p in rec["procs"]:
            if p.returncode is None:
                p.terminate()


async def stop(lab: dict, node: str) -> Path:
    _node(lab, node)
    key = (lab["id"], node)
    rec = recordings.pop(key, None)
    if not rec:
        raise PcapError(f"{node} isn't being recorded")
    rec["timer"].cancel()
    for p in rec["procs"]:
        if p.returncode is None:
            p.terminate()  # tcpdump flushes its file on SIGTERM
    for p in rec["procs"]:
        try:
            await asyncio.wait_for(p.wait(), 5)
        except asyncio.TimeoutError:
            p.kill()
    out = DIR / f"{lab['id']}-{node}-{rec['stamp']}.pcapng"
    old = finished.pop(key, None)
    if old:
        old.unlink(missing_ok=True)
    ifaces = []
    for iface, peer, path in rec["ports"]:
        if DEMO:
            pkts, linktype = _demo_packets(rec["started"]), 1
        else:
            pkts, linktype = _read_pcap(path)
            path.unlink(missing_ok=True)
        ifaces.append({"name": iface, "desc": f"{node} {iface} → {peer}", "linktype": linktype, "pkts": pkts})
    out.write_bytes(_pcapng(ifaces, f"Network Incidents Lab: {lab['id']} {node}"))
    finished[key] = out
    return out


def download_path(lab: dict, node: str) -> Path:
    _node(lab, node)
    p = finished.get((lab["id"], node))
    if not p or not p.exists():
        raise PcapError("nothing recorded yet")
    return p


async def stop_lab(lab: dict) -> None:
    """Lab going away (destroy/redeploy): finish its recordings so nothing is lost."""
    for (lid, node) in [k for k in recordings if k[0] == lab["id"]]:
        try:
            await stop(lab, node)
        except PcapError:
            pass


# ---------- file formats ----------

def _read_pcap(path: Path) -> tuple[list[tuple[int, bytes, int]], int]:
    """Classic pcap -> ([(timestamp in µs, data, original length)], linktype)."""
    try:
        b = path.read_bytes()
    except OSError:
        return [], 1
    if len(b) < 24:
        return [], 1
    magic = b[:4]
    order = {b"\xd4\xc3\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">",
             b"\x4d\x3c\xb2\xa1": "<", b"\xa1\xb2\x3c\x4d": ">"}.get(magic)
    if not order:
        return [], 1
    nanos = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    linktype = struct.unpack(order + "I", b[20:24])[0]
    pkts, i = [], 24
    while i + 16 <= len(b):
        sec, frac, incl, orig = struct.unpack(order + "IIII", b[i:i + 16])
        data = b[i + 16:i + 16 + incl]
        if len(data) < incl:  # cut short when tcpdump was stopped
            break
        pkts.append((sec * 1_000_000 + (frac // 1000 if nanos else frac), data, orig))
        i += 16 + incl
    return pkts, linktype


def _opt(code: int, val: bytes) -> bytes:
    return struct.pack("<HH", code, len(val)) + val + b"\0" * (-len(val) % 4)


def _block(btype: int, body: bytes) -> bytes:
    n = 12 + len(body)
    return struct.pack("<II", btype, n) + body + struct.pack("<I", n)


def _pcapng(ifaces: list[dict], comment: str) -> bytes:
    end = struct.pack("<HH", 0, 0)
    out = [_block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1)
                  + _opt(1, comment.encode()) + _opt(4, b"netincidentlab") + end)]
    merged = []
    for idx, f in enumerate(ifaces):
        out.append(_block(1, struct.pack("<HHI", f["linktype"], 0, 0)
                          + _opt(2, f["name"].encode()) + _opt(3, f["desc"].encode()) + end))
        merged += [(ts, idx, data, orig) for ts, data, orig in f["pkts"]]
    merged.sort(key=lambda p: (p[0], p[1]))  # one timeline across interfaces
    for ts, idx, data, orig in merged:
        out.append(_block(6, struct.pack("<IIIII", idx, ts >> 32, ts & 0xFFFFFFFF, len(data), orig)
                          + data + b"\0" * (-len(data) % 4)))
    return b"".join(out)


def _demo_packets(t0: float) -> list[tuple[int, bytes, int]]:
    """A few real ICMP echo frames so demo mode downloads a file Wireshark opens."""
    def csum(b: bytes) -> int:
        if len(b) % 2:
            b += b"\0"
        s = sum(struct.unpack(f"!{len(b) // 2}H", b))
        s = (s >> 16) + (s & 0xFFFF)
        return ~(s + (s >> 16)) & 0xFFFF

    def frame(src, dst, typ, seq):
        icmp = struct.pack("!BBHHH", typ, 0, 0, 7, seq) + bytes(range(48))
        icmp = icmp[:2] + struct.pack("!H", csum(icmp)) + icmp[4:]
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(icmp), seq, 0, 64, 1, 0,
                         bytes(map(int, src.split("."))), bytes(map(int, dst.split("."))))
        ip = ip[:10] + struct.pack("!H", csum(ip)) + ip[12:]
        eth = bytes.fromhex("aac1ab000002" "aac1ab000001") + b"\x08\x00"
        f = eth + ip + icmp
        return f

    pkts = []
    base = int(t0 * 1_000_000)
    for seq in range(1, 6):
        t = base + seq * 1_000_000
        pkts.append((t, frame("10.1.1.10", "10.3.3.10", 8, seq), 0))
        pkts.append((t + 900, frame("10.3.3.10", "10.1.1.10", 0, seq), 0))
    return [(t, d, len(d)) for t, d, _ in pkts]
