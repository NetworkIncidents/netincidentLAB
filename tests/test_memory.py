"""Tests for app/memory.py (what a lab needs, and the warning before Deploy). Needs only Python:

  docker exec netincidentlab python3 tests/test_memory.py
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import labs, memory  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail!r}"))
    failures += 0 if cond else 1


def meminfo(avail_mb, total_mb=4000):
    f = tempfile.NamedTemporaryFile("w", delete=False)
    f.write(f"MemTotal:  {total_mb * 1024} kB\nMemFree:  10 kB\nMemAvailable:  {avail_mb * 1024} kB\n")
    f.close()
    return f.name


def node(i, image="netincidentlab/frr-router:10.1.0", role="router", **k):
    return {"id": i, "image": image, "role": role, **k}


HOST = "ghcr.io/hellt/network-multitool"
lab = {"nodes": [node("r1"), node("r2"), node("h1", HOST, "host")]}
m = memory.for_lab(lab, {}, meminfo(2000))
check("adds the devices up", m["need"] == 90 * memory.MB and m["exact"], m)
check("fits: no warning", not m["low"], m)
check("too little left: warning", memory.for_lab(lab, {}, meminfo(300))["low"])
up = {n["id"]: "running" for n in lab["nodes"]}
check("already running: no warning", not memory.for_lab(lab, up, meminfo(50))["low"])
m = memory.for_lab({"nodes": [node("x", "example.com/some-nos:1")]}, {}, meminfo(2000))
check("unknown image: says it's a guess", not m["exact"] and m["need"] == memory.UNKNOWN * memory.MB, m)
check("a big vendor image warns", memory.for_lab({"nodes": [node("s", "ghcr.io/nokia/srlinux:24.10")]}, {}, meminfo(1500))["low"])
check("layer 3 switch counts as a router", memory.device_mb(node("s", role="switch", switch_type="l3")) == memory.L3_SWITCH)
m = memory.for_lab(lab, {}, "/no/such/file")
check("can't read it: no warning, no crash", m["free"] is None and not m["low"], m)
check("reads the real one", (memory.free() or (0, 0))[1] > 0 or not os.path.exists("/proc/meminfo"))
root = Path(__file__).resolve().parent.parent
for d in sorted((root / "labs-builtin").glob("*/")) or sorted((root / "labs").glob("*/")):
    m = memory.for_lab(labs.get_lab_from(d, d.name), {}, meminfo(2000))
    check(f"built-in {d.name}: known, and fits a small PC", m["exact"] and not m["low"] and m["need"] < 500 * memory.MB, m)

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
