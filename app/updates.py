"""Is a newer release out? Asks GitHub at most once a day, and only when a page is open.

It's one plain request for the project's latest release: nothing about this PC, the
labs or the learner is sent. NETINCIDENTLAB_NO_UPDATE_CHECK=1 turns it off. Only
released versions ask (not "edge" or "dev" builds). The app never updates itself: the
learner runs the install command again."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.request

URL = "https://api.github.com/repos/NetworkIncidents/netincidentLAB/releases/latest"
EVERY = 24 * 3600      # after an answer
RETRY = 3600           # after no answer (offline)
RELEASE = re.compile(r"^v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")

_seen: dict = {"latest": None, "next": 0.0}


def parse(v: str | None) -> tuple[int, int, int] | None:
    m = RELEASE.match((v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def newer(current: str, latest: str | None) -> bool:
    a, b = parse(current), parse(latest)
    return bool(a and b and b > a)


def _ask() -> str | None:
    req = urllib.request.Request(URL, headers={"User-Agent": "netincidentlab", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        tag = json.loads(r.read(1_000_000)).get("tag_name")
    v = parse(tag if isinstance(tag, str) else None)
    return ".".join(map(str, v)) if v else None


def enabled(current: str) -> bool:
    return parse(current) is not None and os.environ.get("NETINCIDENTLAB_NO_UPDATE_CHECK") != "1"


async def state(current: str) -> dict:
    """{"current", "latest": "0.2.0" or None, "newer": bool}. Never raises: offline is fine."""
    if enabled(current) and time.time() >= _seen["next"]:
        _seen["next"] = time.time() + RETRY   # also keeps two open pages from asking twice
        try:
            _seen["latest"] = await asyncio.to_thread(_ask) or _seen["latest"]
            _seen["next"] = time.time() + EVERY
        except (OSError, ValueError, AttributeError):
            pass
    latest = _seen["latest"] if enabled(current) else None
    return {"current": current, "latest": latest, "newer": newer(current, latest)}
