"""Bring a lab's cables back after Docker or the PC restarted.

containerlab's cables are veth pairs it makes at deploy time. Docker restarts
the devices on its own (containerlab sets restart: always), but not their
cables, and it doesn't rerun the topology's `exec` lines either. So after a
restart every device is "running" with no cables, hosts have no address, and
switches, firewalls and DHCP servers haven't loaded their configs.

Reconnecting does what a redeploy would, without replacing the devices:

  1. every cable whose two devices are running but which lost an end gets a
     fresh veth pair (`containerlab tools veth create`, with the cable's MTU)
  2. devices that restarted run all their start commands (`exec`) again, like
     a real device that was power-cycled comes back with its startup config
  3. devices that didn't restart but lost a cable because their neighbour did
     only get that cable's setup back: `ip …` lines (addresses, VLAN
     subinterfaces, routes), DHCP clients restarted, a switch puts the port
     back in its bridge (`switch reapply`). FRR re-applies its own interface
     config, and firewall rules and DHCP servers follow interface names, so
     their (possibly learner-changed) config is left alone.

Start commands run like containerlab runs them: split into words, `docker
exec` with no shell. A background watcher reconnects on its own once the same
cables have been missing for two checks in a row.
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import time
from datetime import datetime, timezone

import yaml

from . import cables, clab, incidents, labs, pcap
from .capture import manager

# {"started": {container id: StartedAt we already handled},
#  "macs": {container id: {iface: MAC}}}: a remade cable gets its old MACs back,
# so DHCP hands out the same address and the neighbours' ARP caches stay right
FILE_NAME = ".netincidentlab-reconnect.json"
MAC_RE = re.compile(r"^\d+: ([^:@\s]+)[@:].*link/ether ([0-9a-f:]{17})")
FRESH = 60       # a container started this long after it was created has restarted
WATCH_EVERY = 15  # seconds between checks


def _path():
    return labs.LABS_DIR / FILE_NAME


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    return {k: data[k] if isinstance(data.get(k), dict) else {} for k in ("started", "macs")}


def _save(data: dict) -> None:
    try:
        _path().write_text(json.dumps(data))
    except OSError:
        pass


def _time(s: str) -> float:
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


async def _inspect(lab: dict) -> dict[str, dict]:
    """{node id: {id, pid, created, started}} for the lab's running containers.
    Only containers deployed from this very topology file: another netincidentlab on
    the same Docker (or plain containerlab) may run a lab with the same name."""
    containers = {n["container"]: n["id"] for n in lab["nodes"]}
    rc, out = await clab.run("docker", "inspect", "-f",
                             "{{.Name}} {{.Id}} {{.State.Running}} {{.State.Pid}} {{.Created}} {{.State.StartedAt}} "
                             '{{index .Config.Labels "clab-topo-file"}}', *containers)
    info = {}
    for line in out.splitlines():
        p = line.split(None, 6)
        if (len(p) == 7 and p[2] == "true" and p[3].isdigit() and int(p[3])
                and p[6].strip() == lab["topology_path"]):
            node = containers.get(p[0].lstrip("/"))
            if node:
                info[node] = {"id": p[1], "pid": int(p[3]), "created": p[4], "started": p[5]}
    return info


async def remember(lab: dict) -> None:
    """Note the lab's containers as they are now (after a deploy or a reconnect):
    a later restart shows up as a different start time."""
    if clab.DEMO:
        return
    info = await _inspect(lab)
    rc, out = await clab.run("docker", "ps", "-aq", "--no-trunc")
    alive = set(out.split()) if rc == 0 else None
    data = _load()
    for k in ("started", "macs"):
        data[k] = {c: v for c, v in data[k].items() if alive is None or c in alive}
    ports = {e["node"]: set() for l in lab["links"] for e in (l["a"], l["b"])}
    for l in lab["links"]:
        for e in (l["a"], l["b"]):
            ports[e["node"]].add(e["iface"])
    for node, i in info.items():
        data["started"][i["id"]] = i["started"]
        if ports.get(node):
            rc, out = await clab.run("nsenter", "-t", str(i["pid"]), "-n", "ip", "-o", "link")
            macs = {m.group(1): m.group(2) for m in map(MAC_RE.match, out.splitlines()) if m}
            if rc == 0:  # keep MACs of ports that are missing right now
                data["macs"][i["id"]] = {**data["macs"].get(i["id"], {}),
                                         **{p: macs[p] for p in ports[node] if p in macs}}
    _save(data)


def _restarted(info: dict[str, dict]) -> set[str]:
    handled = _load()["started"]
    out = set()
    for node, i in info.items():
        if i["id"] in handled:
            if handled[i["id"]] != i["started"]:
                out.add(node)
        elif _time(i["started"]) - _time(i["created"]) > FRESH:  # deployed before we kept notes
            out.add(node)
    return out


def _topology(lab: dict) -> tuple[dict[str, list[str]], dict[frozenset, int]]:
    """Start commands per node, and each cable's MTU, from the topology file itself."""
    topo = yaml.safe_load(open(lab["topology_path"])) or {}
    t = topo.get("topology") or {}
    defaults, kinds = t.get("defaults") or {}, t.get("kinds") or {}
    execs = {}
    for name, n in (t.get("nodes") or {}).items():
        n = n or {}
        kind = n.get("kind") or defaults.get("kind", "linux")
        ex = n.get("exec") or (kinds.get(kind) or {}).get("exec") or defaults.get("exec") or []
        execs[name] = [str(c) for c in ex]
    mtus = {}
    for raw in t.get("links") or []:
        eps = (raw or {}).get("endpoints") or []
        if len(eps) == 2:
            try:
                mtus[frozenset(str(e) for e in eps)] = int(raw.get("mtu") or 9500)
            except (TypeError, ValueError):
                pass
    return execs, mtus


