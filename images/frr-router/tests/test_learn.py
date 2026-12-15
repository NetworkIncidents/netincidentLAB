"""Tests for the learning shell. Run inside a running netincidentlab/frr-router node:

  docker cp images/frr-router/tests/test_learn.py clab-ospf-triangle-r1:/tmp/
  docker exec clab-ospf-triangle-r1 python3 /tmp/test_learn.py

Not copied into the image. Prints each check; exits non-zero on failure.
"""
import os
import pty
import re
import select
import sys
import time

sys.path.insert(0, "/usr/local/lib/netincidentlab/learn")
import advisor  # noqa: E402
import notes  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    if not cond:
        failures += 1


def text(lines):
    return "\n".join(lines)


print("notes")
for n in notes.NOTES:
    nodes = advisor.EXEC_NODES if n["node"] in advisor.EXEC_NODES else \
        ("config", "interface") if n["node"] == "any" else (n["node"],)
    # Values in a note's template are placeholders; fill in sample values.
    sample = []
    for kind, val in n["seq"]:
        if kind == "kw":
            sample.append(val)
        elif kind == "var":
            sample.append({"A.B.C.D": "10.0.0.1", "A.B.C.D/M": "10.0.0.0/24",
                           "IFNAME": "eth1", "WORD": "x1", "LINE...": "x1"}
                          .get(val, "10" if val.startswith("(") else "x1"))
    ok = any(r[0] < advisor.VALID for r in advisor.best(nodes, sample))
    check(f"exists in FRR: {n['cmd']}", n["seq"] is not None and ok,
          f"tried: {' '.join(sample)} in {nodes}")

print("advice")
cases = [
    ("typo", advisor.unknown("show ip ospf neihgbor", None), "show ip ospf neighbor"),
    ("typo in first word", advisor.unknown("shwo ip route", None), "show ip route"),
    ("typo + abbreviation", advisor.unknown("sh ip ospf nieghbor", None), "show ip ospf neighbor"),
    ("show in config mode -> do", advisor.unknown("show ip route", "config"), "do show ip route"),
    ("show in interface mode -> do", advisor.unknown("show ip ospf interface", "config-if"), "do show"),
    ("config cmd at main prompt", advisor.unknown("router ospf", None), "configure terminal"),
    ("interface cmd at main prompt", advisor.unknown("ip ospf passive", None), "interface <name>"),
    ("interface cmd under router ospf", advisor.unknown("ip ospf hello-interval 10", "config-router"),
     "interface <name>"),
    ("ospf cmd under interface", advisor.unknown("network 10.0.0.0/8 area 0", "config-if"), "router ospf"),
    ("nonsense word", advisor.unknown("banana", None), "isn't a command"),
    ("good prefix, bad next word", advisor.unknown("show ip ospf banana", None), "can't come next"),
    ("incomplete lists next words", advisor.incomplete("show ip", None), "ospf"),
    ("explain", advisor.unknown("explain show ip ospf neighbor", None), "Full"),
    ("explain abbreviated", advisor.unknown("explain sh ip ro", None), "routing table"),
    ("explain with typo", advisor.unknown("explain show ip ospf neihgbor", None), "neighbors"),
    ("explain no-form", advisor.unknown("explain no ip ospf passive", "config-if"), "undoes"),
    ("explain unknown-to-notes", advisor.unknown("explain show ip ospf database router", None), "database"),
    ("help topic", advisor.unknown("help neighbors", None), "show ip ospf neighbor"),
    ("help topic (British spelling)", advisor.unknown("help neighbours", None), "show ip ospf neighbor"),
    ("help routes", advisor.unknown("help routes", None), "show ip route"),
    ("help passive", advisor.unknown("help passive", "config-if"), "ip ospf passive"),
    ("do typo in config", advisor.unknown("do show ip ruote", "config"), "do show ip route"),
    ("exact word wins over abbreviation", advisor.unknown("show ip ospf neihgbor", None),
     "show ip ospf neighbor` ?"),
]
first5 = advisor.next_words(advisor.EXEC_NODES, ["show", "ip"])[0][:5]
cases += [
    ("common words first after `show ip`", [" ".join(first5)], "ospf"),
    ("common words first after `show ip` (2)", [" ".join(first5)], "route"),
]
for name, lines, want in cases:
    check(f"{name}: {want!r}", want in text(lines), text(lines))

t0 = time.time()
advisor.unknown("show ip ospf neihgbor", "config-router")
advisor.unknown("qwerty uiop", None)
check("fast enough (<1.5 s for two lookups)", time.time() - t0 < 1.5, f"{time.time() - t0:.2f}s")

print("live checks (run on a healthy, converged lab)")
import diagnose  # noqa: E402
check("healthy OSPF: no tips", diagnose.after("show ip ospf neighbor".split(), "") == [],
      diagnose.after("show ip ospf neighbor".split(), ""))
check("healthy interfaces: no tips", diagnose.after("show interface brief".split(), "") == [])
check("busybox ping failure is recognised",
      bool(diagnose.PING_FAILED.search("ping: sendto: Network unreachable")))
check("no route -> says so", "no route" in text(diagnose.ping_failed("192.0.2.7")))
# (its file only appears once a hello arrives, so check the process: a router
# with no OSPF neighbors never gets one)
check("hello watcher is running", "hellowatch.py" in os.popen("ps").read())

print("cisco habits")
import ios  # noqa: E402

