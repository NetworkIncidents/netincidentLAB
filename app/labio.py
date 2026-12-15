"""Download a lab as a .zip, and import one (a .zip or a bare .clab.yml).

Import is two steps, because a lab is code that runs on this machine: lab
containers are privileged unless the topology says otherwise (containerlab's
default), and a topology can bind-mount host paths or use the host's network.
The review lists privileged devices and unusual capabilities. So:

  1. stage(data, filename) unpacks into a private temp folder, checks it, and
     returns a preview: nodes, images, commands they run, files, and problems.
     "blocked" problems (escaping the lab folder, host networking, links into
     the host's own interfaces, unsafe zip paths) can't be imported at all.
  2. confirm(token, lab_id) moves it into LABS_DIR/<lab_id> and sets the
     topology's `name:` to the lab id, so its containers can't collide with
     another lab's.
"""
from __future__ import annotations

import io
import re
import secrets
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

import yaml

from . import labs

MAX_UPLOAD = 20 * 1024 * 1024     # bytes, as uploaded
MAX_UNPACKED = 50 * 1024 * 1024   # bytes, once unzipped
MAX_FILES = 500
STAGE_TTL = 3600                  # seconds a preview stays importable
STAGE_DIR = Path(tempfile.gettempdir()) / "netincidentlab-import"
NODE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Images netincidentlab's own labs and Network Incidents' labs (github.com/NetworkIncidents/labs)
# use. Others aren't refused (bring your own NOS is normal), but the preview says so.
KNOWN_IMAGES = ("netincidentlab/frr-router:", "quay.io/frrouting/", "frrouting/", "ghcr.io/hellt/network-multitool",
                "ghcr.io/nokia/srlinux", "nicolaka/netshoot:", "coredns/coredns:", "dockurr/chrony:")
# Topology keys that name files on disk: they must stay inside the lab folder.
PATH_KEYS = ("binds", "startup-config", "license", "env-files")
SKIP_EXPORT = (".netincidentlab-builtin",)

staged: dict[str, dict] = {}


class LabIOError(Exception):
    pass


# ---------- export ----------

def export_zip(lab_id: str) -> bytes:
    """The lab folder as a zip, under a top folder named after the lab.
    containerlab's runtime files are left out."""
    d = labs.LABS_DIR / lab_id
    if not labs.LAB_ID_RE.match(lab_id) or not d.is_dir():
        raise LabIOError("lab not found")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(d.rglob("*")):
            rel = f.relative_to(d)
            top = rel.parts[0]
            if (top.startswith("clab-") or top.startswith(".") and top.endswith(".bak")
                    or rel.name in SKIP_EXPORT or f.is_symlink() or not f.is_file()):
                continue
            z.write(f, f"{lab_id}/{rel.as_posix()}")
    return buf.getvalue()


# ---------- import: step 1, unpack + check ----------

def _cleanup() -> None:
    now = time.time()
    for tok, s in list(staged.items()):
        if now - s["created"] > STAGE_TTL:
            shutil.rmtree(s["dir"], ignore_errors=True)
            del staged[tok]


def _executable(i: zipfile.ZipInfo, out: Path) -> bool:
    """Should this file be executable? Lab helper scripts (copied into devices
    and run by the lab's `exec:`) break with "Permission denied" otherwise.
    A zip made on Linux/macOS carries the mode; one made on Windows (Explorer,
    Compress-Archive) carries none, so there a `#!` first line decides."""
    mode = (i.external_attr >> 16) & 0o777
    if i.create_system == 3 and mode:  # Unix zip with a real mode
        return bool(mode & 0o111)
    with open(out, "rb") as f:
        return f.read(2) == b"#!"


def _unzip(data: bytes, dest: Path) -> None:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise LabIOError("that isn't a valid .zip file")
    infos = [i for i in z.infolist() if not i.is_dir()]
    if len(infos) > MAX_FILES:
        raise LabIOError(f"too many files (max {MAX_FILES})")
    if sum(i.file_size for i in infos) > MAX_UNPACKED:
        raise LabIOError("too big once unzipped")
    names = []
    for i in infos:
        p = PurePosixPath(i.filename.replace("\\", "/"))
        if p.is_absolute() or ".." in p.parts or ":" in i.filename:
            raise LabIOError(f"unsafe path in zip: {i.filename}")
        if stat.S_ISLNK(i.external_attr >> 16):
            raise LabIOError(f"links aren't allowed in a lab zip: {i.filename}")
        if p.parts[0] == "__MACOSX" or p.name == ".DS_Store":
            continue
        names.append((i, p))
    # one top folder (as our own downloads have)? strip it
    tops = {p.parts[0] for _, p in names}
    strip = len(tops) == 1 and all(len(p.parts) > 1 for _, p in names)
    for i, p in names:
        rel = PurePosixPath(*p.parts[1:]) if strip else p
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        with z.open(i) as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
        if _executable(i, out):
            out.chmod(0o755)
    if strip:
        dest.joinpath(".netincidentlab-zipname").write_text(next(iter(tops)))


