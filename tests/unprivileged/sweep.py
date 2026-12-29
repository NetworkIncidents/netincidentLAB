#!/usr/bin/env python3
"""Unprivileged sweep: deploy tests/unprivileged/lab and check that everything a
netincidentlab lab might use still works with privileged: false.

Run it inside the netincidentlab container (it needs docker, containerlab, nsenter,
and a path the host's Docker daemon can see for the lab's bind mounts):

  docker exec netincidentlab python3 tests/unprivileged/sweep.py            # all of it
  docker exec netincidentlab python3 tests/unprivileged/sweep.py --offline  # no internet checks
  docker exec netincidentlab python3 tests/unprivileged/sweep.py --keep     # leave the lab up
  docker exec netincidentlab python3 tests/unprivileged/sweep.py --no-deploy  # re-check a kept lab

Each section below says what it covers.
Each check prints PASS, FAIL, or INFO (INFO = recorded behaviour, not a pass/fail).
Exits non-zero if anything FAILed. The netincidentlab/frr-router image must exist
(deploy any netincidentlab lab once and it gets built).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

LAB = "unpriv-sweep"
SRC = Path(__file__).resolve().parent / "lab"
# Bind paths go to the host's Docker daemon, so the lab must live on a path
# that is the same inside and outside this container: next to LABS_DIR, but
# not in it (so it doesn't show up in the netincidentlab UI).
LABS_DIR = Path(os.environ.get("LABS_DIR", "/var/lib/netincidentlab/labs"))
DEST = LABS_DIR.parent / "sweep" / LAB
TOPO = DEST / "topology.clab.yml"

results: list[tuple[str, str, str, str]] = []  # (section, status, name, detail)
section = ""


def sh(*args: str, timeout: float = 120) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out.strip() + "\n(timed out)"


def ex(node: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
    """Run a shell command inside a lab node."""
    return sh("docker", "exec", f"clab-{LAB}-{node}", "sh", "-c", cmd, timeout=timeout)


def pid(node: str) -> str:
    return sh("docker", "inspect", "-f", "{{.State.Pid}}", f"clab-{LAB}-{node}")[1]


def ns(node: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
    """Run a command in a node's network namespace from here (how netincidentlab captures)."""
    return sh("nsenter", "-t", pid(node), "-n", "sh", "-c", cmd, timeout=timeout)


def record(status: str, name: str, detail: str = "") -> None:
    results.append((section, status, name, detail))
    line = f"  {status:<4} {name}"
    if detail and status != "PASS":
        line += "\n" + "\n".join("         " + l for l in detail.strip().splitlines()[-8:])
    print(line, flush=True)


def check(name: str, ok: bool, detail: str = "") -> bool:
    record("PASS" if ok else "FAIL", name, detail)
    return ok


def info(name: str, detail: str) -> None:
    record("INFO", name, detail)


def wait(fn, timeout: float, step: float = 1.0):
    """Call fn() until it returns something truthy or timeout; returns (value, seconds)."""
    t0 = time.time()
    while True:
        v = fn()
        if v or time.time() - t0 > timeout:
            return v, round(time.time() - t0, 1)
        time.sleep(step)


def pings(src: str, dst: str, count: int = 1, extra: str = "") -> bool:
    rc, _ = ex(src, f"ping -c{count} -W2 {extra} {dst}", timeout=count * 3 + 10)
    return rc == 0


def begin(name: str) -> None:
    global section
    section = name
    print(f"\n== {name}", flush=True)


# ---------------------------------------------------------------- deploy