def _argv(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return []


def _cable_lines(lines: list[str], ifaces: set[str]) -> list[list[str]]:
    """What a device that didn't restart needs again after `ifaces` were recreated."""
    out = []
    for cmd in lines:
        argv = _argv(cmd)
        if not argv:
            continue
        if argv[0] == "ip":
            # addresses, VLAN subinterfaces, routes: those of the remade ports,
            # and lines naming no port (a default route went with its port)
            named = {re.sub(r"\.\d+$", "", a) for a in argv if re.match(r"^eth\d+(\.\d+)?$", a)}
            if not named or named & ifaces:
                out.append(argv)
        elif argv[0] == "udhcpc" and "-i" in argv[:-1] and argv[argv.index("-i") + 1] in ifaces:
            iface = argv[argv.index("-i") + 1]
            # the old client was on the interface that's gone: start over
            out.append(["pkill", "-f", f"udhcpc -i {re.escape(iface)}( |$)"])
            out.append(argv)
        elif argv[:2] == ["switch", "boot"]:
            out.append(["switch", "reapply"])  # ports back into the bridge, config kept
    return out


async def _exec(job: dict, node: str, container: str, argvs: list[list[str]]) -> None:
    for argv in argvs:
        rc, out = await clab.run("docker", "exec", container, *argv, timeout=60)
        if rc != 0 and argv[0] != "pkill" and "File exists" not in out:  # (already there: fine)
            msg = out.strip().splitlines()[-1] if out.strip() else f"exit {rc}"
            clab.job_log(job, f"  {node}: {' '.join(argv)}: {msg}")


async def reconnect(job: dict, lab: dict, restarted: set[str] | None = None) -> bool:
    if clab.DEMO:
        clab.job_log(job, "[demo] nothing to reconnect")
        return True
    info = await _inspect(lab)
    execs, mtus = _topology(lab)
    restarted = (_restarted(info) | (restarted or set())) & set(info)
    # give a device that just started a moment to boot (firewall init, FRR…)
    # before its start commands run, as containerlab does
    wait = max((_time(info[n]["started"]) + 5 - time.time() for n in restarted), default=0)
    if wait > 0:
        await asyncio.sleep(min(wait, 10))
    containers = {n["id"]: n["container"] for n in lab["nodes"]}
    macs = _load()["macs"]

    fixed, failed, touched = [], 0, {}
    for l in lab["links"]:
        a, b = l["a"], l["b"]
        if a["node"] not in info or b["node"] not in info:
            continue  # a device is off: its cables come back when it's turned on
        have = {e["node"]: clab._ifaces(info[e["node"]]["pid"]) or set() for e in (a, b)}
        ends = [(e, e["iface"] in have[e["node"]]) for e in (a, b)]
        if all(ok for _, ok in ends):
            continue
        for e, ok in ends:  # half a cable left over: clear it so the pair can be made again
            if ok:
                await clab.run("nsenter", "-t", str(info[e["node"]]["pid"]), "-n", "ip", "link", "del", e["iface"])
        mtu = mtus.get(frozenset((f"{a['node']}:{a['iface']}", f"{b['node']}:{b['iface']}")), 9500)
        rc, out = await clab.run("containerlab", "tools", "veth", "create",
                                 "-a", f"{containers[a['node']]}:{a['iface']}",
                                 "-b", f"{containers[b['node']]}:{b['iface']}", "-m", str(mtu), timeout=60)
        name = f"{a['node']} {a['iface']} ↔ {b['node']} {b['iface']}"
        if rc != 0:
            failed += 1
            clab.job_log(job, f"✗ couldn't reconnect {name}: {out.strip()[-300:]}")
            continue
        fixed.append(l["id"])
        clab.job_log(job, f"✓ cable {name}")
        for e in (a, b):
            touched.setdefault(e["node"], set()).add(e["iface"])
            mac = macs.get(info[e["node"]]["id"], {}).get(e["iface"])
            if mac:
                await clab.run("nsenter", "-t", str(info[e["node"]]["pid"]), "-n",
                               "ip", "link", "set", "dev", e["iface"], "address", mac)

    if restarted:
        clab.job_log(job, f"Restarted, loading their startup config: {', '.join(sorted(restarted))}")
    plans = {}
    for node in sorted(info):
        if node in restarted:
            argvs = [a for a in map(_argv, execs.get(node, [])) if a]
        elif node in touched:
            argvs = _cable_lines(execs.get(node, []), touched[node])
        else:
            continue
        if argvs:
            plans[node] = argvs
    await asyncio.gather(*(_exec(job, n, containers[n], a) for n, a in plans.items()))

    await remember(lab)
    clab.forget_links(lab["id"])
    if fixed or restarted:
        cables.forget_links(lab["id"], fixed)
        await pcap.stop_lab(lab)  # a recording's interfaces are gone; it's saved as it was
        await manager.restart_lab(lab)  # live capture carries on, on the new cables
        if incidents.active.get(lab["id"], {}).get("state") in ("starting", "live"):
            incidents.stop(lab["id"])
            clab.job_log(job, "The incident was ended: devices restarted, which can undo its fault. "
                               "Start it again to retry.")
    clab.job_log(job, f"Reconnected {len(fixed)} cable{'s' * (len(fixed) != 1)}."
                 + (f" {failed} failed (see above): Redeploy fixes it." if failed else ""))
    return not failed


def start(lab: dict, restarted: set[str] | None = None) -> dict:
    """Run a reconnect as the lab's job (RuntimeError if another job runs)."""
    return clab.run_job(lab["id"], "reconnect", lambda job: reconnect(job, lab, restarted))


# ---------- the watcher ----------

async def _check(seen: dict[str, tuple]) -> None:
    rc, out = await clab.run("docker", "ps", "--filter", "label=containerlab",
                             "--format", '{{.Label "clab-topo-file"}}')
    files = set(out.splitlines()) if rc == 0 else set()  # labs running from these topologies
    for item in labs.list_labs() if files else []:
        try:
            lab = labs.get_lab(item["id"])
        except labs.LabNotFound:
            continue
        if lab["topology_path"] not in files:  # not running, or not deployed by us
            seen.pop(lab["id"], None)
            continue
        job = clab.jobs.get(lab["id"])
        if job and job["state"] == "running":
            seen.pop(lab["id"], None)
            continue
        missing = tuple(sorted(await clab.missing_links(lab, await clab.node_states(lab))))
        if not missing:
            seen.pop(lab["id"], None)
        elif seen.get(lab["id"]) == missing:  # the same for two checks in a row: not mid-deploy
            seen.pop(lab["id"], None)
            try:
                start(lab)
            except RuntimeError:
                pass
        else:
            seen[lab["id"]] = missing


async def watch() -> None:
    if clab.DEMO:
        return
    seen: dict[str, tuple] = {}
    while True:
        await asyncio.sleep(WATCH_EVERY)
        try:
            await _check(seen)
        except Exception as e:  # never let the watcher die
            print(f"reconnect watcher: {e!r}", flush=True)
