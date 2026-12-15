"""Remembers the last OSPF hello received on each interface.

Started in the background at boot (see ../start). It runs tcpdump on all
interfaces (including veths containerlab adds after boot) and writes what each
neighbouring router announces into /run/netincidentlab/hellos.json:

  {"eth1": {"2.2.2.2": {"src": "10.0.12.2", "area": "0.0.0.0", "hello": 10,
                        "dead": 40, "mask": "255.255.255.0", "seen": 1733070000.0}}}

The learning shell uses it for things the router can't tell you itself:
hellos arriving on a passive interface (FRR drops those without counting
them), and the neighbour's timers when they don't match ours.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

OUT = "/run/netincidentlab/hellos.json"

HEADER = re.compile(r"^\d\d:\d\d:\d\d\.\d+ (\S+)\s+(\S+)\s+IP ")
HELLO = re.compile(r"^\s+(\d+\.\d+\.\d+\.\d+) > \S+: OSPFv2, Hello")
ROUTER = re.compile(r"Router-ID (\S+), (Backbone Area|Area (\S+)),")
TIMERS = re.compile(r"Hello Timer (\d+)s, Dead Timer (\d+)s, Mask (\S+),")


def save(state: dict) -> None:
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, OUT)


def watch() -> None:
    state: dict = {}
    proc = subprocess.Popen(
        ["tcpdump", "-l", "-nn", "-v", "-i", "any", "proto", "ospf"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    cur = None  # the hello being read: {"iface", "src", ...}
    assert proc.stdout
    for line in proc.stdout:
        m = HEADER.match(line)
        if m:
            cur = {"iface": m[1]} if m[2] != "Out" else None
            continue
        if cur is None:
            continue
        if "src" not in cur:
            m = HELLO.match(line)
            if m:
                cur["src"] = m[1]
            else:
                cur = None  # not a hello (DB description, LS update, …)
            continue
        m = ROUTER.search(line)
        if m:
            cur["rid"], cur["area"] = m[1], m[3] or "0.0.0.0"
            continue
        m = TIMERS.search(line)
        if m and "rid" in cur:
            state.setdefault(cur["iface"], {})[cur["rid"]] = {
                "src": cur["src"], "area": cur["area"], "hello": int(m[1]),
                "dead": int(m[2]), "mask": m[3], "seen": time.time()}
            save(state)
            cur = None
    proc.wait()


def main() -> None:
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    while True:  # tcpdump shouldn't exit, but if it does, start it again
        try:
            watch()
        except Exception:
            pass
        time.sleep(5)


if __name__ == "__main__":
    main()
