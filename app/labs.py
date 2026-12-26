"""Lab discovery and containerlab topology parsing.

A lab is a folder under LABS_DIR containing:
  - one *.clab.yml (or *.clab.yaml) containerlab topology
  - optional lab.yml with title / description / objectives
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import yaml

LABS_DIR = Path(
    os.environ.get("LABS_DIR", Path(__file__).resolve().parent.parent / "labs")
).resolve()

LAB_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Which CLI to open when you click a node, by image/kind hint.
CONSOLE_HINTS = [
    ("frr", ["vtysh"]),
    ("srlinux", ["sr_cli"]),
    ("ceos", ["Cli"]),
    ("crpd", ["cli"]),
]
ROUTER_HINTS = ("frr", "srlinux", "ceos", "crpd", "vyos", "bird", "vr-", "xrd", "cat8k", "csr")


class LabNotFound(Exception):
    pass


class LabBroken(LabNotFound):
    """The lab's own files have a mistake. str() says where, in plain words."""


def _yaml(p: Path) -> dict:
    """A YAML file that should hold a mapping, or LabBroken."""
    try:
        data = yaml.safe_load(p.read_text())
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise LabBroken(f"{p.name} has a mistake" + (f" near line {mark.line + 1}" if mark else "")
                        + ". Fix that line, or import the lab again.")
    except (OSError, UnicodeDecodeError):
        raise LabBroken(f"{p.name} can't be read. Import the lab again.")
    if data is not None and not isinstance(data, dict):
        raise LabBroken(f"{p.name} isn't a lab file. Import the lab again.")
    return data or {}


def _find_topology(d: Path) -> Path | None:
    if not d.is_dir():
        return None
    files = sorted(list(d.glob("*.clab.yml")) + list(d.glob("*.clab.yaml")))
    return files[0] if files else None


def _load_meta(d: Path) -> dict:
    p = d / "lab.yml"
    if p.exists():
        return _yaml(p)
    return {}


def list_labs() -> list[dict]:
    out = []
    if not LABS_DIR.exists():
        return out
    for d in sorted(LABS_DIR.iterdir()):
        if _find_topology(d):
            try:
                meta = _load_meta(d)
            except LabBroken as e:  # still listed: opening it says what is wrong
                meta = {"description": str(e)}
            welcome = meta.get("welcome") if isinstance(meta.get("welcome"), dict) else None
            out.append(
                {
                    "id": d.name,
                    "title": meta.get("title", d.name),
                    "description": meta.get("description", ""),
                    "incidents": len(list((d / "incidents").glob("*.yml"))) if (d / "incidents").is_dir() else 0,
                    # the "Start here" panel's learning path: {order, level, teaches}
                    "welcome": {k: welcome.get(k) for k in ("order", "level", "teaches")} if welcome else None,
                }
            )
    return out


def is_our_router(node: dict) -> bool:
    """Runs netincidentlab's router image, so it has both consoles (vtysh and the Classic CLI)."""
    return (node.get("image") or "").startswith("netincidentlab/frr-router:")


def container_name(lab_name: str, prefix: str | None, node: str) -> str:
    """Mirror containerlab's container naming rules."""
    if prefix is None:
        prefix = "clab"
    if prefix == "":
        return node
    if prefix == "__lab-name":
        return f"{lab_name}-{node}"
    return f"{prefix}-{lab_name}-{node}"


def _parse_endpoint(ep) -> tuple[str, str] | None:
    if isinstance(ep, str) and ":" in ep:
        node, iface = ep.split(":", 1)
        return node, iface
    if isinstance(ep, dict) and "node" in ep:
        return ep["node"], ep.get("interface", "")
    return None


FRR_IFACE = re.compile(r"^interface\s+(\S+)")
FRR_ADDR = re.compile(r"^\s+ip address\s+(\d+\.\d+\.\d+\.\d+/\d+)")
EXEC_ADDR = re.compile(r"\bip\s+(?:-4\s+)?a(?:ddr(?:ess)?)?\s+add\s+(\d+\.\d+\.\d+\.\d+/\d+)\s+dev\s+(\S+)")
# a DHCP client started by the lab (builder hosts: `udhcpc -i eth1 -b …`)
EXEC_DHCP = re.compile(r"\budhcpc\b.*?\s-i\s*(\S+)")


def _start_addresses(d: Path, node: dict, kind: dict, defaults: dict) -> dict[str, list[str]]:
    """IPv4 addresses a node starts with, read from the lab's own files: an
    FRR config bound to …/frr.conf, and `ip addr add … dev …` start commands.
    (What the learner changes later isn't reflected; this is the lab's plan.)"""
    out: dict[str, list[str]] = {}
    binds = (defaults.get("binds") or []) + (kind.get("binds") or []) + (node.get("binds") or [])
    for b in binds:
        parts = str(b).split(":")
        if len(parts) >= 2 and parts[1].endswith("frr.conf"):
            try:
                cur = None
                for line in (d / parts[0]).read_text().splitlines():
                    m = FRR_IFACE.match(line)
                    if m:
                        cur = m.group(1)
                    elif line[:1] not in (" ", "\t"):
                        cur = None
                    elif cur and (m := FRR_ADDR.match(line)):
                        out.setdefault(cur, []).append(m.group(1))
            except OSError:
                pass
    for cmd in (node.get("exec") or []):
        for ip, dev in EXEC_ADDR.findall(str(cmd)):
            out.setdefault(dev, []).append(ip)
    return out


