"""Incident engine: break a lab on purpose, then verify the learner fixed it.

An incident is a YAML file in labs/<lab>/incidents/<id>.yml:

  title, difficulty (1-5), ticket   what the learner sees
  inject:  [{node, cmd, timeout?}]  hidden fault commands, run after the lab is healthy,
                                    one at a time, each waited for; a failing one is
                                    retried (up to 10x), so keep them safe to repeat
  check:   [{node, cmd, name?, expect?, expect_not?, timeout?}]
                                    all must pass: exit 0, output matches `expect`
                                    regex and doesn't match `expect_not`
           or {node, action: stop|start}: power a device off/on. Only for
                                    devices with no cables of their own (e.g. one
                                    sharing another's network-mode: container:);
                                    the learner turns it back on from its menu
  settle:  seconds to wait after the last inject (default 3)
  Each cmd runs as `docker exec <node> sh -c CMD`, timeout 20 s unless the step
  sets `timeout` (max 120). Background daemons survive the exec:
  `nohup prog >/dev/null 2>&1 &`. Careful with `pkill -f NAME` in the same cmd:
  it matches its own `sh -c "... NAME ..."` and kills the step (keep NAME out of
  the line, e.g. `p=r53; pkill -f "$p.py"; nohup python3 /opt/lab/$p.py ...`).
  hints:   [str]                    revealed one at a time
  explain: str                      shown on solve / give up

The lab's lab.yml may define `ready:` checks (same shape as `check:`). Faults
are injected only once those pass, so the network is "working, then breaks".
After injecting, the incident goes live only once its own `check:` fails (the
fault is visible), up to `break_timeout` seconds (default 120).
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import yaml

from . import clab, labs

READY_TIMEOUT = 180  # seconds to wait for the lab to converge before injecting
BREAK_TIMEOUT = 120  # seconds to wait for an injected fault to become visible

ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# lab_id -> active incident state (one at a time per lab)
active: dict[str, dict] = {}


class IncidentError(Exception):
    pass


# ---------- loading ----------

def _dir(lab: dict) -> Path:
    return Path(lab["topology_path"]).parent / "incidents"


def load(lab: dict, incident_id: str) -> dict:
    if not ID_RE.match(incident_id):
        raise IncidentError("bad incident id")
    p = _dir(lab) / f"{incident_id}.yml"
    if not p.exists():
        raise IncidentError("incident not found")
    inc = yaml.safe_load(p.read_text()) or {}
    inc["id"] = incident_id
    return inc


def list_for(lab: dict) -> list[dict]:
    d = _dir(lab)
    out = []
    if d.is_dir():
        for p in sorted(d.glob("*.yml")):
            try:
                inc = yaml.safe_load(p.read_text()) or {}
                inc.get("title")
            except (yaml.YAMLError, AttributeError, OSError) as e:
                print(f"[incident] skipped {p}: {e}")
                continue
            out.append({
                "id": p.stem,
                "title": inc.get("title", p.stem),
                "difficulty": inc.get("difficulty", 1),
                "summary": inc.get("summary", ""),
            })
    out.sort(key=lambda x: (x["difficulty"], x["title"]))
    return out


def _lab_ready_checks(lab: dict) -> list[dict]:
    p = Path(lab["topology_path"]).parent / "lab.yml"
    meta = yaml.safe_load(p.read_text()) if p.exists() else {}
    return (meta or {}).get("ready", []) or []


# ---------- running commands ----------

def _container(lab: dict, node: str) -> str:
    for n in lab["nodes"]:
        if n["id"] == node:
            return n["container"]
    raise IncidentError(f"incident refers to unknown node {node!r}")


def _demo_marker(lab: dict) -> Path:
    return Path(f"/tmp/opt-demo-fixed-{lab['id']}")


async def _exec(lab: dict, node: str, cmd: str, purpose: str, timeout: float = 20) -> tuple[int, str]:
    if clab.DEMO:
        # Demo: the "fault" is a missing marker file; `touch` it in a console to fix.
        marker = _demo_marker(lab)
        if purpose == "inject":
            marker.unlink(missing_ok=True)
            return 0, ""
        if purpose == "check":
            return (0, "ok") if marker.exists() else (1, "not fixed")
        return 0, ""
    return await clab.exec_node(_container(lab, node), cmd, timeout=timeout)


def _timeout(step: dict) -> float:
    """A step's own `timeout` (seconds), for commands that sleep; 20 s default, 120 s max."""
    try:
        return min(max(float(step.get("timeout", 20)), 1), 120)
    except (TypeError, ValueError):
        return 20


