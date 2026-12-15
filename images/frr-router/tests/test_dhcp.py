"""Tests for netincidentlab's DHCP server and relay (learn/dhcp.py) and its Classic CLI
commands. Run inside any running netincidentlab/frr-router router:

  docker cp images/frr-router/tests/test_dhcp.py clab-ospf-triangle-r1:/tmp/
  docker exec clab-ospf-triangle-r1 python3 /tmp/test_dhcp.py

Not copied into the image. Prints each check; exits non-zero on failure.
The live part makes a veth pair inside the router (plt-srv 10.99.0.1/24 for the
server, plt-cli for a udhcpc client whose script only records what it got), then
removes it. The router's own DHCP config is saved first and put back at the end.
"""
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time

sys.path.insert(0, "/usr/local/lib/netincidentlab/learn")
import dhcp  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    if not cond:
        failures += 1


def sh(*args, timeout=30):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def cl(*cmds):
    args = ["classic"]
    for c in cmds:
        args += ["-c", c]
    return sh(*args, timeout=60)


print("addresses and ranges")
m = dhcp.empty()
dhcp.exclude(m, "10.1.1.1", "10.1.1.9")
dhcp.exclude(m, "10.1.1.50", None)
check("ranges skip exclusions", dhcp.ranges(m, "10.1.1.0/24") ==
      [("10.1.1.10", "10.1.1.49"), ("10.1.1.51", "10.1.1.254")], dhcp.ranges(m, "10.1.1.0/24"))
check("pool size", dhcp.pool_size(m, "10.1.1.0/24") == (254, 244), dhcp.pool_size(m, "10.1.1.0/24"))
dhcp.exclude(m, "10.1.1.1", "10.1.1.9")
check("same exclusion twice: kept once", m["excluded"].count(["10.1.1.1", "10.1.1.9"]) == 1, m["excluded"])
for bad, why in [(lambda: dhcp.exclude(m, "10.1.1.9", "10.1.1.1"), "backwards range"),
                 (lambda: dhcp.exclude(m, "10.1.1.77", None, no=True), "removing an unknown exclusion"),
                 (lambda: dhcp.set_network(m, "A", "10.1.1.5", 24), "host bits set"),
                 (lambda: dhcp.set_network(m, "A", "10.1.1.0", 31), "too small"),
                 (lambda: dhcp.set_lease(m, "A", 0), "lease 0"),
                 (lambda: dhcp.set_lease(m, "A", 0, 0, 1), "lease under 2 minutes"),
                 (lambda: dhcp.pool(m, "bad name;x"), "odd pool name")]:
    try:
        bad()
        check(f"refused: {why}", False, "accepted")
    except dhcp.Refused:
        check(f"refused: {why}", True)
dhcp.set_network(m, "A", "10.1.1.0", 24)
try:
    dhcp.set_network(m, "B", "10.1.0.0", 16)
    check("refused: overlapping pools", False, "accepted")
except dhcp.Refused as e:
    check("refused: overlapping pools", "Pool A" in str(e), str(e))
check("lease text", dhcp.lease_text(86400) == "1 day" and dhcp.lease_text(5400) == "1 hour, 30 minutes"
      and dhcp.lease_text(None) == "infinite", [dhcp.lease_text(x) for x in (86400, 5400, None)])
check("MAC dotted", dhcp.mac_dotted("aa:c1:ab:1f:d3:61") == "aac1.ab1f.d361")

print("reading a startup file")
r = dhcp.Lines(model=dhcp.empty(), dry=True)
for line in """ip dhcp excluded-address 10.2.2.1 10.2.2.9
!
ip dhcp pool OFFICE
 network 10.2.2.0 255.255.255.0
 default-router 10.2.2.1
 dns-server 10.2.2.1 10.9.9.9
 domain-name lab.local
 lease 0 4
!
interface GigabitEthernet0/2
 ip helper-address 10.0.12.1
interface eth4
 ip helper-address 10.0.12.1
 ip helper-address 10.0.13.1""".splitlines():
    r.run(line)
p = r.m["pools"]["OFFICE"]
check("pool read", p["network"] == "10.2.2.0/24" and p["routers"] == ["10.2.2.1"]
      and p["dns"] == ["10.2.2.1", "10.9.9.9"] and p["domain"] == "lab.local" and p["lease"] == 4 * 3600, p)
check("helpers read (classic and Linux names)", r.m["helpers"] == {"eth3": ["10.0.12.1"],
                                                                   "eth4": ["10.0.12.1", "10.0.13.1"]}, r.m["helpers"])
top, per = dhcp.config_lines(r.m)
check("written back the classic way", "ip dhcp excluded-address 10.2.2.1 10.2.2.9" in top
      and " network 10.2.2.0 255.255.255.0" in top and " lease 0 4" in top and " dns-server 10.2.2.1 10.9.9.9" in top
      and per["eth4"] == ["ip helper-address 10.0.12.1", "ip helper-address 10.0.13.1"], (top, per))
