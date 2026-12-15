"""Cable actions (right-click a cable): unplug / plug back in, delay, packet loss.

netincidentlab does them from outside, through nsenter into each end's network
namespace with its own ip/tc, so lab images need nothing and the devices run
unprivileged as always. Both ends, like a real cable:

  unplug    both interfaces down, so routers notice at once (OSPF reroutes).
            A port going down makes Linux drop its routes and IPv6 addresses;
            FRR puts its own back, but a host's `ip route add` from its start
            commands would be gone for good. So before unplugging we keep IPv6
            addresses (keep_addr_on_down) and save the port's hand-made routes
            (proto boot), and put them back when it's plugged in again.
  delay     a netem qdisc on both ends: N ms each way (a ping's round trip gets 2N).
  loss      the same qdisc: P% of packets dropped each way.

The state shown is what netincidentlab did, never what the kernel says: a fault an
incident injected must not show up on the canvas. Each entry remembers both
ends' container pids; once those change (redeploy, incident start, Docker
restart) the cable is fresh again and the entry is dropped. It's saved in
LABS_DIR/.netincidentlab-cables.json so a netincidentlab restart doesn't forget it.
"""
import asyncio
import json

from . import labs
from .clab import DEMO, run

MAX_DELAY = 2000   # ms each way
FILE_NAME = ".netincidentlab-cables.json"
_lock = asyncio.Lock()


class CableError(Exception):
    pass


def _path():
    return labs.LABS_DIR / FILE_NAME


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    try:
        _path().write_text(json.dumps(data))
    except OSError:
        pass


def forget(lab_id: str) -> None:
    data = _load()
    if data.pop(lab_id, None) is not None:
        _save(data)


def forget_links(lab_id: str, link_ids) -> None:
    """These cables were made again (reconnect): plugged in, at full speed."""
    data = _load()
    mine = data.get(lab_id) or {}
    gone = [k for k in mine if k in {str(i) for i in link_ids}]
    for k in gone:
        del mine[k]
    if gone:
        if mine:
            data[lab_id] = mine
        else:
            data.pop(lab_id, None)
        _save(data)


async def _pids(lab: dict, node_ids) -> dict[str, int]:
    containers = {n["id"]: n["container"] for n in lab["nodes"] if n["id"] in node_ids}
    if not containers or DEMO:
        return {}
    rc, out = await run("docker", "inspect", "-f", "{{.Name}} {{.State.Running}} {{.State.Pid}}", *containers.values())
    by_name = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) == 3 and p[1] == "true" and p[2].isdigit() and int(p[2]):
            by_name[p[0].lstrip("/")] = int(p[2])
    return {nid: by_name[c] for nid, c in containers.items() if c in by_name}


async def state(lab: dict) -> dict:
    """{link id: {"unplugged", "delay", "loss"}} for cables netincidentlab changed."""
    async with _lock:
        data = _load()
        mine = data.get(lab["id"]) or {}
        if not mine:
            return {}
        if not DEMO:
            pids = await _pids(lab, {n for e in mine.values() for n in e.get("pids", {})})
            stale = [k for k, e in mine.items() if any(pids.get(n) != p for n, p in e.get("pids", {}).items())]
            for k in stale:
                del mine[k]
            if stale:
                if mine:
                    data[lab["id"]] = mine
                else:
                    data.pop(lab["id"], None)
                _save(data)
        return {k: {x: e[x] for x in ("unplugged", "delay", "loss")} for k, e in mine.items()}


async def _ns(pid: int, *args: str) -> tuple[int, str]:
    return await run("nsenter", "-t", str(pid), "-n", *args, timeout=10)


async def _down(pid: int, iface: str) -> list[str]:
    """Take a port down; returns the routes to put back when it comes up."""
    await _ns(pid, "sysctl", "-qw", f"net.ipv6.conf.{iface}.keep_addr_on_down=1")
    saved = []
    for fam in ("-4", "-6"):
        rc, out = await _ns(pid, "ip", fam, "-o", "route", "show", "dev", iface, "proto", "boot")
        saved += [f"{fam} {r.strip()}" for r in out.splitlines() if rc == 0 and r.strip()]
    rc, out = await _ns(pid, "ip", "link", "set", iface, "down")
    if rc:
        raise CableError(f"couldn't unplug {iface}: {out.strip()}")
    return saved


async def _up(pid: int, iface: str, saved: list[str]) -> None:
    rc, out = await _ns(pid, "ip", "link", "set", iface, "up")
    if rc:
        raise CableError(f"couldn't plug {iface} back in: {out.strip()}")
    for r in saved:
        fam, _, route = r.partition(" ")
        await _ns(pid, "ip", fam, "route", "replace", *route.split(), "dev", iface, "proto", "boot")


async def _netem(pid: int, iface: str, delay: int, loss: int) -> None:
    if not delay and not loss:
        await _ns(pid, "tc", "qdisc", "del", "dev", iface, "root")  # none there is fine
        return
    args = ["tc", "qdisc", "replace", "dev", iface, "root", "netem"]
    if delay:
        args += ["delay", f"{delay}ms"]
    if loss:
        args += ["loss", f"{loss}%"]
    rc, out = await _ns(pid, *args)
    if rc:
        raise CableError(f"couldn't set delay/loss on {iface}: {out.strip()}")


def _int(v, lo, hi, what) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise CableError(f"{what} must be a whole number")
    if not lo <= n <= hi:
        raise CableError(f"{what} must be {lo} to {hi}")
    return n


async def change(lab: dict, link_id: int, body: dict) -> dict:
    """Apply {"unplugged"?: bool, "delay"?: ms, "loss"?: %} to one cable."""
    link = next((l for l in lab["links"] if l["id"] == link_id), None)
    if not link:
        raise CableError("there's no such cable in this lab")
    await state(lab)  # drop stale entries first
    async with _lock:
        data = _load()
        mine = data.setdefault(lab["id"], {})
        key = str(link_id)
        cur = mine.get(key) or {"unplugged": False, "delay": 0, "loss": 0, "saved": {}}
        want = dict(cur)
        if "unplugged" in body:
            want["unplugged"] = bool(body["unplugged"])
        if "delay" in body:
            want["delay"] = _int(body["delay"], 0, MAX_DELAY, "delay (ms)")
        if "loss" in body:
            want["loss"] = _int(body["loss"], 0, 100, "loss (%)")
        ends = [link["a"], link["b"]]
        if not DEMO:
            pids = await _pids(lab, {e["node"] for e in ends})
            missing = [e["node"] for e in ends if e["node"] not in pids]
            if missing:
                raise CableError(f"{', '.join(missing)} isn't running: deploy the lab first")
            want["pids"] = {e["node"]: pids[e["node"]] for e in ends}
            saved = dict(cur.get("saved") or {})
            for e in ends:
                end = f"{e['node']}:{e['iface']}"
                pid = pids[e["node"]]
                if want["unplugged"] and not cur["unplugged"]:
                    saved[end] = await _down(pid, e["iface"])
                elif cur["unplugged"] and not want["unplugged"]:
                    await _up(pid, e["iface"], saved.pop(end, []))
                if (want["delay"], want["loss"]) != (cur["delay"], cur["loss"]):
                    await _netem(pid, e["iface"], want["delay"], want["loss"])
            want["saved"] = saved
        if want["unplugged"] or want["delay"] or want["loss"]:
            mine[key] = want
        else:
            mine.pop(key, None)
        if not mine:
            data.pop(lab["id"], None)
        _save(data)
    return await state(lab)
