#!/usr/bin/env python3
"""Every automated test, in one go. GitHub runs this before each build
(.github/workflows/netincidentlab-image.yml): a failure stops the release.

Run it inside a Network Incidents Lab container on a machine with NO labs running
(it deploys, breaks and destroys the built-in labs, so it refuses to start when any
lab is up):

  docker exec netincidentlab python3 tests/run_all.py                # everything
  docker exec netincidentlab python3 tests/run_all.py quick          # no labs, a few seconds
  docker exec netincidentlab python3 tests/run_all.py consoles builder incidents restart sweep
  docker exec netincidentlab python3 tests/run_all.py incidents:small-office    # one lab's incidents

  quick      tests that need only Python: packet decoding, import rules, PC console,
             error messages, memory estimates, version check
  consoles   router, Classic CLI, DHCP and firewall consoles, inside running devices
  builder    a lab made with the lab builder: VLANs, trunk, layer 3 switch, DHCP
  incidents  every built-in incident: goes live, fails its check, refuses the known
             shortcuts, passes with the real fix (tests/incident_fixes.yml)
  restart    a device restarts and gets its cables back by itself
  sweep      tests/unprivileged/sweep.py (without its internet checks)

Exits non-zero if anything failed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
NODE_TESTS = ROOT / "images" / "frr-router" / "tests"
BASE = os.environ.get("OPT_URL", f"http://127.0.0.1:{os.environ.get('PORT', '8080')}")
ON_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
STAGES = ("quick", "consoles", "builder", "incidents", "restart", "sweep")
QUICK = ("test_decode.py", "test_import_policy.py", "test_pcconsole.py", "test_trouble.py",
         "test_memory.py", "test_updates.py")

results: list[tuple[str, bool, float]] = []


# ---------- small helpers ----------

def sh(*args: str, timeout: float = 600, env: dict | None = None) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=ROOT,
                           env={**os.environ, **(env or {})})
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, f"{out}\n(timed out after {timeout:.0f} s)"


def api(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path}: {e.code} {e.read().decode(errors='replace')[:300]}")


def node(lab: str, name: str) -> str:
    return next(n["container"] for n in api("GET", f"/api/labs/{lab}")["nodes"] if n["id"] == name)


def on(lab: str, name: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
    return sh("docker", "exec", node(lab, name), "sh", "-c", cmd, timeout=timeout)


def record(name: str, ok: bool, t0: float, detail: str = "") -> bool:
    secs = time.time() - t0
    results.append((name, ok, secs))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  ({secs:.0f} s)", flush=True)
    if not ok and detail:
        tail = "\n".join(detail.strip().splitlines()[-60:])
        print(f"::group::{name}: output\n{tail}\n::endgroup::" if ON_GITHUB else
              "\n".join("      " + l for l in tail.splitlines()), flush=True)
    if not ok and ON_GITHUB:  # listed on the run's page, where it can be read without signing in
        lines = detail.strip().splitlines()
        why = [l.strip() for l in lines if "FAIL " in l][:8] or lines[-3:]
        print("::error title=Test failed::" + "%0A".join([name, *why]).replace("\r", ""), flush=True)
    return ok


def wait(fn, timeout: float, step: float = 3):
    """fn() until it's truthy or the time is up; returns the last value."""
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(step)


def job(lab: str, action: str, timeout: float = 900) -> None:
    """Deploy or destroy a lab and wait for it. RuntimeError (with the job log) if it fails."""
    api("POST", f"/api/labs/{lab}/{action}")
    j = wait(lambda: (lambda j: j if j and j["state"] != "running" else None)(
        api("GET", f"/api/labs/{lab}/status")["job"]), timeout)
    if not j or j["state"] != "done":
        raise RuntimeError(f"{action} {lab} failed:\n{(j or {}).get('log', 'timed out')}")


def ready(lab: str, timeout: float = 180) -> str | None:
    """Wait for the lab's own `ready:` checks. None = ready, else what's still wrong."""
    import re
    meta = yaml.safe_load((Path(api("GET", f"/api/labs/{lab}")["topology_path"]).parent / "lab.yml").read_text())
    last = ["?"]

    def ok():
        last[0] = None
        for c in meta.get("ready", []):
            rc, out = on(lab, c["node"], c["cmd"])
            if rc != 0 or (c.get("expect") and not re.search(c["expect"], out, re.S | re.M)):
                last[0] = f"{c.get('name', c['node'])}:\n{out}"
                return False
        return True
    wait(ok, timeout)
    return last[0]