for bad in ["network 10.2.2.0 255.255.255.0", "ip helper-address 10.0.0.1", "ip dhcp pool A B", "domain-name a,b"]:
    try:
        dhcp.Lines(model=dhcp.empty(), dry=True).run(bad)
        check(f"refused out of context: {bad}", False, "accepted")
    except (dhcp.Refused, ValueError):
        check(f"refused out of context: {bad}", True)

print("dnsmasq config")
conf = dhcp.render(r.m, addrs={"eth3": ["10.2.2.1/24"], "eth4": []})
check("range after exclusions", "dhcp-range=set:p0,10.2.2.10,10.2.2.254,255.255.255.0,14400" in conf, conf)
check("router and DNS only as configured", "dhcp-option=tag:p0,option:router,10.2.2.1\n" in conf
      and "option:dns-server,10.2.2.1,10.9.9.9" in conf, conf)
check("relay from the interface's address", "dhcp-relay=10.2.2.1,10.0.12.1" in conf, conf)
check("no relay from an interface without an address", conf.count("dhcp-relay") == 1, conf)
check("DNS switched off", "\nport=0\n" in conf, conf)
r.run("ip dhcp pool OFFICE")
r.run(" no default-router")
check("no default-router: none sent", "option:router\n" in dhcp.render(r.m, addrs={}), dhcp.render(r.m, addrs={}))
full = dhcp.empty()
dhcp.exclude(full, "10.3.3.1", "10.3.3.254")
dhcp.set_network(full, "FULL", "10.3.3.0", 24)
check("a full pool still claims its network", "10.3.3.0,static" in dhcp.render(full, addrs={}), dhcp.render(full, addrs={}))
check("nothing configured: nothing to run", dhcp.render(dhcp.empty(), addrs={}) == "")

# ---------- live ----------
print("live: server, client, shows")
saved = None
if os.path.exists(dhcp.MODEL):
    saved = dhcp.MODEL + ".test-backup"
    shutil.copy(dhcp.MODEL, saved)
GOT = "/tmp/plt-dhcp-got"
SCRIPT = "/tmp/plt-udhcpc.sh"
with open(SCRIPT, "w") as f:
    f.write(f'#!/bin/sh\n[ "$1" = bound ] && echo "ip=$ip mask=$mask router=$router dns=$dns" > {GOT}\nexit 0\n')
os.chmod(SCRIPT, 0o755)
sh("ip", "link", "del", "plt-srv")
sh("ip", "link", "add", "plt-srv", "type", "veth", "peer", "name", "plt-cli")
sh("ip", "addr", "add", "10.99.0.1/24", "dev", "plt-srv")
sh("ip", "link", "set", "plt-srv", "up")
sh("ip", "link", "set", "plt-cli", "up")


def lease(tries=4):
    if os.path.exists(GOT):
        os.remove(GOT)
    sh("udhcpc", "-i", "plt-cli", "-n", "-q", "-t", str(tries), "-T", "2", "-s", SCRIPT, "-x", "hostname:pltc",
       timeout=40)
    try:
        with open(GOT) as f:
            return dict(kv.split("=", 1) for kv in f.read().split())
    except OSError:
        return {}


