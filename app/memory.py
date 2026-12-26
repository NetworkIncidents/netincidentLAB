"""How much memory a lab needs, and how much Docker has left, so the UI can say so
before Deploy (and warn when it won't fit).

The figures are what our own devices use once running, measured with `docker stats`
and rounded up. Others are typical for that image; an image we don't know counts as
UNKNOWN, and the UI says "at least"."""
from __future__ import annotations

from . import clab

MB = 1024 * 1024
SPARE = 256 * MB   # keep this much free: deploying itself needs some
UNKNOWN = 256
BY_ROLE = {"router": 40, "firewall": 50, "switch": 10, "internet": 30}   # our router image
L3_SWITCH = 45
BY_IMAGE = [  # the first name found in the image
    ("network-multitool", 10), ("nicolaka/netshoot", 20), ("coredns/", 40), ("dockurr/chrony", 10),
    ("alpine", 10), ("busybox", 5), ("frrouting/", 40),
    ("srlinux", 2048), ("ceos", 2048), ("crpd", 512),
]


def device_mb(node: dict) -> int | None:
    """MB one device needs, or None if we can't tell."""
    image = (node.get("image") or "").lower()
    if image.startswith(clab.IMAGE_PREFIX):
        return L3_SWITCH if node.get("switch_type") == "l3" else BY_ROLE.get(node["role"], BY_ROLE["router"])
    return next((mb for name, mb in BY_IMAGE if name in image), None)


def free(meminfo: str = "/proc/meminfo") -> tuple[int, int] | None:
    """(available, total) bytes on the machine Docker runs on: this PC, or Docker Desktop's
    own Linux VM. A container sees the host's /proc/meminfo, not its own."""
    try:
        with open(meminfo) as f:
            kb = {l.split(":")[0]: int(l.split()[1]) for l in f if ":" in l}
        return kb["MemAvailable"] * 1024, kb["MemTotal"] * 1024
    except (OSError, KeyError, ValueError, IndexError):
        return None


def for_lab(lab: dict, states: dict[str, str], meminfo: str = "/proc/meminfo") -> dict:
    """{need, free, total (bytes), exact, low}. Devices that already run are part of what's
    used, so only the others count toward `low`."""
    each = {n["id"]: device_mb(n) for n in lab["nodes"]}
    need = sum(mb if mb is not None else UNKNOWN for mb in each.values()) * MB
    more = sum(mb if mb is not None else UNKNOWN for n, mb in each.items() if states.get(n) != "running") * MB
    have = free(meminfo)
    return {"need": need, "exact": None not in each.values(),
            "free": have[0] if have else None, "total": have[1] if have else None,
            "low": bool(have and more and more + SPARE > have[0])}
