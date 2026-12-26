"""Thin async wrapper around the containerlab and docker CLIs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import traceback
from pathlib import Path

from . import labs, trouble

DEMO = os.environ.get("OPT_DEMO") == "1"

# lab_id -> job dict. One deploy/destroy at a time per lab.
jobs: dict[str, dict] = {}


async def run(*args: str, timeout: float = 30) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        return 127, f"{args[0]}: not found"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "timeout"
    return proc.returncode, out.decode(errors="replace")


def job_log(job: dict, text: str) -> None:
    job["log"] += text if text.endswith("\n") else text + "\n"
    if len(job["log"]) > 200_000:  # keep the tail
        job["log"] = job["log"][-100_000:]


def run_job(lab_id: str, action: str, work) -> dict:
    """Run `await work(job)` in the background as this lab's single active job.
    `work` returns True on success. Its log lands in job["log"]."""
    cur = jobs.get(lab_id)
    if cur and cur["state"] == "running":
        raise RuntimeError(f"a {cur['action']} is already running for this lab")
    job = {"action": action, "state": "running", "log": "", "started": time.time()}
    jobs[lab_id] = job

    async def runner():
        try:
            ok = await work(job)
        except Exception as e:  # say so in the log; the details are for the server log
            traceback.print_exc()
            job_log(job, f"unexpected error inside the app: {type(e).__name__}: {e}")
            ok = False
        if not ok:  # what the UI shows: {"title", "fix"} in plain words
            job["problem"] = trouble.explain(action, job["log"])
        job["state"] = "done" if ok else "failed"

    asyncio.create_task(runner())
    return job


async def _stream(job: dict, *args: str) -> bool:
    """Run a command, streaming its output into the job log."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        job_log(job, f"{args[0]} not found in PATH")
        return False
    assert proc.stdout
    async for line in proc.stdout:
        job_log(job, line.decode(errors="replace"))
    return await proc.wait() == 0


# Our own node images (images/<name>/Dockerfile), tagged netincidentlab/<name>:<tag>.
# They are built on the Docker host the first time a lab needs them, and rebuilt
# whenever their source folder changes, so users never pull or build by hand.
IMAGES_DIR = Path(__file__).resolve().parent.parent / "images"
IMAGE_PREFIX = "netincidentlab/"
SRC_LABEL = "netincidentlab.src-hash"