def in_node(lab: str, name: str, script: str) -> None:
    """Copy a console test into a device and run it there."""
    t0 = time.time()
    c = node(lab, name)
    sh("docker", "cp", str(NODE_TESTS / script), f"{c}:/tmp/{script}")
    rc, out = sh("docker", "exec", c, "python3", f"/tmp/{script}")
    record(f"{script} on {lab} {name}", rc == 0, t0, "\n".join(l for l in out.splitlines() if "  ok  " not in l))


# ---------- stages ----------

def quick() -> None:
    for script in QUICK:
        t0 = time.time()
        rc, out = sh(sys.executable, str(TESTS / script), env={"LABS_DIR": "/tmp/netincidentlab-tests"})
        record(script, rc == 0, t0, "\n".join(l for l in out.splitlines() if "  ok  " not in l))


def consoles() -> None:
    for lab, tests in {
        "ospf-triangle": [("r1", "test_learn.py"), ("r1", "test_classic.py"), ("r1", "test_dhcp.py")],
        "small-office": [("fw", "test_firewall.py")],
    }.items():
        t0 = time.time()
        job(lab, "deploy")
        bad = ready(lab)
        if record(f"{lab} deploys and is healthy", bad is None, t0, bad or ""):
            for name, script in tests:
                in_node(lab, name, script)
            if lab == "ospf-triangle":
                t0 = time.time()
                rc, out = sh(sys.executable, str(TESTS / "test_pcconsole.py"), node(lab, "h1"))
                record("PC console on ospf-triangle h1", rc == 0, t0, out)
        job(lab, "destroy")


DRAWING = {
    "title": "Automated test lab", "routing": "ospf",
    "nodes": [
        {"id": "r1", "role": "router", "x": 450, "y": 100, "cli": "classic"},
        {"id": "s1", "role": "switch", "type": "managed", "x": 250, "y": 250},
        {"id": "s2", "role": "switch", "type": "l3", "x": 650, "y": 250},
        {"id": "h1", "role": "host", "x": 150, "y": 400, "dhcp": True, "cli": "pc"},
        {"id": "h2", "role": "host", "x": 350, "y": 400},
        {"id": "h3", "role": "host", "x": 550, "y": 400},
        {"id": "h4", "role": "host", "x": 750, "y": 400},
    ],
    "links": [
        {"a": "r1", "b": "s1", "trunk": True},
        {"a": "r1", "b": "s2", "routed": True},
        {"a": "s1", "b": "h1", "vlan": 10}, {"a": "s1", "b": "h2", "vlan": 20},
        {"a": "s2", "b": "h3", "vlan": 30}, {"a": "s2", "b": "h4", "vlan": 40},
    ],
}


# Three switches in a ring. On the way from h1 to h2 one cable is drawn against the traffic and one along with it
RING = {
    "title": "Automated test lab ring", "routing": "addresses",
    "nodes": [{"id": s, "role": "switch", "x": x, "y": y} for s, x, y in (("s1", 400, 100), ("s2", 200, 300), ("s3", 600, 300))]
             + [{"id": h, "role": "host", "x": x, "y": 450} for h, x in (("h1", 100), ("h2", 700))],
    "links": [{"a": a, "b": b} for a, b in (("s1", "s2"), ("s1", "s3"), ("s2", "s3"), ("h1", "s2"), ("h2", "s3"))],
}


def watch(lab: str, name: str, cmd: str) -> list[dict]:
    """What a browser with the capture on gets to see while `cmd` runs on a device."""
    import asyncio

    import websockets
    events = []

    async def run() -> None:
        async with websockets.connect(f"{BASE.replace('http', 'ws', 1)}/ws/capture/{lab}") as ws:
            async def read():
                async for m in ws:
                    events.append(json.loads(m))
            reader = asyncio.create_task(read())
            await asyncio.sleep(3)  # until every tcpdump listens
            await asyncio.to_thread(on, lab, name, cmd)
            await asyncio.sleep(2)
            reader.cancel()
    asyncio.run(run())
    return events