async def run_check(lab: dict, c: dict, purpose: str = "check") -> dict:
    if clab.DEMO and purpose == "ready":
        return {"name": c.get("name") or c["node"], "ok": True}
    rc, out = await _exec(lab, c["node"], c["cmd"], purpose, _timeout(c))
    ok = rc == 0
    if clab.DEMO:  # demo output is fake; only the marker file matters
        return {"name": c.get("name") or f"{c['node']}: {c['cmd']}", "ok": ok}
    if ok and c.get("expect") and not re.search(c["expect"], out, re.S | re.M):
        ok = False
    if ok and c.get("expect_not") and re.search(c["expect_not"], out, re.S | re.M):
        ok = False
    return {"name": c.get("name") or f"{c['node']}: {c['cmd']}", "ok": ok}


async def _wait_ready(job: dict, lab: dict) -> bool:
    checks = _lab_ready_checks(lab)
    if not checks:
        await asyncio.sleep(5)
        return True
    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        results = [await run_check(lab, c, "ready") for c in checks]
        if all(r["ok"] for r in results):
            return True
        waiting = ", ".join(r["name"] for r in results if not r["ok"])
        clab.job_log(job, f"waiting for the network to converge… ({waiting})")
        await asyncio.sleep(5)
    clab.job_log(job, "lab never became healthy — check the lab itself before adding faults")
    return False


async def _wait_broken(job: dict, lab: dict, inc: dict) -> bool:
    """Wait until the incident's own check fails, i.e. the fault is really visible.

    Some faults only bite after a protocol timer (e.g. an OSPF dead interval of
    40 s). Going live before then would let an immediate "Check my fix" pass
    without the learner doing anything."""
    checks = inc.get("check", [])
    if not checks:
        return True
    deadline = time.time() + inc.get("break_timeout", BREAK_TIMEOUT)
    while time.time() < deadline:
        results = [await run_check(lab, c) for c in checks]
        if not all(r["ok"] for r in results):
            return True
        clab.job_log(job, "waiting for the incident to unfold…")
        await asyncio.sleep(5)
    clab.job_log(job, "the fault never took effect — this incident needs fixing, not you")
    print(f"[incident] {inc['id']}: checks still pass {inc.get('break_timeout', BREAK_TIMEOUT)}s after inject")
    return False


# ---------- learning shell: nudges, not answers, while an incident runs ----------

INCIDENT_MARKER = "/run/netincidentlab/incident-live"
_bg: set[asyncio.Task] = set()


async def _incident_mode(lab: dict, on: bool) -> None:
    """Our router images give live troubleshooting tips in their consoles.
    While an incident runs, this marker makes them point where to look
    instead of naming the fault (images/frr-router/learn/diagnose.py).
    The PC console (app/pcconsole.py) runs here, in netincidentlab, so it gets a marker here."""
    local = Path(f"/run/netincidentlab/incident-live-{lab['id']}")
    try:
        if on:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.touch()
        else:
            local.unlink(missing_ok=True)
    except OSError:
        pass
    if clab.DEMO:
        return
    cmd = f"mkdir -p /run/netincidentlab && touch {INCIDENT_MARKER}" if on else f"rm -f {INCIDENT_MARKER}"
    for n in lab["nodes"]:
        if n["image"].startswith(clab.IMAGE_PREFIX):
            await clab.exec_node(n["container"], cmd, timeout=10)


def _incident_mode_soon(lab: dict, on: bool) -> None:
    task = asyncio.get_running_loop().create_task(_incident_mode(lab, on))
    _bg.add(task)
    task.add_done_callback(_bg.discard)


# ---------- lifecycle ----------

def public_state(lab_id: str) -> dict | None:
    """What the learner may see. Never includes inject/check commands."""
    st = active.get(lab_id)
    if not st:
        return None
    inc = st["incident"]
    out = {
        "id": inc["id"],
        "title": inc.get("title", inc["id"]),
        "difficulty": inc.get("difficulty", 1),
        "ticket": inc.get("ticket", ""),
        "state": st["state"],            # starting | live | solved | revealed | failed
        "live_at": st.get("live_at"),
        "solved_at": st.get("solved_at"),
        "hints": inc.get("hints", [])[: st["hints_shown"]],
        "hints_total": len(inc.get("hints", [])),
        "attempts": st["attempts"],
        "last_check": st.get("last_check"),
    }
    if st["state"] in ("solved", "revealed"):
        out["explain"] = inc.get("explain", "")
    return out