def _walk(obj, key=None):
    """Every (key, value) pair anywhere in the topology."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)


# ---------- zero trust: what an imported lab may ask for ----------
#
# An imported lab is someone else's code running on this PC, so it gets the
# least access that netincidentlab's own labs need, and nothing is left to a
# beginner clicking through a warning. Every key, kind and value below is
# allowed; anything else blocks the import, with the reason. (netincidentlab's
# labs, the builder's output and Network Incidents' labs all fit; checked
# 2026-12-09 over 45 topologies.)

TOP_KEYS = {"name", "topology"}
TOPOLOGY_KEYS = {"defaults", "kinds", "nodes", "links"}
NODE_KEYS = {"kind", "image", "cap-add", "sysctls", "binds", "labels", "exec", "env", "network-mode",
             "privileged", "entrypoint", "cmd"}       # for nodes, kinds and defaults alike
KINDS = {"linux"}                                     # plain containers; no host bridges, VMs or attached containers
CAPS = {"NET_ADMIN", "NET_RAW", "SYS_ADMIN"}          # SYS_ADMIN: FRR's daemons refuse to start without it
LINK_KEYS = {"endpoints", "mtu"}
IFACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,15}$")
INTERNET_IMAGE = "netincidentlab/frr-router:"              # always built from netincidentlab's own source (clab.ensure_images)
INTERNET_EXEC = re.compile(r"^ip (?:addr add [0-9./]+ dev eth\d+|route add [0-9./]+ via [0-9.]+)$")


def _layers(t: dict, n: dict) -> tuple[dict, ...]:
    """A node's settings, most specific first: the node, its kind, the defaults."""
    defaults = t.get("defaults") if isinstance(t.get("defaults"), dict) else {}
    kinds = t.get("kinds") if isinstance(t.get("kinds"), dict) else {}
    kind = n.get("kind") or defaults.get("kind") or "linux"
    k = kinds.get(kind) if isinstance(kinds.get(kind), dict) else {}
    return n, k, defaults


def _first(layers, key, default=None):
    return next((x[key] for x in layers if key in x), default)


def _is_internet(layers) -> bool:
    """netincidentlab's Internet device: our image in the internet role (it blocks private ranges itself)."""
    env = {}
    for x in reversed(layers):
        if isinstance(x.get("env"), dict):
            env.update(x["env"])
    return str(_first(layers, "image", "")).startswith(INTERNET_IMAGE) and str(env.get("NETINCIDENTLAB_ROLE")) == "internet"


