"""Tests for the Classic CLI router console (learn/classic.py). Run inside a running
netincidentlab/frr-router node of ospf-triangle (r1: eth1-eth3, OSPF up):

  docker cp images/frr-router/tests/test_classic.py clab-ospf-triangle-r1:/tmp/
  docker exec clab-ospf-triangle-r1 python3 /tmp/test_classic.py

Not copied into the image. Prints each check; exits non-zero on failure.
It adds Loopback9 and GigabitEthernet0/0.99 and removes them again.
"""
import os
import pty
import re
import select
import subprocess
import sys
import time

sys.path.insert(0, "/usr/local/lib/netincidentlab/learn")
import classic  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    if not cond:
        failures += 1


def cl(*cmds):
    args = ["classic"]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def frr(cmd):
    return subprocess.run(["vtysh", "-c", cmd], capture_output=True, text=True,
                          env={**os.environ, "NETINCIDENTLAB_PLAIN": "1"}).stdout


print("names")
for frr_n, cis in [("eth1", "GigabitEthernet0/0"), ("eth3", "GigabitEthernet0/2"),
                   ("eth2.10", "GigabitEthernet0/1.10"), ("loopback0", "Loopback0")]:
    check(f"{frr_n} is {cis}", classic.cisco(frr_n) == cis, classic.cisco(frr_n))
for tok, want in [("GigabitEthernet0/0", "eth1"), ("gi0/1", "eth2"), ("g0/2", "eth3"), ("Gig0/0.10", "eth1.10"),
                  ("lo0", "loopback0"), ("Loopback12", "loopback12"), ("eth2", "eth2"),
                  ("gi1/0", None), ("fa0/0", None), ("serial0/0", None)]:
    check(f"{tok} -> {want}", classic.frr_name(tok) == want, classic.frr_name(tok))
check("eth0 keeps its name", classic.cisco("eth0") == "eth0")
check("spaced names joined", classic.normalize("interface GigabitEthernet 0/0") == "interface GigabitEthernet0/0")
check("output names rewritten", classic.cisco_text("via 10.0.12.2, eth1, weight 1") == "via 10.0.12.2, GigabitEthernet0/0, weight 1")

print("rendering FRR's config")
sample = """frr version 10.1
frr defaults traditional
hostname r9
log stdout
ip forwarding
!
ip route 10.5.0.0/16 10.0.12.2
!
interface eth1
 description to r2
 ip address 10.0.12.1/24
 ip ospf cost 50
exit
!
interface eth3
 ip address 10.1.1.1/24
 ip address 10.1.2.1/24
 ip ospf passive
exit
!
router ospf
 ospf router-id 1.1.1.1
 network 10.0.0.0/8 area 0
exit
!
router bgp 65001
 network 10.1.0.0/16
exit
!
end
"""
out = classic.render(sample, live=False)
for want in ["hostname r9", "interface GigabitEthernet0/0", " description to r2", " ip address 10.0.12.1 255.255.255.0",
             " ip ospf cost 50", " ip address 10.1.2.1 255.255.255.0 secondary", "router ospf 1", " router-id 1.1.1.1",
             " network 10.0.0.0 0.255.255.255 area 0", " passive-interface GigabitEthernet0/2",
             " network 10.1.0.0 mask 255.255.0.0", "ip route 10.5.0.0 255.255.0.0 10.0.12.2", "end"]:
    check(f"render has {want.strip()!r}", want in out.splitlines(), out)
for gone in ["frr version", "log stdout", "ip forwarding", " ip ospf passive", "eth1", "exit"]:
    check(f"render drops {gone.strip()!r}", not any(l.startswith(gone) for l in out.splitlines()), out)

print("show commands")
rc, out = cl("show ip interface brief")
check("show ip interface brief", rc == 0 and re.search(r"GigabitEthernet0/0\s+10\.0\.12\.1\s+YES manual up\s+up", out), out)
rc, out = cl("show running-config")
check("running-config is classic", "router ospf 1" in out and "255.255.255.0" in out and "eth1" not in out, out)
rc, out = cl("show ip ospf neighbor")
check("OSPF neighbors on Gi ports", re.search(r"FULL/\S+\s+\d\d:\d\d:\d\d\s+10\.0\.12\.2\s+GigabitEthernet0/0", out), out)
rc, out = cl("show ip route")
check("route names rewritten", "GigabitEthernet0/" in out and ", eth" not in out and "Gateway of last resort" in out, out)
rc, out = cl("show ip protocols")
check("show ip protocols: ospf 1, wildcard", '"ospf 1"' in out and "0.255.255.255" in out, out)
rc, out = cl("sh int g0/0")
check("show interfaces Gi0/0", "GigabitEthernet0/0 is up, line protocol is up" in out, out)
rc, out = cl("show ip ospf interface brief")
check("ospf interface brief", re.search(r"^Gi0/0\s+1\s+0\s+10\.0\.12\.1/24", out, re.M), out)
rc, out = cl("show ip bogus")
check("unknown command fails", rc == 1 and "Invalid input" in out, out)

print("configuring")
rc, out = cl("conf t", "interface loopback 9", "ip address 9.9.9.9 255.255.255.255", "end")
check("Loopback9 created with a dotted mask", rc == 0 and "ip address 9.9.9.9/32" in frr("show running-config"), out)
rc, out = cl("conf t", "int gi0/0.99", "ip address 10.99.0.1 255.255.255.0")
check("subinterface without a VLAN refused", rc == 0 and "no VLAN yet" in out
      and "10.99.0.1" not in frr("show running-config"), out)
