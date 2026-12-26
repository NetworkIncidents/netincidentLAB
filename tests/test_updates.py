"""Tests for app/updates.py ("a newer version is out"). Needs only Python, no network:

  docker exec netincidentlab python3 tests/test_updates.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import updates  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail!r}"))
    failures += 0 if cond else 1


def ask(current, answer):
    """state() with GitHub answering `answer` (or raising it), from a clean start."""
    updates._seen.update(latest=None, next=0.0)
    return again(current, answer)


def again(current, answer):
    calls = []

    def fake():
        calls.append(1)
        if isinstance(answer, Exception):
            raise answer
        return answer
    updates._ask = fake
    s = asyncio.run(updates.state(current))
    s["asked"] = len(calls)
    return s


os.environ.pop("NETINCIDENTLAB_NO_UPDATE_CHECK", None)
check("parse", updates.parse("v0.10.2") == (0, 10, 2) and updates.parse("0.1.0") == (0, 1, 0))
check("parse refuses the rest", not any(map(updates.parse, ("edge-abc1234", "dev", "", None, "0.2", "0.2.0-rc1", "0.2.0\n<b>"))))
check("0.10 is newer than 0.9", updates.newer("0.9.0", "0.10.0"))
check("the same or an older one isn't", not updates.newer("0.2.0", "0.2.0") and not updates.newer("0.2.1", "0.2.0"))
s = ask("0.1.0", "0.2.0")
check("a newer release", s["newer"] and s["latest"] == "0.2.0" and s["asked"] == 1, s)
s = again("0.1.0", "0.3.0")
check("asks once a day, not on every page load", s["asked"] == 0 and s["latest"] == "0.2.0", s)
s = ask("0.2.0", "0.2.0")
check("up to date", not s["newer"], s)
s = ask("0.1.0", OSError("offline"))
check("offline: no news, no error", not s["newer"] and s["latest"] is None, s)
s = again("0.1.0", "0.2.0")
check("offline: doesn't hammer GitHub", s["asked"] == 0, s)
for v in ("dev", "edge-abc1234"):
    s = ask(v, "9.9.9")
    check(f"{v} builds don't ask", s["asked"] == 0 and not s["newer"], s)
os.environ["NETINCIDENTLAB_NO_UPDATE_CHECK"] = "1"
s = ask("0.1.0", "0.2.0")
check("can be turned off", s["asked"] == 0 and not s["newer"], s)

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
