"""Tests for app/trouble.py (a failed deploy says what to do) and how the app treats
labs with mistakes in their files. Needs only Python:

  docker exec netincidentlab python3 tests/test_trouble.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("LABS_DIR", "/tmp/netincidentlab-tests")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import clab, labs, trouble  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    failures += 0 if cond else 1


# What Docker, containerlab, apk and the incident engine really print -> words the answer must contain
LOGS = {
    "offline, containerlab pull": (
        'Error: failed to pull image "ghcr.io/hellt/network-multitool:latest": Error response from daemon: Get '
        '"https://ghcr.io/v2/": dial tcp: lookup ghcr.io on 192.168.65.7:53: no such host', "Couldn't download", "ghcr.io"),
    "offline, image build": (
        "ERROR: failed to solve: quay.io/frrouting/frr:10.1.0: failed to resolve source metadata for quay.io/frrouting/frr:10.1.0: "
        'failed to do request: Head "https://quay.io/v2/frrouting/frr/manifests/10.1.0": dial tcp: lookup quay.io: no such host',
        "Couldn't download", "quay.io"),
    "blocked": ('Get "https://quay.io/v2/": net/http: TLS handshake timeout', "Couldn't download", "quay.io"),
    "apk offline": ("WARNING: fetching https://dl-cdn.alpinelinux.org/alpine/v3.19/main: temporary error (try again later)",
                    "Couldn't download", "dl-cdn.alpinelinux.org"),
    "disk full": ("write /var/lib/docker/tmp/x: no space left on device", "disk space", "Free some space"),
    "rate limit": ("toomanyrequests: You have reached your pull rate limit", "too many downloads", "Wait"),
    "https inspection": ("x509: certificate signed by unknown authority", "security certificate", "date and time"),
    "missing image": ("Error response from daemon: pull access denied for ceos, repository does not exist or may require "
                      "'docker login': denied: requested access to the resource is denied", "images can't be downloaded", "Vendor"),
    "wrong processor": ("no matching manifest for linux/arm64/v8 in the manifest list entries", "processor", "ARM"),
    "docker stopped": ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
                       "Docker isn't answering", "running"),
    "memory": ("fork/exec: cannot allocate memory", "ran out of memory", "Destroy"),
    "name taken": ('Conflict. The container name "/clab-x-r1" is already in use by container "abc"', "already running", "Destroy"),
    "bad yaml": ("Error: yaml: line 12: mapping values are not allowed in this context", "near line 12", "that line"),
    "missing file": ("failed to verify bind path: /labs/x/configs/r1.conf: stat /labs/x/configs/r1.conf: no such file or directory",
                     "file this lab needs is missing", "Import"),
    "never healthy": ("lab never became healthy — check the lab itself before adding faults", "never settled", "again"),
    "fault didn't take": ("the fault never took effect — this incident needs fixing, not you", "breaking it on purpose", "bug"),
}
for name, (log, title, fix) in LOGS.items():
    p = trouble.explain("deploy", "INFO deploying\n" + log + "\n")
    text = p["title"] + " " + " ".join(p["fix"])
    check(name, title in p["title"] and fix in text and "{0}" not in text, p)
p = trouble.explain("deploy", "something nobody has seen before")
check("anything else: try again, then report it", "github.com" in p["fix"][-1] and p["title"] == "This lab didn't start.", p)
check("an incident says so", trouble.explain("incident", "")["title"].startswith("This incident couldn't start"))


async def failing_job(work):
    clab.jobs.clear()
    job = clab.run_job("x", "deploy", work)
    while job["state"] == "running":
        await asyncio.sleep(0.01)
    return job


async def crash(job):
    raise ValueError("boom")


async def fine(job):
    return True

j = asyncio.run(failing_job(crash))
check("a crash becomes a message, not a stack trace", j["state"] == "failed" and j["problem"]["fix"] and "Traceback" not in j["log"], j)
j = asyncio.run(failing_job(fine))
check("a job that works has no problem", j["state"] == "done" and "problem" not in j, j)

print("labs with mistakes in their files")
root = Path(tempfile.mkdtemp())
labs.LABS_DIR = root
GOOD = "name: {0}\ntopology:\n  nodes:\n    h1: {{kind: linux, image: alpine}}\n"
for lab, topo, meta in (("good", GOOD.format("good"), "title: Good\n"),
                        ("badtopo", "name: x\ntopology:\n  nodes:\n   a: [\n", "title: Bad topology\n"),
                        ("badmeta", GOOD.format("badmeta"), "title: 'unclosed\n"),
                        ("badshape", "name: x\ntopology:\n  nodes: [a, b]\n", "title: Odd\n"),
                        ("justtext", "hello\n", "title: Text\n")):
    (root / lab).mkdir()
    (root / lab / "t.clab.yml").write_text(topo)
    (root / lab / "lab.yml").write_text(meta)
listed = {l["id"]: l for l in labs.list_labs()}
check("one bad lab doesn't hide the others", set(listed) == {"good", "badtopo", "badmeta", "badshape", "justtext"}, listed)
check("a good lab still opens", labs.get_lab("good")["title"] == "Good")
for lab, want in (("badtopo", "near line"), ("badmeta", "lab.yml has a mistake"), ("badshape", "shape"), ("justtext", "isn't a lab file")):
    try:
        labs.get_lab(lab)
        check(f"{lab} says what's wrong", False, "it opened")
    except labs.LabBroken as e:
        check(f"{lab} says what's wrong", want in str(e) and "\n" not in str(e), str(e))

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