rc, out = cl("conf t", "int gi0/0.99", "encapsulation dot1Q 99", "ip address 10.99.0.1 255.255.255.0", "end")
link = subprocess.run(["ip", "-d", "link", "show", "eth1.99"], capture_output=True, text=True).stdout
check("subinterface with dot1Q 99", "vlan protocol 802.1Q id 99" in link and "10.99.0.1/24" in frr("show running-config"), link + out)
rc, out = cl("show running-config")
check("running-config shows the subinterface", "interface GigabitEthernet0/0.99\n encapsulation dot1Q 99" in out, out)
rc, out = cl("conf t", "int gi0/0.99", "ip address 10.99.1.1 255.255.255.0")
cfg = frr("show running-config")
check("a new address replaces the old one", "10.99.1.1/24" in cfg and "10.99.0.1/24" not in cfg, cfg)
rc, out = cl("conf t", "int gi0/0.99", "ip address 10.99.1.0 255.255.255.0")
check("network address refused", "network's own address" in out, out)
rc, out = cl("conf t", "router ospf 1", "network 9.9.9.9 0.0.0.0 area 0", "passive-interface lo9", "end")
cfg = frr("show running-config")
check("wildcard network + passive-interface", "network 9.9.9.9/32 area 0" in cfg
      and re.search(r"interface loopback9\n( .*\n)* ip ospf passive", cfg), cfg)
rc, out = cl("conf t", "ip route 10.77.0.0 255.255.0.0 10.0.12.2")
check("static route with a dotted mask", "ip route 10.77.0.0/16 10.0.12.2" in frr("show running-config"), out)
rc, out = cl("conf t", "ip route 10.77.0.1 255.255.0.0 10.0.12.2")
check("host bits in a route refused", "Inconsistent" in out, out)
rc, out = cl("conf t", "int gi0/0", "do show ip interface brief")
check("do works in config mode", "IP-Address" in out, out)
rc, out = cl("conf t", "int fa0/1")
check("unknown port refused", rc == 1 and "Invalid input" in out, out)
rc, out = cl("conf t", "int lo9", "ip ospf 1 area 0")
check("FRR's refusal shows (network + ip ospf area)", rc == 1 and "Please remove" in out, out)
# clean up
cl("conf t", "no ip route 10.77.0.0 255.255.0.0 10.0.12.2", "router ospf 1", "network 9.9.9.9 0.0.0.0 area 0",
   "no network 9.9.9.9 0.0.0.0 area 0", "exit", "no interface gi0/0.99", "no interface lo9")
cfg = frr("show running-config")
check("cleaned up", "9.9.9.9" not in cfg and "10.77." not in cfg and "eth1.99" not in cfg, cfg)
rc, out = cl("write memory")
check("write: saving is off", "Not saved" in out, out)

print("console")
pid, fd = pty.fork()
if pid == 0:
    os.execvp("classic", ["classic"])


def read_until(pattern, timeout=8.0):
    """Read until the output ends in `pattern` and has gone quiet. Not at the first match: the prompt
    also shows up halfway, whenever the line being typed is redrawn."""
    out, end = "", time.time() + timeout
    while time.time() < end:
        if select.select([fd], [], [], 0.3)[0]:
            try:
                out += os.read(fd, 65536).decode(errors="replace")
            except OSError:
                break
        elif re.search(pattern, re.sub(r"\x1b\[[0-9;]*m", "", out)):
            break
    return re.sub(r"\x1b\[[0-9;]*m", "", out)


def send(line, pattern=r"\n[^\n]*[#>]$", timeout=8.0):
    os.write(fd, line.encode() + b"\r")
    return read_until(pattern, timeout)


out = read_until(r">$")
check("starts in user mode", re.search(r"\w+>$", out) and "Classic CLI" in out, out)
out = send("conf t")
check("conf t needs enable", "type enable first" in out, out)
out = send("enable")
check("enable gives #", out.rstrip().endswith("#"), out)
os.write(fd, b"show ip o?")
out = read_until(r"ospf[\s\S]*show ip o$")
check("? answers at once and gives the line back", "ospf" in out and out.rstrip().endswith("show ip o"), out)
os.write(fd, b"\x15")
out = send("conf t")
check("config prompt", "(config)#" in out, out)
out = send("int gi0/0")
check("interface prompt", "(config-if)#" in out, out)
out = send("ip adress 10.0.12.1 255.255.255.0")
check("typo: caret and did-you-mean", "^" in out and "Did you mean" in out and "ip address 10.0.12.1" in out, out)
out = send("ip address 10.0.12.1 255.0.255.0")
check("bad mask explained", "all the 1 bits first" in out, out)
out = send("ip nat inside")
check("NAT tip", "firewall" in out, out)
out = send("show ip route")
check("show in config mode: do tip", "do show ip route" in out, out)
out = send("int gi0/0")
os.write(fd, b"\x1a")
out = read_until(r"[\r\n]\w+#$")
check("Ctrl-Z goes back to #", re.search(r"\w+#$", out.rstrip()) and "(config" not in out.splitlines()[-1], out)
out = send("end")
out = send("ping 10.0.12.2", r"Success rate[^\n]*\n[\s\S]*#$", 20)
check("ping: !!!!! and success rate", "!!!!!" in out and "Success rate is 100 percent (5/5)" in out, out)
os.write(fd, b"exit\r")
read_until(r"$^", 2)
_, status = os.waitpid(pid, 0)
check("exits cleanly", os.waitstatus_to_exitcode(status) == 0, status)

print("\nall good" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