def _policy(t: dict) -> list[str]:
    """Why this topology can't be imported ([] = it fits the allowlist)."""
    bad = []
    topo_keys = set(t) - TOPOLOGY_KEYS
    if topo_keys:
        bad.append(f"topology settings Network Incidents Lab doesn't allow in imported labs: {', '.join(sorted(map(str, topo_keys)))}")
    sections = [("defaults", t.get("defaults") or {})]
    sections += [(f"kind {k}", v or {}) for k, v in (t.get("kinds") or {}).items()]
    for k in (t.get("kinds") or {}):
        if k not in KINDS:
            bad.append(f"kind {k}: only plain Linux containers (kind: linux) can be imported")
    nodes = t["nodes"]
    for name, n in nodes.items():
        sections.append((str(name), n if isinstance(n, dict) else {}))
    for where, x in sections:
        if not isinstance(x, dict):
            bad.append(f"{where}: not a list of settings")
            continue
        extra = set(x) - NODE_KEYS
        if extra:
            bad.append(f"{where}: settings Network Incidents Lab doesn't allow in imported labs: {', '.join(sorted(map(str, extra)))}")
        if "kind" in x and str(x["kind"]) not in KINDS:
            bad.append(f"{where}: kind {x['kind']}: only plain Linux containers (kind: linux) can be imported")
        caps = x.get("cap-add") or []
        for c in caps if isinstance(caps, list) else [caps]:
            if str(c).upper().removeprefix("CAP_") not in CAPS:
                bad.append(f"{where}: cap-add {c}: only {', '.join(sorted(CAPS))} are allowed")
        sysctls = x.get("sysctls") or {}
        if not isinstance(sysctls, dict) or any(not str(s).startswith("net.") for s in sysctls):
            bad.append(f"{where}: sysctls: only network settings (net.…) are allowed")
        for key in ("env", "labels"):
            if key in x and not isinstance(x[key], dict):
                bad.append(f"{where}: {key} must be a list of name: value")

    modes = {}
    for name, n in nodes.items():
        n = n if isinstance(n, dict) else {}
        layers = _layers(t, n)
        p = _first(layers, "privileged", True)   # containerlab's default is privileged
        if p is not False and str(p).lower() != "false":
            bad.append(f"{name} would run privileged (full access to this PC). Every device needs "
                       "privileged: false (e.g. under topology.defaults)")
        modes[str(name)] = (str(_first(layers, "network-mode", "") or "").strip(), _is_internet(layers))

    def offline(name, seen=frozenset()):
        mode = modes.get(name, ("", False))[0]
        if mode == "none":
            return True
        if mode.startswith("container:"):
            other = mode.split(":", 1)[1]
            return other in modes and other not in seen and offline(other, seen | {name})
        return False

    for name, n in nodes.items():
        name = str(name)
        mode, internet = modes[name]
        if offline(name):
            continue
        if not internet or mode:
            bad.append(f"{name} would be on Docker's network (your home network and the internet). Devices use "
                       "network-mode: none; only the lab's Internet device goes online")
            continue
        # a genuine Internet device: nothing that could switch its blocking off
        n = n if isinstance(n, dict) else {}
        for key in ("binds", "entrypoint", "cmd"):
            if _first(_layers(t, n), key):
                bad.append(f"{name} (an Internet device) can't have {key}")
        for c in n.get("exec") or []:
            if not INTERNET_EXEC.match(str(c).strip()):
                bad.append(f"{name} (an Internet device) may only run `ip addr add …` / `ip route add …` at start, not: {c}")

    for i, link in enumerate(t.get("links") or []):
        if not isinstance(link, dict) or set(link) - LINK_KEYS:
            bad.append(f"link {i + 1}: only endpoints and mtu are allowed")
            continue
        eps = link.get("endpoints")
        if not isinstance(eps, list) or len(eps) != 2:
            bad.append(f"link {i + 1}: a cable has exactly two ends")
            continue
        for ep in eps:
            node, _, iface = str(ep).partition(":")
            if node not in modes or not IFACE_RE.match(iface):
                bad.append(f"link {ep}: cables go between devices in this lab (device:interface)")
    return list(dict.fromkeys(bad))


def _check(d: Path, topo_path: Path) -> dict:
    blocked, review = [], []
    try:
        topo = yaml.safe_load(topo_path.read_text()) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise LabIOError(f"{topo_path.name} isn't valid YAML: {e}")
    t = topo.get("topology") if isinstance(topo, dict) else None
    if not isinstance(t, dict) or not isinstance(t.get("nodes"), dict) or not t["nodes"]:
        raise LabIOError(f"{topo_path.name} has no topology.nodes, so it isn't a containerlab lab")

    for name in t["nodes"]:
        if not NODE_RE.match(str(name)):
            blocked.append(f"node name {name!r}: use letters, digits, '.', '_' and '-' only")

    root = d.resolve()
    missing = set()
    for key, val in _walk(t):
        if key in PATH_KEYS:
            paths = val if isinstance(val, list) else [val]
            for item in paths:
                if not isinstance(item, str):
                    continue
                src = item.split(":", 1)[0] if key == "binds" else item
                if src.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:", src) or "$" in src:
                    blocked.append(f"{key} uses a path outside the lab folder: {item}")
                    continue
                full = (d / src).resolve()
                if root not in full.parents and full != root:
                    blocked.append(f"{key} reaches outside the lab folder: {item}")
                elif not full.exists():
                    missing.add(src)
        if key == "network-mode" and str(val).strip() == "host":
            blocked.append("network-mode: host would put a node on this machine's own network")
        if key == "endpoints" and isinstance(val, list):
            for ep in val:
                if isinstance(ep, str) and ep.split(":", 1)[0] in ("host", "macvlan"):
                    blocked.append(f"link {ep} connects into this machine's own network interfaces")
    if missing:
        review.append("These files are referenced but not included, so deploy will fail until they're added: "
                      + ", ".join(sorted(missing)))

    if not isinstance(topo, dict) or set(topo) - TOP_KEYS:
        blocked.append("only name: and topology: are allowed at the top of an imported lab")
    blocked += _policy(t)

    lab = labs.get_lab_from(d, "import-preview")
    images = sorted({n["image"] for n in lab["nodes"] if n["image"]})
    unknown = [i for i in images if not i.startswith(KNOWN_IMAGES)]
    if unknown:
        review.append("Images the built-in labs don't use (they'll be pulled or must already exist): "
                      + ", ".join(unknown))
    execs = []
    for name, n in t["nodes"].items():
        for c in (n or {}).get("exec") or []:
            execs.append({"node": str(name), "cmd": str(c)})
    incidents = sorted(p.stem for p in (d / "incidents").glob("*.yml")) if (d / "incidents").is_dir() else []
    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file() and p.name != ".netincidentlab-zipname")
    return {
        "title": lab["title"] if lab["title"] != "import-preview" else None,
        "topology_name": topo.get("name"),
        "nodes": [{"id": n["id"], "image": n["image"], "role": n["role"]} for n in lab["nodes"]],
        "links": len(lab["links"]),
        "builder": lab["builder"],
        "incidents": incidents,
        "exec": execs,
        "files": files,
        "blocked": sorted(set(blocked)),
        "review": review,
    }


