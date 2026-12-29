"""Tests for the layer 3 side of the switch CLI. Run inside a running layer 3
netincidentlab switch (made with the builder, type "Layer 3", OSPF mode):

  docker cp images/frr-router/tests/test_l3switch.py clab-<lab>-s1:/tmp/
  docker exec clab-<lab>-s1 python3 /tmp/test_l3switch.py

Adds VLAN 99 + interface vlan99 and removes them again; briefly turns
`ip routing` off and back on. Prints each check; exits non-zero on failure.
"""
import os
import pty
import re
import select
import subprocess
import sys
import time

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail[-700:]}"))
    if not cond:
        failures += 1


def sw(*cmds):
    args = ["switch"]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def forwarding():
    """"1" when the switch routes. Unprivileged labs keep ip_forward at 1 (read-only
    /proc/sys) and `no ip routing` adds a blackhole policy rule instead."""
    fwd = open("/proc/sys/net/ipv4/ip_forward").read().strip()
    rule = "blackhole" in subprocess.run(["ip", "rule"], capture_output=True, text=True).stdout
    return "1" if fwd == "1" and not rule else "0"


print("show")
rc, out = sw("show running-config")
check("running-config has `ip routing`", "\nip routing\n" in out, out)
check("running-config shows SVIs with addresses", re.search(r"interface vlan\d+\n ip address", out) is not None, out)
check("running-config includes the routing (router ospf)", "router ospf" in out, out)
check("no FRR boilerplate leaks", "frr version" not in out and "domainname" not in out, out)
rc, out = sw("sh ip int br")
check("show ip interface brief", "IP-Address" in out and re.search(r"^vlan\d+\s+\d+\.\d+", out, re.M), out)
rc, out = sw("show ip route")
check("show ip route (from FRR)", "Codes:" in out, out)
rc, out = sw("sh ip ospf nei")
check("show ip ospf neighbor (abbreviated, from FRR)", "Neighbor ID" in out, out)

print("configure")
rc, out = sw("conf t", "interface vlan 99", "ip address 10.99.99.1 255.255.255.0", "end", "show running-config")
check("interface vlan 99 + dotted mask -> /24", "interface vlan99\n ip address 10.99.99.1/24" in out, out)
rc, out = sw("show ip interface brief")
check("vlan99 is up/down (VLAN 99 doesn't exist yet)", re.search(r"^vlan99\s+10\.99\.99\.1.*up\s+down$", out, re.M), out)
rc, out = sw("conf t", "vlan 99", "end", "conf t", "int vlan99", "shutdown", "end", "show ip interface brief")
check("shutdown on an SVI -> administratively down",
      re.search(r"^vlan99\s.*administratively down", out, re.M) is not None, out)
rc, out = sw("conf t", "interface eth2", "ip address 10.5.5.1 255.255.255.0")
check("ip address on a switch port is refused", "L2 links" in out and rc == 1, out)
rc, out = sw("conf t", "router ospf", "network 10.99.99.0/24 area 0", "end", "show running-config")
check("router ospf sub-mode passes through", "network 10.99.99.0/24 area 0" in out, out)
rc, out = sw("conf t", "no ip routing")
check("no ip routing turns forwarding off", forwarding() == "0", forwarding())
rc, out = sw("conf t", "ip routing")
check("ip routing turns it back on", forwarding() == "1", forwarding())

print("interactive")
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/sh", ["sh", "-c", "exec switch"])


def read_until(pattern, timeout=6.0):
    """Read until the output ends in `pattern` and has gone quiet. Not at the first match: the prompt
    also shows up halfway, whenever the line being typed is redrawn."""
    out, end = "", time.time() + timeout
    while time.time() < end:
        if select.select([fd], [], [], 0.3)[0]:
            try:
                out += os.read(fd, 65536).decode(errors="replace")
            except OSError:
                break
        elif re.search(pattern, out):
            break
    return out


def send(line, pattern=r"\n[^\n]*#$"):
    os.write(fd, line.encode() + b"\r")
    return read_until(pattern)


out = read_until(r"#$")
check("banner mentions layer 3", "Layer 3 switch" in out, out)
out = send("conf t")
out = send("router ospf")
check("router ospf -> (config-router)# prompt", "(config-router)#" in out, out)
out = send("do sh ip ospf nei")
check("do from router mode", "Neighbor ID" in out, out)
out = send("interface vlan 99")
check("interface from router mode -> (config-if)#", "(config-if)#" in out, out)
out = send("end")
os.write(fd, b"exit\r")
read_until(r"$^", 2)
_, status = os.waitpid(pid, 0)
check("exits cleanly", os.waitstatus_to_exitcode(status) == 0, status)

print("putting things back")
sw("conf t", "router ospf", "no network 10.99.99.0/24 area 0", "exit", "no interface vlan99", "no vlan 99", "end")
rc, out = sw("show running-config")
check("restored", "vlan99" not in out and "vlan 99" not in out and "10.99.99" not in out, out)
rc, out = sw("conf t", "interface vlan 99", "end", "show running-config")
check("a deleted SVI comes back empty", "interface vlan99\n!" in out and "10.99.99" not in out and "shutdown" not in out, out)
sw("conf t", "no interface vlan99", "end")

print("\nall good" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