def get_lab(lab_id: str) -> dict:
    if not LAB_ID_RE.match(lab_id):
        raise LabNotFound(lab_id)
    return get_lab_from(LABS_DIR / lab_id, lab_id)


def get_lab_from(d: Path, lab_id: str) -> dict:
    """Parse the lab in folder `d` (also used to preview an import before it's a lab)."""
    try:
        return _parse_lab(d, lab_id)
    except (AttributeError, TypeError, KeyError, ValueError):  # valid YAML, but not shaped like a lab
        raise LabBroken("This lab's topology file isn't in the shape containerlab expects. Import the lab again.")


def _parse_lab(d: Path, lab_id: str) -> dict:
    topo_path = _find_topology(d)
    if not topo_path:
        raise LabNotFound(lab_id)

    topo = _yaml(topo_path)
    lab_name = topo.get("name", lab_id)
    prefix = topo.get("prefix")
    t = topo.get("topology", {}) or {}
    defaults = t.get("defaults", {}) or {}
    kinds = t.get("kinds", {}) or {}

    nodes = []
    for name, n in (t.get("nodes") or {}).items():
        n = n or {}
        kind = n.get("kind") or defaults.get("kind", "linux")
        image = n.get("image") or (kinds.get(kind) or {}).get("image") or defaults.get("image", "")
        labels = n.get("labels") or {}
        hint = f"{kind} {image}".lower()

        role = labels.get("opt.role")
        if not role:
            role = "router" if any(h in hint for h in ROUTER_HINTS) else "host"

        console = labels.get("opt.console")
        console_cmd = console.split() if console else None
        if not console_cmd:
            console_cmd = next((cmd for key, cmd in CONSOLE_HINTS if key in hint), ["sh"])

        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        nodes.append(
            {
                "id": name,
                "kind": kind,
                "image": image,
                "role": role,
                "x": _num(labels.get("opt.x")),
                "y": _num(labels.get("opt.y")),
                "console": console_cmd,
                "switch_type": labels.get("opt.switch"),  # managed | dumb (builder labs)
                "container": container_name(lab_name, prefix, name),
                # addresses the lab starts with: {iface: [cidr, …]}
                "addrs": _start_addresses(d, n, (kinds.get(kind) or {}), defaults),
                # ports that get their address by DHCP when the lab starts
                "dhcp": [m for c in (n.get("exec") or []) for m in EXEC_DHCP.findall(str(c))],
            }
        )

    node_ids = {n["id"] for n in nodes}
    links = []
    for raw in t.get("links") or []:
        eps = [_parse_endpoint(e) for e in (raw or {}).get("endpoints", [])]
        eps = [e for e in eps if e]
        # Skip host:, mgmt-net:, macvlan: etc. — only draw node<->node links.
        if len(eps) != 2 or eps[0][0] not in node_ids or eps[1][0] not in node_ids:
            continue
        addrs = {n["id"]: n["addrs"] for n in nodes}

        def end(node, iface):
            # the port's own addresses plus its VLAN subinterfaces' (eth2.10, …)
            ips = [{"if": i, "ip": a} for i, al in addrs[node].items()
                   if i == iface or i.startswith(iface + ".") for a in al]
            return {"node": node, "iface": iface, "ips": ips}

        links.append({"id": len(links), "a": end(*eps[0]), "b": end(*eps[1])})

    # Builder labs: the drawing holds each cable's VLAN settings (same order as the links).
    try:
        drawn = json.loads((d / "builder.json").read_text()).get("links", [])
    except (OSError, ValueError):
        drawn = []
    for l, dl in zip(links, drawn):
        if {l["a"]["node"], l["b"]["node"]} == {dl.get("a"), dl.get("b")}:
            if dl.get("trunk"):
                l["trunk"] = True
            elif dl.get("vlan"):
                l["vlan"] = dl["vlan"]
            if dl.get("allowed") is not None:
                l["allowed"] = dl["allowed"]
    # switch-to-switch cables between VLAN-aware switches are trunks too;
    # a cable to a dumb switch is plain (VLAN 1, untagged)
    dumb = {n["id"] for n in nodes if n.get("switch_type") == "dumb"}
    for l in links:
        if {l["a"]["node"], l["b"]["node"]} & dumb:
            l.pop("allowed", None)
    if any(x.get("vlan") or x.get("trunk") or "allowed" in x for x in links):
        roles = {n["id"]: n["role"] for n in nodes}
        for l in links:
            if (roles.get(l["a"]["node"]) == roles.get(l["b"]["node"]) == "switch"
                    and not {l["a"]["node"], l["b"]["node"]} & dumb):
                l["trunk"] = True

    meta = _load_meta(d)
    return {
        "id": lab_id,
        "name": lab_name,
        "title": meta.get("title", lab_id),
        "description": meta.get("description", ""),
        "objectives": meta.get("objectives", []),
        "note": meta.get("note", ""),
        # exam objectives this lab practices, e.g. "2.1 Dynamic routing: OSPF" (CompTIA N10-009)
        "network_plus": [str(x) for x in (meta.get("network_plus") or []) if x][:12],
        "builder": (d / "builder.json").exists(),  # made with the lab builder, so it can be edited there
        "topology_path": str(topo_path),
        "nodes": nodes,
        "links": links,
    }