def suggest_id(*names) -> str:
    for n in names:
        if n:
            s = re.sub(r"[^a-z0-9._-]+", "-", str(n).lower()).strip("-.")[:40]
            if s:
                break
    else:
        s = "imported-lab"
    base, i = s, 2
    while (labs.LABS_DIR / s).exists():
        s = f"{base}-{i}"
        i += 1
    return s


def stage(data: bytes, filename: str) -> dict:
    _cleanup()
    if len(data) > MAX_UPLOAD:
        raise LabIOError("file too big (max 20 MB)")
    tok = secrets.token_hex(12)
    d = STAGE_DIR / tok
    d.mkdir(parents=True)
    try:
        fn = filename.lower()
        if fn.endswith(".zip") or data[:4] == b"PK\x03\x04":
            _unzip(data, d)
        elif fn.endswith((".yml", ".yaml")):
            stem = re.sub(r"\.clab$", "", Path(filename).stem)
            (d / f"{re.sub(r'[^A-Za-z0-9._-]+', '-', stem) or 'lab'}.clab.yml").write_bytes(data)
        else:
            raise LabIOError("upload a lab .zip or a containerlab .clab.yml file")
        topos = sorted(list(d.glob("*.clab.yml")) + list(d.glob("*.clab.yaml")))
        if not topos:
            raise LabIOError("no *.clab.yml topology at the top of the zip")
        if len(topos) > 1:
            raise LabIOError("more than one *.clab.yml topology; a lab has exactly one")
        preview = _check(d, topos[0])
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    zipname = (d / ".netincidentlab-zipname").read_text() if (d / ".netincidentlab-zipname").exists() else None
    preview["suggested_id"] = suggest_id(zipname, preview["topology_name"], Path(filename).stem.replace(".clab", ""))
    preview["token"] = tok
    staged[tok] = {"dir": d, "created": time.time(), "topo": topos[0].name, "blocked": preview["blocked"]}
    return preview


# ---------- import: step 2, confirm ----------

def confirm(token: str, lab_id: str) -> str:
    s = staged.get(token)
    if not s:
        raise LabIOError("this upload expired; upload the file again")
    if s["blocked"]:
        raise LabIOError("this lab has problems that block importing it")
    if not labs.LAB_ID_RE.match(lab_id or "") or lab_id.startswith("."):
        raise LabIOError("lab names use letters, digits, '.', '_' and '-'")
    target = labs.LABS_DIR / lab_id
    if target.exists():
        raise LabIOError(f"there's already a lab called {lab_id}; pick another name")
    d = s["dir"]
    (d / ".netincidentlab-zipname").unlink(missing_ok=True)
    # containers are named clab-<name>-<node>: make <name> this lab's own
    topo = d / s["topo"]
    text = topo.read_text()
    text, n = re.subn(r"(?m)^name:[ \t]*\S.*$", f"name: {lab_id}", text, count=1)
    if not n:
        text = f"name: {lab_id}\n" + text
    topo.write_text(text)
    shutil.move(str(d), str(target))
    del staged[token]
    return lab_id