P = ["lo", "eth1", "eth2"]
for line, want in [
    ("ip address 10.9.9.1 255.255.255.0", "ip address 10.9.9.1/24"),
    ("ip add 10.9.9.1 255.255.255.0 sec", "ip address 10.9.9.1/24"),
    ("no ip address 10.9.9.1 255.255.255.0", "no ip address 10.9.9.1/24"),
    ("network 10.0.0.0 0.255.255.255 area 0", "network 10.0.0.0/8 area 0"),
    ("net 10.1.1.5 0.0.0.255 a 0", "network 10.1.1.0/24 area 0"),
    ("network 10.1.1.1 0.0.0.0 area 0", "network 10.1.1.1/32 area 0"),
    ("network 10.0.0.0 255.0.0.0 area 0", "network 10.0.0.0/8 area 0"),
    ("router ospf 1", "router ospf"),
    ("ip ospf 1 area 0", "ip ospf area 0"),
    ("int lo0", "interface loopback0"),
    ("show interfaces eth1", "show interface eth1"),
    ("do sh interfaces", "do show interface"),
]:
    t = ios.translate(line, P)
    check(f"translate: {line}", bool(t) and t["line"] == want, t)
for line in ["ip address 10.9.9.1/24", "network 10.0.0.0/8 area 0", "router ospf", "interface eth1",
             "ip address 10.0.0.1 0.0.0.255", "show ip route", "network 10.9.9.0 mask 255.255.255.0"]:
    check(f"left alone: {line}", ios.translate(line, P) is None, ios.translate(line, P))
for line in ["interface GigabitEthernet0/0", "int g0/1", "interface eht1", "interface range eth1 - 2"]:
    t = ios.translate(line, P)
    check(f"refused with a note: {line}", bool(t) and t["line"] is None and t["note"], t)
t = ios.translate("interface eth1.10", P)
check("subinterface is created as VLAN 10", bool(t) and "vlan id 10" in " ".join(t["run"]), t)
for cmd, word in [("ip access-group 10 in", "firewall"), ("ip nat inside", "firewall"), ("line vty 0 4", "login"),
                  ("speed 100", "virtual"), ("router eigrp 1", "OSPF"), ("switchport mode access", "switch"),
                  ("show cdp neighbors", "CDP"), ("ip address 10.0.0.1 255.255.255.0", "ip address 10.0.0.1/24")]:
    check(f"tip: {cmd}", word in text(ios.tip(cmd) or []), ios.tip(cmd))
check("no tip for gibberish", ios.tip("foo bar") is None)
rows, _ = ios.answer("sh ip int br", None)
check("show ip interface brief: a row per port", rows[0].startswith("Interface") and
      any(r.startswith("eth1 ") for r in rows), rows)
check("show ip interface brief in config mode: says do", "do show ip interface brief" in
      text(ios.answer("sh ip int br", "config")[1:]))

print("end to end (real vtysh in a terminal)")
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/sh", ["sh", "-c", "exec vtysh"])  # through the wrapper, like a console


def read_until(pattern, timeout=8.0):
    out, end = "", time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                out += os.read(fd, 65536).decode(errors="replace")
            except OSError:
                break
            if re.search(pattern, out):
                # a rewritten line redraws the prompt before the command runs:
                # wait until the output has been quiet for a moment
                while select.select([fd], [], [], 0.5)[0]:
                    try:
                        out += os.read(fd, 65536).decode(errors="replace")
                    except OSError:
                        break
                return out
    return out


def send(line, pattern=r"# $"):
    os.write(fd, line.encode() + b"\r")
    return read_until(pattern)


start = read_until(r"# $")
check("banner shown before first prompt", "Learning mode" in start, start[-300:])
check("no FD-limit or vtysh.conf warnings", "stupidly" not in start and "Can't open" not in start, start)
out = send("show ip ospf neihgbor")
check("typo -> real error + tip", "% Unknown command" in out and "Did you mean" in out, out)
out = send("show ip ospf neighbor")
check("real command still works", "Neighbor ID" in out, out)
out = send("explain show ip route")
check("explain answers, no error line", "routing table" in out and "% Unknown" not in out, out)
out = send("configure terminal")
out = send("show ip route")
check("config mode: show -> do tip", "do show ip route" in out, out)
out = send("do show ip ospf neighbor")
check("do works", "Neighbor ID" in out, out)
out = send("interface eth1")
out = send("ip address 10.99.99.1 255.255.255.0")
check("dotted mask is rewritten, with a note", "ip address 10.99.99.1/24" in out and "/24" in out
      and "% Unknown" not in out, out)
check("the address is really there", "10.99.99.1/24" in os.popen("ip -o addr show eth1").read())
out = send("no ip address 10.99.99.1 255.255.255.0")
check("and removed again", "10.99.99.1" not in os.popen("ip -o addr show eth1").read(), out)
out = send("exit")
out = send("int g0/0")
check("Cisco port name refused with the real names", "(config)# " in out and "eth1" in out
      and "(config-if)" not in out, out)
out = send("end")
out = send("sh ip int br")
check("show ip interface brief answers", "IP-Address" in out and "% Unknown" not in out, out)
out = send("ping 127.0.0.1", r"packet loss[\s\S]*# $")
check("ping stops after 5", "5 packets transmitted" in out, out)
out = send("write memory")
check("write memory: saving-off tip", "Saving is switched off" in out, out)
os.write(fd, b"exit\r")
read_until(r"$^", 2)
_, status = os.waitpid(pid, 0)
check("exits cleanly", os.waitstatus_to_exitcode(status) == 0, status)

print("plain vtysh for scripts")
out = os.popen("vtysh -c 'show ip ospf neihgbor' 2>&1").read()
check("vtysh -c has no tips", "Did you mean" not in out and "Unknown command" in out, out)

print("\nall good" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