try:
    model = dhcp.load()
    model["pools"].pop("PLTEST", None)
    dhcp.save(model)
    rc, out = cl("conf t", "ip dhcp excluded-address 10.99.0.1 10.99.0.19", "ip dhcp pool PLTEST",
                 "network 10.99.0.0 255.255.255.0", "default-router 10.99.0.1", "dns-server 10.99.0.1", "lease 0 1")
    check("pool set up from the Classic CLI", rc == 0, out)
    check("server running", dhcp.running_pid() is not None, open(dhcp.LOG).read() if os.path.exists(dhcp.LOG) else "")
    got = lease()
    check("client gets the first free address", got.get("ip") == "10.99.0.20", got)
    check("client gets the gateway and DNS", got.get("router") == "10.99.0.1" and got.get("dns") == "10.99.0.1", got)
    rc, out = cl("show ip dhcp binding")
    check("show ip dhcp binding lists it", re.search(r"10\.99\.0\.20\s+\w{4}\.\w{4}\.\w{4}.*Automatic\s+pltc", out), out)
    rc, out = cl("show ip dhcp pool")
    check("show ip dhcp pool", "Pool PLTEST :" in out and "Lease time       : 1 hour" in out
          and "19 excluded" in out and "Leased           : 1" in out, out)
    rc, out = cl("show running-config")
    check("running-config has the pool", "ip dhcp pool PLTEST\n network 10.99.0.0 255.255.255.0\n default-router 10.99.0.1"
          in out and " lease 0 1" in out and "ip dhcp excluded-address 10.99.0.1 10.99.0.19" in out, out)
    rc, out = cl("conf t", "ip dhcp pool PLTEST", "no default-router")
    got = lease()
    check("no default-router: address but no gateway", got.get("ip") == "10.99.0.20" and not got.get("router"), got)
    cl("conf t", "ip dhcp pool PLTEST", "default-router 10.99.0.1")
    rc, out = cl("clear ip dhcp binding *")
    check("clear ip dhcp binding *", "10.99.0.20" not in cl("show ip dhcp binding")[1], out)
    cl("conf t", "ip dhcp excluded-address 10.99.0.20 10.99.0.254")
    got = lease(tries=2)
    check("pool full: no address", not got, got)
    check("pool full: the log says so", any("found no free address" in x for x in dhcp.unanswered()), dhcp.unanswered())
    cl("conf t", "no ip dhcp excluded-address 10.99.0.20 10.99.0.254", "ip dhcp pool PLTEST", "network 10.98.0.0 /24")
    got = lease(tries=2)
    check("pool for another network: no address", not got, got)
    check("no matching pool: the log says so", any("matched no pool" in x for x in dhcp.unanswered()), dhcp.unanswered())
    cl("conf t", "ip dhcp pool PLTEST", "network 10.99.0.0 255.255.255.0")
    got = lease()
    check("fixed: address again", got.get("ip", "").startswith("10.99.0."), got)

    print("relay")
    rc, out = cl("conf t", "int plt-srv")  # not a lab port: the Classic CLI refuses it
    check("Classic CLI only takes lab ports", rc == 1, out)
    rc, out = sh("dhcp", "-c", "interface plt-srv")
    check("dhcp -c refuses an unknown interface name", rc == 1, out)
    model = dhcp.load()
    dhcp.helper(model, "eth1", "10.0.12.9")
    dhcp.save(model)
    have = dhcp.iface_addrs().get("eth1")
    with open(dhcp.CONF) as f:
        conf = f.read()
    check("helper: relays from the interface's address", (f"dhcp-relay={have[0].split('/')[0]},10.0.12.9" in conf)
          if have else "dhcp-relay" not in conf, conf)
    rc, out = cl("show running-config interface gi0/0")
    check("helper shown under its interface", "ip helper-address 10.0.12.9" in out, out)
    rc, out = cl("conf t", "int gi0/0", "no ip helper-address 10.0.12.9")
    check("no ip helper-address", "eth1" not in dhcp.load()["helpers"], dhcp.load()["helpers"])

    print("Classic CLI refusals")
    rc, out = cl("conf t", "ip dhcp pool PLTEST", "network 10.99.0.5 255.255.255.0")
    check("network with host bits refused", rc == 1 and "did you mean 10.99.0.0 255.255.255.0" in out, out)
    rc, out = cl("conf t", "ip dhcp pool PLTEST", "lease 0")
    check("lease 0 refused", rc == 1 and "lease infinite" in out, out)
    rc, out = cl("conf t", "no ip dhcp pool NOSUCH")
    check("removing an unknown pool refused", rc == 1 and "no pool called NOSUCH" in out, out)
    rc, out = cl("conf t", "ip dhcp pool PLTEST", "do show ip dhcp pool")
    check("do show from the pool", "Pool PLTEST :" in out, out)

    print("console")
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("classic", ["classic"])

    def read_until(pattern, timeout=8.0):
        out, end = "", time.time() + timeout
        while time.time() < end:
            r_, _, _ = select.select([fd], [], [], 0.2)
            if r_:
                try:
                    out += os.read(fd, 65536).decode(errors="replace")
                except OSError:
                    break
                if re.search(pattern, re.sub(r"\x1b\[[0-9;]*m", "", out)):
                    break
        return re.sub(r"\x1b\[[0-9;]*m", "", out)

    def send(line, pattern=r"[#>]$", timeout=8.0):
        os.write(fd, line.encode() + b"\r")
        return read_until(pattern, timeout)

    read_until(r">$")
    send("enable")
    send("conf t")
    out = send("network 10.99.0.0 255.255.255.0")
    check("pool command in config mode: tip", "ip dhcp pool NAME" in out, out)
    out = send("ip dhcp pool PLTEST")
    check("pool prompt", "(dhcp-config)#" in out, out)
    os.write(fd, b"?")
    out = read_until(r"#$")
    check("? lists the pool settings", "default-router" in out and "dns-server" in out and "lease" in out, out)
    out = send("show ip dhcp binding")
    check("show in the pool: do tip", "do show ip dhcp binding" in out, out)
    out = send("int gi0/0")
    check("a config command leaves the pool", "(config-if)#" in out, out)
    out = send("end")
    out = send("clear ip dhcp binding *")
    out = send("show ip dhcp binding")
    check("empty bindings: tip", "Nothing leased yet" in out and "udhcpc -i eth1" in out, out)
    os.write(fd, b"exit\r")
    read_until(r"$^", 2)
    os.waitpid(pid, 0)
finally:
    sh("ip", "link", "del", "plt-srv")
    model = dhcp.load()
    model["pools"].pop("PLTEST", None)
    for x in (["10.99.0.1", "10.99.0.19"], ["10.99.0.20", "10.99.0.254"]):
        if x in model["excluded"]:
            model["excluded"].remove(x)
    if saved:
        with open(saved) as f:
            model = json.load(f)
        os.remove(saved)
    dhcp.save(model)
    for f in (GOT, SCRIPT):
        if os.path.exists(f):
            os.remove(f)
check("cleaned up", "plt-srv" not in sh("ip", "link")[1] and "PLTEST" not in json.dumps(dhcp.load()))

print("\nall good" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