def ring() -> None:
    """The live capture between switches, where a frame's addresses don't say which way it goes."""
    t0 = time.time()
    lab = api("POST", "/api/builder/labs", RING)["id"]
    try:
        job(lab, "deploy")
        info = api("GET", f"/api/labs/{lab}")
        port = {(l[x]["node"], l[y]["node"]): l[x]["iface"] for l in info["links"] for x, y in (("a", "b"), ("b", "a"))}
        h2 = next(a.split("/")[0] for n in info["nodes"] if n["id"] == "h2" for l in n["addrs"].values() for a in l)
        on(lab, "s1", 'switch -c "configure terminal" -c "spanning-tree priority 4096"')

        def settled() -> bool:  # s1 is the root, so the spare cable is the one between s2 and s3
            up = {s: {p["ifname"]: p.get("state") == "forwarding" for p in json.loads(on(lab, s, "bridge -j link show")[1])}
                  for s in ("s1", "s2", "s3")}
            return (all(up[a][port[a, b]] for a, b in (("s1", "s2"), ("s2", "s1"), ("s1", "s3"), ("s3", "s1")))
                    and up["s2"][port["s2", "s3"]] != up["s3"][port["s3", "s2"]]
                    and on(lab, "h1", f"ping -c1 -W1 {h2}")[0] == 0)
        if not wait(settled, 60, 1):
            record("live capture between switches", False, t0, "spanning tree didn't settle on s1 as the root")
            return
        seen = watch(lab, "h1", f"ip neigh flush all; ping -c 20 -i 0.1 {h2}")
        there = [("h1", "s2"), ("s2", "s1"), ("s1", "s3"), ("s3", "h2")]
        back = [(b, a) for a, b in reversed(there)]
        fails = []
        for n in range(1, 21):  # each ping, on every cable, the right way and in the order it travelled
            went = [(e["from"], e["to"]) for e in seen if e.get("proto") == "ICMP" and f"seq {n}," in e["summary"]]
            if went != there + back:
                fails.append(f"ping {n} was shown as {' '.join(f'{a}>{b}' for a, b in went)}")
        asked = [(e["from"], e["to"]) for e in seen if e.get("proto") == "ARP" and f"who-has {h2} " in e["summary"]]
        if [x for x in asked if x in there] != there or sum(x in asked for x in (("s2", "s3"), ("s3", "s2"))) != 1 or len(asked) != 5:
            fails.append(f"the broadcast asking for h2 was shown as {' '.join(f'{a}>{b}' for a, b in asked)}")
        record("live capture between switches: every packet the right way, in the right order", not fails, t0, "\n".join(fails))
    finally:
        job(lab, "destroy")
        api("DELETE", f"/api/builder/labs/{lab}")


def builder() -> None:
    ring()
    t0 = time.time()
    lab = api("POST", "/api/builder/labs", DRAWING)["id"]
    try:
        job(lab, "deploy")
        bad = ready(lab)
        addr = {n["id"]: next((a.split("/")[0] for l in n["addrs"].values() for a in l), None)
                for n in api("GET", f"/api/labs/{lab}")["nodes"]}
        if record("builder lab deploys and is healthy", bad is None, t0, bad or ""):
            t0 = time.time()
            # h1 asks for its address by DHCP; h3 and h4 sit behind the layer 3 switch
            fails = [f"{a} -> {b} ({addr[b]})" for a, b in (("h1", "h2"), ("h1", "h4"), ("h2", "h3"), ("h3", "h4"))
                     if not wait(lambda: on(lab, a, f"ping -c1 -W1 {addr[b]}")[0] == 0, 60)]
            record("builder lab: pings across VLANs, trunk, layer 3 switch and DHCP", not fails, t0, "\n".join(fails))
            in_node(lab, "s1", "test_switch.py")
            in_node(lab, "s2", "test_l3switch.py")
        job(lab, "destroy")
    finally:
        try:
            api("DELETE", f"/api/builder/labs/{lab}")
        except RuntimeError as e:
            print(f"(couldn't delete the test lab: {e})")


