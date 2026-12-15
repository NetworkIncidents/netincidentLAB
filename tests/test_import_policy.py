"""Zero-trust import (app/labio.py `_policy`): real labs pass, labs asking for
more access are refused.

  docker exec -e LABS_DIR=/tmp/policy-test netincidentlab python3 tests/test_import_policy.py [repo.zip]

Checks netincidentlab's built-in labs, every lab in LABS_DIR (builder-made and
imported ones), and, if given, a zip of github.com/NetworkIncidents/labs
(https://codeload.github.com/NetworkIncidents/labs/zip/main). Exits non-zero on failure.
"""
import io
import os
import sys
import zipfile
from pathlib import Path

os.environ.setdefault("LABS_DIR", "/tmp/policy-test")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import labio  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    failures += 0 if cond else 1


def zip_dir(d: Path) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for p in d.rglob("*"):
            if p.is_file() and not any(part.startswith("clab-") for part in p.relative_to(d).parts):
                z.write(p, f"{d.name}/{p.relative_to(d).as_posix()}")
    return out.getvalue()


def stage_yaml(text: str) -> list:
    try:
        return labio.stage(text.encode(), "t.clab.yml")["blocked"]
    except labio.LabIOError as e:
        return [str(e)]


print("labs that must import")
real = [(f"built-in {d.name}", zip_dir(d)) for d in sorted(Path("/opt/netincidentlab/labs-builtin").glob("*")) if d.is_dir()]
labs_dir = Path(os.environ.get("REAL_LABS", "/var/lib/netincidentlab/labs"))
real += [(f"installed {d.name}", zip_dir(d)) for d in sorted(labs_dir.glob("*")) if d.is_dir()]
if len(sys.argv) > 1:
    repo = zipfile.ZipFile(sys.argv[1])
    folders = sorted({n.split("/")[1] for n in repo.namelist() if n.count("/") >= 2 and n.endswith(".clab.yml")})
    from app import labfetch
    real += [(f"labs repo {f}", labfetch.folder_zip(open(sys.argv[1], "rb").read(), f)) for f in folders]
for name, data in real:
    try:
        b = labio.stage(data, f"{name.split()[-1]}.zip")["blocked"]
    except labio.LabIOError as e:
        b = [str(e)]
    check(name, not b, "; ".join(b))

print("labs that must be refused")
OK_NODE = "privileged: false\n      network-mode: none\n      image: nicolaka/netshoot:v0.16"
BASE = """name: t
topology:
  nodes:
    a:
      {a}
    b:
      privileged: false
      network-mode: none
      image: nicolaka/netshoot:v0.16
  links:
    - endpoints: ["a:eth1", "b:eth1"]
"""
hostile = {
    "privileged by default (nothing said)": "image: nicolaka/netshoot:v0.16\n      network-mode: none",
    "privileged: true": "privileged: true\n      network-mode: none\n      image: x",
    "Docker's network (no network-mode)": "privileged: false\n      image: x",
    "network-mode: bridge": "privileged: false\n      network-mode: bridge\n      image: x",
    "network-mode: host": "privileged: false\n      network-mode: host\n      image: x",
    "another container's network": "privileged: false\n      network-mode: container:netincidentlab\n      image: x",
    "published ports": OK_NODE + "\n      ports: [\"8080:80\"]",
    "devices": OK_NODE + "\n      devices: [/dev/kvm]",
    "cap-add SYS_MODULE": OK_NODE + "\n      cap-add: [SYS_MODULE]",
    "cap-add ALL": OK_NODE + "\n      cap-add: [ALL]",
    "kernel sysctl": OK_NODE + "\n      sysctls: {kernel.core_pattern: x}",
    "security-opt": OK_NODE + "\n      security-opt: [seccomp=unconfined]",
    "pid host via extras": OK_NODE + "\n      extras: {pid: host}",
    "kind ext-container": "kind: ext-container\n      privileged: false\n      network-mode: none",
    "kind bridge": "kind: bridge\n      privileged: false\n      network-mode: none",
    "bind outside the lab": OK_NODE + "\n      binds: [/etc:/host-etc]",
    "fake Internet device with a shell start": ("privileged: false\n      image: netincidentlab/frr-router:10.1.0\n"
                                                "      env: {NETINCIDENTLAB_ROLE: internet}\n      exec: [\"nft flush ruleset\"]"),
    "fake Internet device overriding its code": ("privileged: false\n      image: netincidentlab/frr-router:10.1.0\n"
                                                 "      env: {NETINCIDENTLAB_ROLE: internet}\n      binds: [x.py:/usr/local/lib/netincidentlab/learn/internet.py]"),
    "Internet role on someone else's image": "privileged: false\n      image: evil/image\n      env: {NETINCIDENTLAB_ROLE: internet}",
}
for name, a in hostile.items():
    b = stage_yaml(BASE.format(a=a))
    check(name, bool(b), "was NOT blocked")
for name, text in {
    "link into the host": BASE.format(a=OK_NODE).replace('"b:eth1"]', '"host:veth9"]'),
    "macvlan link": BASE.format(a=OK_NODE).replace('"b:eth1"]', '"macvlan:eth0"]'),
    "mgmt-net link": BASE.format(a=OK_NODE).replace('"b:eth1"]', '"mgmt-net:x"]'),
    "topology mgmt settings": "mgmt: {network: host}\n" + BASE.format(a=OK_NODE),
    "groups": BASE.format(a=OK_NODE).replace("  nodes:", "  groups: {g: {privileged: true}}\n  nodes:"),
}.items():
    check(name, bool(stage_yaml(text)), "was NOT blocked")
print("and a genuine Internet device still imports")
inet = ("privileged: false\n      image: netincidentlab/frr-router:10.1.0\n      env: {NETINCIDENTLAB_ROLE: internet}\n"
        "      exec: [\"ip addr add 100.64.1.1/24 dev eth1\", \"ip route add 10.0.0.0/8 via 100.64.1.2\"]")
b = stage_yaml(BASE.format(a=inet))
check("Internet device, address + route", not b, "; ".join(b))

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