def ensure_image() -> None:
    """Build netincidentlab/frr-router from images/ when it's missing or out of date,
    the way netincidentlab's own deploy does (app/clab.ensure_images). Plain
    `containerlab deploy` doesn't, and a stale image tests old code."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.clab import IMAGES_DIR, SRC_LABEL, _src_hash
    image, src = "netincidentlab/frr-router:10.1.0", IMAGES_DIR / "frr-router"
    want = _src_hash(src)
    rc, have = sh("docker", "image", "inspect", image, "--format", "{{index .Config.Labels \"%s\"}}" % SRC_LABEL)
    if rc == 0 and have.strip() == want:
        return
    print(f"building {image} (its source changed) …", flush=True)
    rc, out = sh("docker", "build", "--label", f"{SRC_LABEL}={want}", "-t", image, str(src), timeout=900)
    if rc != 0:
        print(out)
        sys.exit(f"building {image} failed")


def deploy() -> None:
    ensure_image()
    if DEST.exists():
        sh("containerlab", "destroy", "-t", str(TOPO), "--cleanup", timeout=300)
        shutil.rmtree(DEST)
    DEST.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SRC, DEST)
    print(f"deploying {LAB} from {DEST} …", flush=True)
    import asyncio
    from app.clab import ensure_network
    asyncio.run(ensure_network())  # Docker before 29, like the app's own deploy
    rc, out = sh("containerlab", "deploy", "-t", str(TOPO), "--reconfigure", timeout=600)
    if rc != 0:
        print(out)
        sys.exit("deploy failed")


def destroy() -> None:
    sh("containerlab", "destroy", "-t", str(TOPO), "--cleanup", timeout=300)
    shutil.rmtree(DEST, ignore_errors=True)


# ---------------------------------------------------------------- checks

def t_setup() -> None:
    begin("Setup: devices really are unprivileged")
    rc, out = sh("docker", "ps", "-a", "--filter", f"label=containerlab={LAB}", "--format", "{{.Names}}")
    names = out.split()
    want = len(yaml.safe_load(TOPO.read_text())["topology"]["nodes"])
    running = sh("docker", "ps", "--filter", f"label=containerlab={LAB}", "-q")[1].split()
    check(f"all {want} devices are running", len(names) == want == len(running), out)
    rc, out = sh("docker", "inspect", "-f", "{{.Name}} {{.HostConfig.Privileged}} {{.HostConfig.CapAdd}}", *names)
    priv = [l for l in out.splitlines() if " true " in l]
    check("none of them is privileged", not priv and rc == 0, "\n".join(priv) or out)
    rc, out = ex("r1", "sysctl -w net.ipv4.ip_forward=0 2>&1; cat /proc/sys/net/ipv4/ip_forward")
    check("/proc/sys is read-only (forwarding comes from the topology's sysctls)",
          out.strip().endswith("1") and "ip_forward" in out, out)
    rc, out = ex("r1", "ls /dev | wc -l")
    info("/dev entries in a node (host disks hidden)", out)


def t_l2() -> None:
    begin("Layer 2: STP loop, VLANs, dumb switch")
    ok, secs = wait(lambda: pings("h1", "10.10.0.2"), 60)
    check(f"h1 → h2 across the switch loop, VLAN 10 (up after {secs}s)", ok)
    stp = {s: ex(s, 'switch -c "show spanning-tree"')[1] for s in ("s1", "s2", "s3")}
    blocked = [f"{s}: {l.split()[0]}" for s, o in stp.items() for l in o.splitlines()
               if re.match(r"^eth\d+\s+\w+\s+BLK", l)]
    check("STP blocks exactly one port of the loop", len(blocked) == 1,
          "\n".join(blocked) + "\n" + stp["s3"])
    roots = [s for s, o in stp.items() if "This bridge is the root" in o]
    check("one root bridge", len(roots) == 1, str(roots))
    check("h1 ↛ h5 (same subnet, VLAN 20: isolated)", not pings("h1", "10.10.0.5"))
    rc, out = ex("s1", 'switch -c "show mac address-table"')
    mac = ex("h1", "cat /sys/class/net/eth1/address")[1].strip().replace(":", "")
    dotted = f"{mac[0:4]}.{mac[4:8]}.{mac[8:12]}"  # aabb.ccdd.eeff, as the switch shows it
    check("s1 learned h1's MAC on eth3, VLAN 10",
          re.search(rf"^\s*10\s+{dotted}\s+\S+\s+eth3", out, re.M) is not None, f"h1 = {dotted}\n{out}")
    ok, secs = wait(lambda: pings("h3", "10.20.0.4"), 30)
    check(f"dumb switch: h3 → h4 (after {secs}s)", ok)
    rc, out = ex("s4", 'switch -c "configure terminal"')
    check("dumb switch refuses configure terminal", "dumb" in out.lower() or "unmanaged" in out.lower(), out)

    # failover: cut whichever s1 loop port is forwarding toward h2 and time the recovery.
    # A device s2 heard from once and never again must be forgotten soon after (`start`):
    # Linux alone can keep sending frames the old way for up to 5 minutes.
    port, silent = "eth2", "02:00:00:00:00:99"
    ex("s2", f"bridge fdb add {silent} dev eth1 master dynamic vlan 10")
    known = lambda: silent in ex("s2", "bridge fdb show br br0")[1]  # noqa: E731
    had = known()
    ex("s1", f"ip link set {port} down")
    t0 = time.time()
    ok, secs = wait(lambda: pings("h1", "10.10.0.2"), 60)
    check(f"STP failover: s1 {port} down, h1 → h2 again after {secs}s", ok)
    gone, secs = wait(lambda: not known(), 20)
    check(f"after the failover, switches forget old paths ({secs}s later)", had and gone)
    ex("s1", f"ip link set {port} up")
    ok, secs = wait(lambda: pings("h1", "10.10.0.2"), 60)
    check(f"link back up, h1 → h2 after {secs}s", ok)
    now = lambda: ex("s2", "cat /sys/class/net/br0/bridge/topology_change /sys/class/net/br0/bridge/ageing_time")[1].split()  # noqa: E731
    wait(lambda: now()[:1] == ["0"], 60)
    check("once the topology is stable, switches remember devices for 5 min again", now() == ["0", "30000"], str(now()))


def t_l3() -> None:
    begin("Layer 3: BGP, static routes, IPv6, MTU, host tools")
    ok, secs = wait(lambda: "BGP state = Established" in ex("r1", 'vtysh -c "show ip bgp neighbors 10.0.12.2"')[1], 90, 2)
    check(f"BGP r1 ↔ r2 Established (after {secs}s)", ok)
    ok, secs = wait(lambda: re.search(r"^B>\*\s*10\.7\.0\.0/24", ex("r1", 'vtysh -c "show ip route bgp"')[1], re.M), 60, 2)
    check(f"r1 learned r2's static 10.7.0.0/24 via BGP (redistribute static, after {secs}s)", bool(ok),
          ex("r1", 'vtysh -c "show ip route"')[1])
    rc, out = ex("r2", "ip route show 10.7.0.0/24")
    check("r2's static route is in the kernel (zebra → netlink, unprivileged)", "via 10.0.23.3" in out, out)
    ok, secs = wait(lambda: pings("h6", "10.7.0.10"), 60)
    check(f"h6 → h7 end to end, BGP + static + default (after {secs}s)", ok)
    rc, out = ex("h6", "traceroute -n -w1 -q1 10.7.0.10", timeout=40)
    hops = re.findall(r"^\s*\d+\s+(\d+\.\d+\.\d+\.\d+)", out, re.M)
    check("traceroute shows r1, r2, r3, h7", hops == ["10.6.0.1", "10.0.12.2", "10.0.23.3", "10.7.0.10"], out)
    rc, out = ex("h6", "cat /sys/class/net/eth1/mtu")
    info("default link MTU (containerlab's default; set `mtu:` on a link for 1500)", out)
    check("1500-byte packet with DF crosses the 1500-MTU r2–r3 link (ping -s 1472 -M do)",
          pings("h6", "10.7.0.10", extra="-M do -s 1472"))
    rc, out = ex("h6", "ping -c2 -W2 -M do -s 1473 10.7.0.10")
    check("1501 bytes with DF is refused at r2 (frag needed, like a real MTU problem)",
          rc != 0 and re.search(r"(?i)frag needed|message too long|mtu", out) is not None, out)
    ok, secs = wait(lambda: pings("r1", "fd00:12::2"), 20)
    check(f"IPv6 r1 → r2 (after {secs}s)", ok)
    # tcpdump on a host: needs NET_RAW (Docker's default set)
    sh("docker", "exec", "-d", f"clab-{LAB}-h7", "sh", "-c",
       "timeout 15 tcpdump -lni eth1 -c1 icmp > /tmp/td.txt 2>&1")
    time.sleep(2)
    pings("h6", "10.7.0.10", count=2)
    time.sleep(1)
    rc, out = ex("h7", "cat /tmp/td.txt")
    check("tcpdump inside a host sees the ping", "ICMP echo request" in out, out)
    # netincidentlab's own capture: tcpdump from the netincidentlab container in r2's namespace
    p = subprocess.Popen(["nsenter", "-t", pid("r2"), "-n", "timeout", "15", "tcpdump", "-lni", "eth1", "-c1", "icmp"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(2)
    pings("h6", "10.7.0.10", count=2)
    out = p.communicate(timeout=20)[0]
    check("netincidentlab-style capture (nsenter + tcpdump) on r2 eth1", "ICMP echo request" in out, out)


def t_kernel() -> None:
    begin("Kernel features from inside an unprivileged router (needs modules on the host)")
    rc, out = ex("r2", "tc qdisc add dev eth2 root netem delay 50ms && tc qdisc show dev eth2")
    ok = check("netem from inside the node (tc qdisc … netem)", rc == 0 and "netem" in out, out)
    if ok:
        rc, out = ex("r2", "ping -c2 -W2 10.0.23.3")
        m = re.search(r"= [\d.]+/([\d.]+)/", out)
        check("…and it really delays (avg ≥ 45 ms)", bool(m) and float(m.group(1)) >= 45, out)
        ex("r2", "tc qdisc del dev eth2 root")
    rc, out = ns("r3", "tc qdisc add dev eth1 root netem loss 100% && tc qdisc show dev eth1")
    ok = check("netem from netincidentlab via nsenter (planned link actions)", rc == 0 and "netem" in out, out)
    if ok:
        check("…100% loss cuts r3 ↔ r2", not pings("r3", "10.0.23.2"))
        ns("r3", "tc qdisc del dev eth1 root")
    rc, out = ns("r3", "ip link set eth1 down && ip link show eth1 | grep -c 'state DOWN' ; ip link set eth1 up")
    check("shut / no shut a link from netincidentlab (ip link set down/up via nsenter)", out.strip().startswith("1"), out)
    for name, cmd in [
        ("VRF (ip link add … type vrf)", "ip link add sweep-vrf type vrf table 100 && ip link del sweep-vrf"),
        ("GRE tunnel", "ip link add sweep-gre type gre local 10.0.23.2 remote 10.0.23.3 ttl 64 && ip link del sweep-gre"),
        ("VXLAN (EVPN labs)", "ip link add sweep-vx type vxlan id 42 dstport 4789 dev eth2 && ip link del sweep-vx"),
        ("WireGuard", "ip link add sweep-wg type wireguard && ip link del sweep-wg"),
        ("bonding / LACP (802.3ad)", "ip link add sweep-bond type bond mode 802.3ad && ip link del sweep-bond"),
    ]:
        rc, out = ex("r2", cmd)
        check(name, rc == 0, out)
    rc, out = ex("r2", "ls /proc/sys/net/mpls 2>&1 | head -3")
    info("MPLS (needs net.mpls.* sysctls set in the topology; read-only at runtime)", out or "(none)")


def t_edge(online: bool) -> None:
    begin("Firewall and internet (netincidentlab firewall + Internet device)")
    ok, secs = wait(lambda: pings("h8", "100.64.0.1"), 30)
    check(f"inside → outside through the firewall: h8 → isp (after {secs}s)", ok)
    check("outside → inside is dropped: isp ↛ h8", not pings("isp", "10.8.0.10"))
    rc, out = ex("h8", "curl -s -m5 -o /dev/null -w '%{http_code}' http://100.64.0.1/")
    check("HTTP inside → outside (h8 → the Internet device's test page)", out.strip() == "200", out)
    rc, out = ex("isp", "curl -s -m5 -o /dev/null -w '%{http_code}' http://10.8.0.10/")
    check("HTTP outside → inside is dropped", out.strip() in ("000", ""), out)
    rc, out = ex("fw", 'firewall -c "show rules"')
    m = re.search(r"default deny\)\s+(\d+)", out)
    check("the firewall counted its drops (show rules)", bool(m) and int(m.group(1)) > 0, out)
    rc, out = ex("fw", 'firewall -c "show connections"')
    check("connection tracking visible (show connections), NATted to fw's outside address",
          rc == 0 and "source → 100.64.0.2" in out, out)
    rc, out = ex("fw", 'firewall -c "conf t" -c "port-forward outside tcp 8080 to 10.8.0.10 80" '
                       '-c "rule 20 allow tcp from outside to inside port 80"')
    rc, out = ex("isp", "curl -s -m5 -o /dev/null -w '%{http_code}' http://100.64.0.2:8080/")
    check("port forward: isp → fw:8080 → h8:80", out.strip() == "200", out)
    rc, out = ex("h8", "dig +short +time=2 +tries=1 isp.lab")
    check("DNS from the Internet device (isp.lab, works offline)", "100.64.0.1" in out, out)
    rc, out = ex("isp", "ip -4 route show default; ip -4 -br addr show eth0")
    check("isp has Docker's management network on eth0 (its way out)", "default via" in out and "eth0" in out, out)
    gw = re.search(r"default via (\S+)", out)
    if gw:  # Docker's gateway is this PC: the lab must not reach it (or the home network)
        check(f"the lab can't reach this PC / private addresses (h8 ↛ {gw.group(1)})",
              not pings("h8", gw.group(1)))
        rc, out = ex("isp", "internet status")
        m = re.search(r"blocked\s+(\d+) packets to private", out)
        check("…and the Internet device counted it (internet status)", bool(m) and int(m.group(1)) > 0, out)
        rc, out = ex("isp", f"ping -c1 -W2 {gw.group(1)}")
        check("the Internet device's own shell can't reach this PC either", rc != 0, out)
    if not online:
        info("internet checks", "skipped (--offline)")
        return
    rc, out = ex("isp", "ping -c1 -W3 1.1.1.1")
    if not check("isp itself reaches the internet", rc == 0, out):
        return
    ok, secs = wait(lambda: pings("h8", "1.1.1.1"), 20)
    check(f"h8 pings the internet: firewall NAT → isp NAT → Docker NAT (after {secs}s)", ok)
    rc, out = ex("h8", "nslookup example.com 2>&1 | tail -3")
    check("DNS for real names via the Internet device", "Address" in out, out)
    rc, out = ex("h8", "curl -sI -m10 http://example.com | head -1")
    check("HTTP to the internet from inside the lab", out.startswith("HTTP/"), out)


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", action="store_true", help="leave the lab running afterwards")
    ap.add_argument("--no-deploy", action="store_true", help="check an already deployed sweep lab")
    ap.add_argument("--offline", action="store_true", help="skip the checks that reach the internet")
    a = ap.parse_args()
    if not a.no_deploy:
        deploy()
    try:
        t_setup()
        t_l2()
        t_l3()
        t_kernel()
        t_edge(not a.offline)
    finally:
        if not a.keep and not a.no_deploy:
            print("\ndestroying the sweep lab …", flush=True)
            destroy()
    fails = [r for r in results if r[1] == "FAIL"]
    print(f"\n{sum(r[1] == 'PASS' for r in results)} passed, {len(fails)} failed, "
          f"{sum(r[1] == 'INFO' for r in results)} info")
    for s, _, n, _ in fails:
        print(f"  FAIL [{s}] {n}")
    if os.environ.get("SWEEP_JSON"):
        Path(os.environ["SWEEP_JSON"]).write_text(json.dumps(results, indent=1))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
