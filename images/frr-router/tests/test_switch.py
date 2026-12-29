"""Tests for the switch CLI. Run inside a running managed netincidentlab switch:

  docker cp images/frr-router/tests/test_switch.py clab-<lab>-s1:/tmp/
  docker exec clab-<lab>-s1 python3 /tmp/test_switch.py

Uses the switch's last port for config changes and puts it back afterwards.
Not copied into the image. Prints each check; exits non-zero on failure.
"""
import json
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
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail[-600:]}"))
    if not cond:
        failures += 1


def sw(*cmds):
    args = ["switch"]
    for c in cmds:
        args += ["-c", c]
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def bridge_vlans(port):
    out = json.loads(subprocess.run(["bridge", "-j", "vlan", "show", "dev", port],
                                    capture_output=True, text=True).stdout or "[]")
    return {v["vlan"]: v.get("flags", []) for e in out for v in e.get("vlans", [])}


ports = sorted((p for p in os.listdir("/sys/class/net") if re.match(r"^eth\d+$", p)),
               key=lambda p: int(p[3:]))
PORT = ports[-1]
state = json.load(open("/run/netincidentlab/switch.json"))
orig = state["ports"].get(PORT, {})
print(f"switch {state['hostname']}, testing on {PORT} (was {orig.get('mode')} {orig.get('access')})")

print("scripted (switch -c)")
rc, out = sw("show running-config")
check("show running-config", rc == 0 and f"hostname {state['hostname']}" in out and "interface eth1" in out, out)
rc, out = sw("sh vl br")
check("abbreviations: sh vl br", rc == 0 and "VLAN Name" in out, out)
rc, out = sw("show valn")
check("typo fails (exit 1)", rc == 1 and "Invalid input" in out, out)
rc, out = sw("co")
check("`co` is ambiguous (configure / copy)", "Ambiguous" in out, out)
rc, out = sw("show")
check("`show` alone is incomplete", "Incomplete" in out, out)
rc, out = sw("conf t", "vlan 99", "name TESTING", "end", "show vlan brief")
check("create + name a VLAN", "TESTING" in out and re.search(r"^99\s", out, re.M), out)
rc, out = sw("conf t", f"int {PORT}", "sw mo acc", "sw acc vlan 99", "end", "show running-config")
check(f"move {PORT} to VLAN 99 (running-config)", f"interface {PORT}\n" in out and "switchport access vlan 99" in out, out)
check(f"{PORT} really in VLAN 99 on the bridge", "PVID" in bridge_vlans(PORT).get(99, []), bridge_vlans(PORT))
rc, out = sw("conf t", f"int {PORT}", "sw mo trunk", "sw trunk allowed vlan 10,99", "end", "show interfaces trunk")
check("trunk with allowed list", re.search(rf"^{PORT}\s+10,99$", out, re.M) is not None, out)
check("trunk carries tagged VLAN 99 on the bridge", 99 in bridge_vlans(PORT) and "PVID" not in bridge_vlans(PORT)[99],
      bridge_vlans(PORT))
rc, out = sw("conf t", f"int {PORT}", "shutdown", "end", "show interfaces status")
check("shutdown -> disabled", re.search(rf"^{PORT}\s.*disabled", out, re.M) is not None, out)
rc, out = sw("show mac address-table")
check("mac table renders", "Mac Address Table" in out, out)
rc, out = sw("show spanning-tree")
check("spanning tree renders", "Root ID" in out and "Interface" in out, out)

print("interactive (a real terminal)")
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
check("banner + prompt", "Learning mode" in out and re.search(r"\w+#$", out), out)
out = send("show valn")
check("typo: caret + did you mean", "^" in out and "Invalid input" in out and "show vlan" in out, out)
out = send("show ?")
check("`show ?` lists what can follow", "running-config" in out and "spanning-tree" in out, out)
out = send("switchport mode access")
check("config command at main prompt: tip", "configure terminal" in out, out)
out = send("conf t")
check("config prompt", "(config)#" in out, out)
out = send("show vlan")
check("show in config mode: `do` tip", "do show vlan" in out, out)
out = send("do sh vlan br")
check("do works", "VLAN Name" in out, out)
out = send(f"int {PORT}")
check("interface prompt", "(config-if)#" in out, out)
out = send("switchport mode acess")
check("typo in config-if: did you mean", "switchport mode access" in out, out)
out = send("vlan 98")
check("config command from config-if leaves it", "(config-vlan)#" in out, out)
out = send("end")
out = send("write memory")
check("write memory: saving-off tip", "Saving is switched off" in out, out)
os.write(fd, b"exit\r")
read_until(r"$^", 2)
_, status = os.waitpid(pid, 0)
check("exits cleanly", os.waitstatus_to_exitcode(status) == 0, status)

print("putting things back")
restore = ["conf t", "no vlan 99", "no vlan 98", f"int {PORT}", "no shutdown", "no sw trunk allowed vlan",
           f"sw mo {orig.get('mode', 'access')}"]
if orig.get("mode", "access") == "access":
    restore.append(f"sw acc vlan {orig.get('access', 1)}")
rc, out = sw(*restore, "end")
rc, out = sw("show running-config")
check("restored", "vlan 99" not in out, out)

print("\nall good" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
