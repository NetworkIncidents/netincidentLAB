"""The firewall panel's backend: read a netincidentlab firewall's state and change
it through its own CLI.

Reading runs `firewall json` in the device. Changing runs the same lines a
learner would type (`firewall -c "configure terminal" -c "zone dmz" …`), so
the panel and the console always agree, every change is checked by the CLI's
own grammar, and the panel can show "this is the command it ran".
"""
from __future__ import annotations

import copy
import json
import re

from . import clab

MAX_LINES = 30
LINE_RE = re.compile(r"^[\x20-\x7e]{1,200}$")  # one printable line, as typed at the prompt


class PanelError(Exception):
    pass


def firewall_node(lab: dict, node: str) -> dict:
    """Only firewalls defined in the lab's topology."""
    n = next((n for n in lab["nodes"] if n["id"] == node), None)
    if not n:
        raise PanelError("no such device in this lab")
    if n["role"] != "firewall" or (n.get("console") or [""])[0] != "firewall":
        raise PanelError(f"{node} isn't a firewall in this lab")
    return n


async def state(lab: dict, node: str) -> dict:
    n = firewall_node(lab, node)
    if clab.DEMO:
        return copy.deepcopy(_demo(lab["id"], node))
    rc, out = await clab.run("docker", "exec", n["container"], "firewall", "json", timeout=20)
    if rc != 0:
        raise PanelError(f"{node} didn't answer. Is the lab running? " + out.strip()[-200:])
    try:
        return json.loads(out[out.index("{"):])
    except ValueError:
        raise PanelError(f"{node} gave an unexpected answer: " + out.strip()[-200:])


async def configure(lab: dict, node: str, lines: list) -> dict:
    """Run config-mode lines in order. Returns the CLI's output and whether all worked."""
    n = firewall_node(lab, node)
    if not isinstance(lines, list) or not lines or len(lines) > MAX_LINES:
        raise PanelError("send 1 to 30 command lines")
    for line in lines:
        if not isinstance(line, str) or not LINE_RE.match(line):
            raise PanelError("each command is one line of plain text")
    if clab.DEMO:
        return {"ok": True, "output": "(demo mode: nothing was changed)"}
    args = ["docker", "exec", n["container"], "firewall", "-c", "configure terminal"]
    for line in lines:
        args += ["-c", line]
    rc, out = await clab.run(*args, timeout=40)
    return {"ok": rc == 0, "output": out.strip()}


def _demo(lab_id: str, node: str) -> dict:
    return {
        "hostname": node, "nudge": False,
        "interfaces": [{"name": "eth1", "addr": "100.64.1.2/24", "zone": "outside", "link": "up"},
                       {"name": "eth2", "addr": "10.1.1.1/24", "zone": "inside", "link": "up"},
                       {"name": "eth3", "addr": "10.2.2.1/24", "zone": "dmz", "link": "up"}],
        "zones": {"dmz": ["eth3"], "inside": ["eth2"], "outside": ["eth1"]},
        "rules": [
            {"seq": 10, "action": "allow", "proto": "any", "src": "inside", "dst": "outside", "port": "",
             "text": "rule 10 allow from inside to outside", "hits": 12},
            {"seq": 30, "action": "allow", "proto": "tcp", "src": "outside", "dst": "dmz", "port": "80",
             "text": "rule 30 allow tcp from outside to dmz port 80", "hits": 3},
        ],
        "counts": {"stateful": 140, "same_zone": 0, "default": 2},
        "nat": [{"zone": "outside", "hits": 12}], "nat_exempt": False, "nat_exempt_hits": 0,
        "forwards": [{"zone": "outside", "proto": "tcp", "port": "80", "to": "10.2.2.10", "to_port": "",
                      "text": "port-forward outside tcp 80 to 10.2.2.10", "hits": 3}],
        "vpns": [],
        "tips": ["A port forward only changes the destination. A rule must still allow the connection."],
    }