def one_incident(lab: str, inc: str, plan: dict) -> str | None:
    """None = behaves; else what went wrong."""
    base = f"/api/labs/{lab}/incident"
    run = lambda steps: [f"{s['node']}: {s['cmd']}: {out}" for s in steps or []  # noqa: E731
                         for rc, out in [on(lab, s["node"], s["cmd"])] if rc != 0]
    failing = lambda st: [r["name"] for r in st["last_check"]["results"] if not r["ok"]]  # noqa: E731
    api("POST", f"/api/labs/{lab}/incidents/{inc}/start")
    st = wait(lambda: (lambda s: s if s["state"] != "starting" else None)(api("GET", base)), 900)
    if not st or st["state"] != "live":
        return "never went live:\n" + (api("GET", f"/api/labs/{lab}/status")["job"] or {}).get("log", "")
    st = api("POST", f"{base}/check")
    if st["state"] != "live":
        return "its check passed before anything was fixed"
    for s in plan.get("shortcuts", []):
        if err := run(s["do"]):
            return f"shortcut '{s['name']}' didn't run: {err}"
        if s.get("only_fails"):
            # the network works again, and the check still refuses it: only that one check fails
            def refused():
                st = api("POST", f"{base}/check")
                bad = failing(st)
                return st["state"] == "solved" or (len(bad) == 1 and s["only_fails"] in bad[0])
            seen = wait(refused, 120)
        else:
            time.sleep(s.get("settle", 15))
            seen = True
        st = api("POST", f"{base}/check")
        if st["state"] != "live" or not seen:
            return f"shortcut '{s['name']}': state {st['state']}, failing checks: {failing(st)}"
        if err := run(s.get("undo")):
            return f"undoing shortcut '{s['name']}' failed: {err}"
    if err := run(plan["fix"]):
        return f"the fix didn't run: {err}"
    st = wait(lambda: (lambda s: s if s["state"] == "solved" else None)(api("POST", f"{base}/check")), 150, 5)
    if not st:
        return f"the real fix doesn't pass; failing checks: {failing(api('GET', base))}"
    return None if st.get("explain") else "solved, but it has no explanation"


def incidents(only: str = "") -> None:
    plans = yaml.safe_load((TESTS / "incident_fixes.yml").read_text())
    untested = [l["id"] for l in api("GET", "/api/labs") if l["id"] not in plans and api("GET", f"/api/labs/{l['id']}/incidents")]
    if untested:
        record("every lab with incidents has tested fixes", False, time.time(), f"add to incident_fixes.yml: {untested}")
    if only and only not in plans:
        raise KeyError(f"no lab {only} in incident_fixes.yml")
    for lab, by_id in plans.items():
        if only and lab != only:
            continue
        have = {i["id"] for i in api("GET", f"/api/labs/{lab}/incidents")}
        t0 = time.time()
        record(f"{lab}: every incident has a tested fix", have == set(by_id), t0,
               f"in the lab: {sorted(have)}\nin incident_fixes.yml: {sorted(by_id)}")
        for inc in sorted(have & set(by_id)):
            t0 = time.time()
            try:
                bad = one_incident(lab, inc, by_id[inc])
            except (RuntimeError, OSError) as e:
                bad = str(e)
            record(f"incident {lab}/{inc}", bad is None, t0, bad or "")
        job(lab, "destroy")


def restart() -> None:
    lab, t0 = "ospf-triangle", time.time()
    job(lab, "deploy")
    bad = ready(lab)
    if bad is None:
        sh("docker", "restart", "-t", "2", node(lab, "r1"))
        bad = ready(lab, 150)  # the watcher looks every 15 s, then OSPF needs a moment
        if bad is None and (gone := api("GET", f"/api/labs/{lab}/status")["disconnected"]):
            bad = f"cables still missing: {gone}"
    record("a restarted router gets its cables back by itself", bad is None, t0, bad or "")
    job(lab, "destroy")


def sweep() -> None:
    t0 = time.time()
    rc, out = sh(sys.executable, str(TESTS / "unprivileged" / "sweep.py"), "--offline", timeout=1200)
    record("unprivileged sweep", rc == 0, t0, "\n".join(l for l in out.splitlines() if "  PASS " not in l))


def main() -> None:
    stages = sys.argv[1:] or list(STAGES)
    if unknown := [s for s in stages if s.partition(":")[0] not in STAGES or (":" in s and not s.startswith("incidents:"))]:
        sys.exit(f"unknown stage {', '.join(unknown)}\n{__doc__}")
    if set(stages) - {"quick"}:
        rc, out = sh("docker", "ps", "--filter", "label=containerlab", "--format", "{{.Names}}")
        if rc != 0 or out.strip():
            sys.exit("These tests deploy and destroy labs, so no lab may be running here.\n"
                     f"Running now:\n{out}")
    for s in stages:
        print(f"\n== {s}", flush=True)
        try:
            stage, _, only = s.partition(":")
            globals()[stage](*([only] if only else []))
        except (RuntimeError, OSError, KeyError) as e:
            record(f"{s} (stopped early)", False, time.time(), str(e))
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed")
    for name, _, _ in bad:
        print(f"  FAIL  {name}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