def start(lab: dict, incident_id: str) -> dict:
    inc = load(lab, incident_id)
    for step in inc.get("inject", []) + inc.get("check", []):
        _container(lab, step["node"])  # validate nodes up front
        if step.get("action") and (step["action"] not in ("stop", "start") or clab.cabled(lab, step["node"])):
            raise IncidentError(f"can't {step['action']} {step['node']}: only stop/start of a device without cables")

    st = {"incident": inc, "lab": lab, "state": "starting", "hints_shown": 0, "attempts": 0}
    lab_id = lab["id"]

    async def work(job):
        clab.job_log(job, f"Starting incident: {inc.get('title', incident_id)}")
        clab.job_log(job, "Redeploying a clean lab…")
        if not await clab.containerlab(job, lab_id, "deploy", lab["topology_path"]):
            st["state"] = "failed"
            return False
        await _incident_mode(lab, True)  # fresh containers: before anyone opens a console
        if not await _wait_ready(job, lab):
            st["state"] = "failed"
            await _incident_mode(lab, False)
            return False
        clab.job_log(job, "Network healthy. Something is about to go wrong…")
        for step in inc.get("inject", []):
            for attempt in range(10):  # daemons can lag a little behind "ready"
                if step.get("action") and not clab.DEMO:  # power a device off/on
                    rc, out = await clab.power(lab, step["node"], step["action"] == "start")
                else:
                    rc, out = await _exec(lab, step["node"], step.get("cmd", ""), "inject", _timeout(step))
                if rc == 0:
                    break
                await asyncio.sleep(2)
            else:
                clab.job_log(job, f"fault injection failed on {step['node']} (see server logs)")
                print(f"[incident] inject failed on {step['node']}: {step['cmd']}\n{out}")
                st["state"] = "failed"
                await _incident_mode(lab, False)
                return False
        await asyncio.sleep(inc.get("settle", 3))  # let the fault take effect
        if not await _wait_broken(job, lab, inc):
            st["state"] = "failed"
            await _incident_mode(lab, False)
            return False
        st["state"] = "live"
        st["live_at"] = time.time()
        clab.job_log(job, "Incident is live. Good luck.")
        return True

    clab.run_job(lab_id, "incident", work)
    active[lab_id] = st
    return public_state(lab_id)


async def check(lab: dict) -> dict:
    st = active.get(lab["id"])
    if not st or st["state"] not in ("live", "solved"):
        raise IncidentError("no live incident")
    results = [await run_check(lab, c) for c in st["incident"].get("check", [])]
    st["attempts"] += 1
    st["last_check"] = {"at": time.time(), "results": results}
    if results and all(r["ok"] for r in results) and st["state"] == "live":
        st["state"] = "solved"
        st["solved_at"] = time.time()
        _record_progress(lab, st)
        await _incident_mode(lab, False)
    return public_state(lab["id"])


def hint(lab_id: str) -> dict:
    st = active.get(lab_id)
    if not st:
        raise IncidentError("no active incident")
    st["hints_shown"] = min(st["hints_shown"] + 1, len(st["incident"].get("hints", [])))
    return public_state(lab_id)


def reveal(lab_id: str) -> dict:
    st = active.get(lab_id)
    if not st:
        raise IncidentError("no active incident")
    if st["state"] == "live":
        st["state"] = "revealed"
        _incident_mode_soon(st["lab"], False)
    return public_state(lab_id)


def stop(lab_id: str) -> None:
    st = active.pop(lab_id, None)
    if st and st["state"] in ("starting", "live"):
        _incident_mode_soon(st["lab"], False)


def _record_progress(lab: dict, st: dict) -> None:
    rec = {
        "lab": lab["id"],
        "incident": st["incident"]["id"],
        "solved_at": st["solved_at"],
        "seconds": round(st["solved_at"] - st["live_at"]),
        "hints": st["hints_shown"],
        "attempts": st["attempts"],
    }
    try:
        with open(labs.LABS_DIR / ".progress.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def progress() -> list[dict]:
    p = labs.LABS_DIR / ".progress.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