def _src_hash(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(d.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(d).as_posix().encode() + b"\0")
            h.update(p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()[:16]


async def ensure_images(job: dict, lab_id: str) -> bool:
    try:
        nodes = labs.get_lab(lab_id)["nodes"]
    except labs.LabNotFound:
        return True  # containerlab will report the real problem
    for image in sorted({n["image"] for n in nodes if n["image"].startswith(IMAGE_PREFIX)}):
        name = image[len(IMAGE_PREFIX):].split(":", 1)[0]
        src = IMAGES_DIR / name
        if not labs.LAB_ID_RE.match(name) or not (src / "Dockerfile").is_file():
            continue  # not one of ours; let containerlab try to pull it
        want = _src_hash(src)
        rc, have = await run("docker", "image", "inspect", image,
                             "--format", "{{index .Config.Labels \"%s\"}}" % SRC_LABEL)
        if rc == 0 and have.strip() == want:
            continue
        job_log(job, f"Building the {image} image"
                     f"{' (first time only, about a minute)' if rc else ' (it was updated)'}…")
        if not await _stream(job, "docker", "build", "--progress=plain",
                             "--label", f"{SRC_LABEL}={want}", "-t", image, str(src)):
            job_log(job, f"building {image} failed (see above)")
            return False
    return True


LAB_NETWORK = "clab"  # containerlab's own Docker network (only an Internet device is on it)


async def ensure_network() -> None:
    """Docker before version 29 doesn't tell the gateway it picked for a network.
    containerlab then looks at the bridge itself, which it can't see from this container (only under
    host networking), and no lab deploys. So on those, create the network here with the gateway spelled out."""
    rc, out = await run("docker", "network", "inspect", LAB_NETWORK, "--format", "{{json .}}")
    if rc == 0:
        try:
            net = json.loads(out)
        except ValueError:
            return
        if (any(c.get("Gateway") for c in (net.get("IPAM") or {}).get("Config") or []) or net.get("Containers")
                or Path(f"/sys/class/net/br-{net['Id'][:12]}").exists()):
            return
        await run("docker", "network", "rm", LAB_NETWORK)
    else:
        rc, version = await run("docker", "version", "--format", "{{.Server.Version}}")
        major = version.split(".")[0]
        if rc != 0 or not major.isdigit() or int(major) >= 29:
            return  # containerlab makes it itself
    await run("docker", "network", "create", "--subnet", "172.20.20.0/24", "--gateway", "172.20.20.1",
              LAB_NETWORK)


async def containerlab(job: dict, lab_id: str, action: str, topology_path: str) -> bool:
    """Run `containerlab deploy|destroy`, streaming output into the job log."""
    extra = {"deploy": ["--reconfigure"], "destroy": ["--cleanup"]}[action]
    if DEMO:
        for line in (f"[demo] containerlab {action} -t {topology_path}", "[demo] done"):
            job_log(job, line)
            await asyncio.sleep(1)
        _demo_state[lab_id] = action == "deploy"
        return True
    if action == "deploy" and not await ensure_images(job, lab_id):
        return False
    if action == "deploy":
        await ensure_network()
    ok = await _stream(job, "containerlab", action, "-t", topology_path, *extra)
    if ok and action == "deploy":
        from . import reconnect  # (it imports this module)
        try:
            await reconnect.remember(labs.get_lab(lab_id))  # so a later restart is noticed
        except labs.LabNotFound:
            pass
    return ok


def start_job(lab_id: str, action: str, topology_path: str) -> dict:
    return run_job(lab_id, action, lambda job: containerlab(job, lab_id, action, topology_path))


async def exec_node(container: str, cmd: str, timeout: float = 20) -> tuple[int, str]:
    """Run a shell command inside a lab node."""
    return await run("docker", "exec", container, "sh", "-c", cmd, timeout=timeout)


def cabled(lab: dict, node: str) -> bool:
    """Does this node have cables of its own? Stopping such a container deletes
    its veths, and `docker start` doesn't bring them back (app/reconnect.py does)."""
    return any(node in (l["a"]["node"], l["b"]["node"]) for l in lab["links"])


async def power(lab: dict, node: str, on: bool) -> tuple[int, str]:
    """Start or stop one device's container (the "power button")."""
    container = next(n["container"] for n in lab["nodes"] if n["id"] == node)
    if DEMO:
        return 0, ""
    return await run("docker", "start" if on else "stop", *([] if on else ["-t", "3"]), container, timeout=30)


_demo_state: dict[str, bool] = {}


async def node_states(lab: dict) -> dict[str, str]:
    """Return {node_name: docker_state} for the lab's containers."""
    if DEMO:
        up = _demo_state.get(lab["id"], False)
        return {n["id"]: "running" for n in lab["nodes"]} if up else {}
    rc, out = await run(
        "docker", "ps", "-a",
        "--filter", f"label=containerlab={lab['name']}",
        "--format", '{{.Label "clab-node-name"}}\t{{.State}}',
    )
    if rc != 0:
        return {}
    states = {}
    for line in out.splitlines():
        if "\t" in line:
            name, st = line.split("\t", 1)
            states[name] = st.strip()
    return states


# ---------- cables that went missing ----------
# containerlab's links are veth pairs it creates at deploy time. Docker restarts
# containers on its own (after a reboot or a Docker Desktop restart), but not
# their links: the devices come back "running" with no cables. We spot that by
# reading each running node's interfaces from /proc (we share the host's PID
# namespace), which is cheap enough to do on every status poll. app/reconnect.py
# puts them back.

_missing_cache: dict[str, tuple[float, list[str]]] = {}
MISSING_TTL = 5.0


def forget_links(lab_id: str) -> None:
    """Call when a lab is (re)deployed or destroyed."""
    _missing_cache.pop(lab_id, None)


def _ifaces(pid: int) -> set[str] | None:
    try:
        with open(f"/proc/{pid}/net/dev") as f:
            return {line.split(":", 1)[0].strip() for line in f.readlines()[2:] if ":" in line}
    except OSError:
        return None


async def missing_links(lab: dict, states: dict[str, str]) -> list[str]:
    """`node:iface` ends of the lab's cables that don't exist on running nodes."""
    if DEMO or not lab["links"]:
        return []
    hit = _missing_cache.get(lab["id"])
    if hit and time.time() - hit[0] < MISSING_TTL:
        return hit[1]
    running = {n["id"]: n["container"] for n in lab["nodes"] if states.get(n["id"]) == "running"}
    if not running:
        return []
    rc, out = await run("docker", "inspect", "-f", "{{.Name}} {{.State.Pid}}", *running.values())
    pids = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit() and int(parts[1]):
            pids[parts[0].lstrip("/")] = int(parts[1])
    seen: dict[str, set[str] | None] = {}
    missing = []
    for l in lab["links"]:
        if l["a"]["node"] not in running or l["b"]["node"] not in running:
            continue  # a device is off: of course its cables are down
        for e in (l["a"], l["b"]):
            c = running.get(e["node"])
            if not c or c not in pids:
                continue
            if c not in seen:
                seen[c] = _ifaces(pids[c])
            if seen[c] is not None and e["iface"] not in seen[c]:
                missing.append(f"{e['node']}:{e['iface']}")
    _missing_cache[lab["id"]] = (time.time(), missing)
    return missing


async def container_pid(container: str) -> int | None:
    rc, out = await run("docker", "inspect", "-f", "{{.State.Pid}}", container)
    if rc != 0:
        return None
    try:
        pid = int(out.strip())
    except ValueError:
        return None
    return pid or None


async def running_labs(except_for: str = "") -> list[str]:
    """Names of the labs with running devices (any lab on this Docker, not only ours)."""
    if DEMO:
        return []
    rc, out = await run("docker", "ps", "--filter", "label=containerlab", "--format", '{{.Label "containerlab"}}')
    return sorted({l.strip() for l in out.splitlines() if l.strip()} - {except_for}) if rc == 0 else []
