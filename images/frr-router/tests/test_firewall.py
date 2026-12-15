"""Tests for the firewall CLI (learn/firewall.py). Run inside a running netincidentlab
firewall, e.g. fw in the small-office lab:

  docker cp images/frr-router/tests/test_firewall.py clab-small-office-fw:/tmp/
  docker exec clab-small-office-fw python3 /tmp/test_firewall.py

Changes zones, rules, NAT and VPN peers, then puts the lab's startup config
back (`firewall boot`). Prints each check; exits non-zero on failure.
Live two-firewall VPN behaviour (tunnel up, encrypted, faults) is checked by
the VPN lab's incidents.
"""
import os
import pty
import re
import select
import subprocess
import sys
import time

failures = 0
STARTUP = "/etc/netincidentlab/firewall.conf"


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail[-700:]}"))
    if not cond:
        failures += 1


def fw(*cmds):
    args = ["firewall"]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def nft():
    return subprocess.run(["nft", "list", "ruleset"], capture_output=True, text=True).stdout


def interactive(lines, wait=1.5):
    """Type lines into the interactive CLI (learning tips only show there)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("firewall", ["firewall"])
    out = b""

    def read(t):
        nonlocal out
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try:
                    out += os.read(fd, 65536)
                except OSError:
                    return
    read(wait)
    for line in lines:
        os.write(fd, line.encode() + b"\r")
        read(wait)
    os.write(fd, b"end\r")  # back to the main prompt from any mode, then leave
    read(0.3)
    os.write(fd, b"exit\r")
    read(0.5)
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    return re.sub(r"\x1b\[[0-9;]*m", "", out.decode(errors="replace"))


try:
    print("show")
    rc, out = fw("show running-config")
    check("running-config has zones, rules, NAT", all(s in out for s in ("zone inside", "rule 10", "nat masquerade")), out)
    check("running-config includes the routing part (FRR)", "ip address" in out and "frr version" not in out, out)
    rc, out = fw("sh zon")
    check("show zones (abbreviated)", re.search(r"inside\s+eth\d", out) is not None, out)
    rc, out = fw("show rules")
    check("show rules: stateful and default rows", "stateful" in out and "default deny" in out, out)
    rc, out = fw("show nat")
    check("show nat", "masquerade" in out.lower() or "Source NAT" in out, out)
    rc, out = fw("show connections")
    check("show connections works unprivileged", rc == 0 and "connection" in out, out)
    rc, out = fw("show ip route")
    check("show ip route goes to FRR", "Codes:" in out, out)

    print("configure")
    rc, out = fw("conf t", "zone lab", "interface eth9")
    check("unknown interface is refused", rc != 0 and "doesn't exist" in out, out)
    rc, out = fw("conf t", "rule 77 allow tcp from inside to nowhere port 22")
    check("rule naming a missing zone is refused", rc != 0 and "doesn't exist" in out, out)
    rc, out = fw("conf t", "rule 77 allow tcp from inside to 192.0.2.0/24 port 8000-8080")
    check("rule with an address and a port range", rc == 0, out)
    check("…lands in nftables", 'ip daddr 192.0.2.0/24 tcp dport 8000-8080' in nft() and 'comment "rule 77"' in nft(), nft())
    rc, out = fw("conf t", "rule 77 deny icmp from any to any")
    check("same number replaces the rule", 'comment "rule 77"' in nft() and "192.0.2.0/24" not in nft(), nft())
    rc, out = fw("conf t", "no rule 77")
    check("no rule removes it", 'rule 77' not in nft(), nft())
    rc, out = fw("conf t", "rule 5 allow icmp from any to any port 3")
    check("a port needs tcp or udp", rc != 0, out)
    rc, out = fw("conf t", "port-forward outside tcp 2222 to 10.9.9.9 22", "do show nat")
    check("port-forward with a different inside port", "10.9.9.9:22" in out and "dnat to 10.9.9.9:22" in nft(), out)
    rc, out = fw("conf t", "no port-forward outside tcp 2222")
    check("no port-forward removes it", "10.9.9.9" not in nft(), nft())
    rc, out = fw("conf t", "no nat masquerade outside")
    check("no nat masquerade", "masquerade" not in nft(), nft())
    rc, out = fw("conf t", "nat masquerade outside")
    check("nat masquerade back", "masquerade" in nft(), nft())
    rc, out = fw("conf t", "zone inside", "exit", "zone spare", "end", "show zones")
    check("an empty zone is listed", re.search(r"spare\s+\(none\)", out) is not None, out)
    rc, out = fw("conf t", "no zone spare")
    check("no zone", rc == 0 and "spare" not in fw("show zones")[1], out)

    print("vpn (one firewall: the peer 192.0.2.50 doesn't exist, so the tunnel never comes up)")
    rc, out = fw("conf t", "vpn peer test1", "remote 192.0.2.50", "pre-shared-key Test-Key-1",
                 "local-network 10.250.1.0/24", "remote-network 10.250.2.5/24")
    check("vpn peer with all four settings", rc == 0, out)
    swan = lambda *a: subprocess.run(["swanctl", *a], capture_output=True, text=True).stdout
    check("strongSwan was started and has the connection", "test1:" in swan("--list-conns"), swan("--list-conns"))
    conf = open("/run/netincidentlab/swanctl.conf").read()
    check("networks are written as networks (10.250.2.5/24 → 10.250.2.0/24)",
          "local_ts = 10.250.1.0/24" in conf and "remote_ts = 10.250.2.0/24" in conf, conf)
    rc, out = fw("show running-config")
    check("running-config has the vpn peer", "vpn peer test1" in out and " pre-shared-key Test-Key-1" in out, out)
    rc, out = fw("show vpn")
    check("show vpn lists it, not up", re.search(r"test1\s+192\.0\.2\.50\s+(down|connecting)", out) is not None, out)
    check("IKE and ESP may reach the firewall", "udp dport { 500, 4500 }" in nft() and "esp" in nft(), nft())
    check("zones no longer match tunnel traffic", "meta ipsec missing" in nft() and "rt ipsec missing" in nft(), nft())
    rc, out = fw("conf t", "rule 88 allow from inside to vpn", "rule 89 allow from vpn to inside")
    check("rules to and from the vpn zone", rc == 0 and re.search(r'rt ipsec exists counter packets \d+ bytes \d+ accept comment "rule 88"', nft())
          and re.search(r'meta ipsec exists oifname .* accept comment "rule 89"', nft()), out + nft())
    rc, out = fw("conf t", "no rule 88", "no rule 89")
    rc, out = fw("conf t", "zone vpn")
    check("`zone vpn` is refused (built in)", rc != 0 and "built-in" in out, out)
    rc, out = fw("conf t", "vpn peer test1", "pre-shared-key abc")
    check("a too-short key is refused", rc != 0, out)
    rc, out = fw("conf t", "nat exempt vpn", "do show running-config")
    check("nat exempt vpn", "nat exempt vpn" in out and re.search(r'rt ipsec exists counter .*accept comment "nat exempt vpn"', nft()), out + nft())
    rc, out = fw("conf t", "no nat exempt vpn")
    check("no nat exempt vpn", "nat exempt vpn" not in nft(), nft())
    rc, out = fw("conf t", "vpn peer test2", "remote 192.0.2.51", "end", "show vpn")
    check("an incomplete peer is listed as incomplete", re.search(r"test2\s+192\.0\.2\.51\s+incomplete", out) is not None, out)
    check("…and not given to strongSwan", "test2" not in open("/run/netincidentlab/swanctl.conf").read())
    rc, out = fw("conf t", "vpn peer test1", "shutdown", "end", "show vpn")
    check("shutdown", re.search(r"test1\s+\S+\s+shutdown", out) is not None and "test1:" not in swan("--list-conns"), out)
    rc, out = fw("conf t", "no vpn peer test1", "no vpn peer test2", "end", "show vpn")
    check("no vpn peer", rc == 0 and "test1" not in out and "test1" not in swan("--list-conns"), out)

    print("learning tips (interactive)")
    out = interactive(["conf t", "vpn peer test3", "remote 192.0.2.52", "end", "show vpn"])
    check("a new vpn peer says what it needs", "needs four things" in out, out)
    check("show vpn says what an incomplete peer is missing", "missing pre-shared-key, local-network, remote-network" in out, out)
    fw("conf t", "no vpn peer test3")
    out = interactive(["conf t", "rule 1 allow from inside to outside",
                       "rule 2 deny tcp from inside to outside port 25", "end", "show rules", "sho rulz"])
    check("shadowed rule is pointed out", "can never match" in out, out)
    check("typo gets a did-you-mean", "Did you mean" in out, out)
    open("/run/netincidentlab/incident-live", "w").close()
    out = interactive(["show rules"])
    check("during an incident the tip only nudges", "never gets a hit" in out and "can never match" not in out, out)
    os.unlink("/run/netincidentlab/incident-live")
    out = interactive(["conf t", "zone dmz", "interface eth2"])
    check("moving an interface between zones says so", "moved from zone" in out, out)
finally:
    rc, out = subprocess.run(["firewall", "boot", STARTUP], capture_output=True, text=True).returncode, ""
    print("restored the startup config" if rc == 0 else "FAILED to restore the startup config")
    try:
        os.unlink("/run/netincidentlab/incident-live")
    except OSError:
        pass

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
