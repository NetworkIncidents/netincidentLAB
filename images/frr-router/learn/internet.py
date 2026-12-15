#!/usr/bin/env python3
"""netincidentlab Internet device: the lab's way out to the real internet.

Our router image with NETINCIDENTLAB_ROLE=internet. Unlike every other lab
device it keeps Docker's network (eth0), and it behaves like an ISP:

  eth1, eth2…       the lab's uplinks, one per site (each its own 100.64.n.0/24,
                    addresses from the topology). Sites reach each other's
                    100.64 addresses through here, like on the real internet
  NAT               lab traffic leaves through eth0 as this PC (Docker's NAT)
  DNS               dnsmasq on the lab side answers lookups (it asks this
                    PC's resolver); `isp.lab` always answers with eth1's own
                    address, so DNS can be tested offline
  web               a small page on eth1 (`curl http://<its address>`)
  blocked           traffic to private ranges (10/8, 172.16/12, 192.168/16,
                    100.64/10, link-local, …) never leaves eth0, from the lab
                    or from this device's own shell, so a lab can't reach
                    your home network or this PC; and
                    nothing from eth0 gets in except replies

  internet init     container start: firewall + NAT rules, DNS, web page
  internet status   what it's doing (the console shows this, then a shell)
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys

PRIVATE = ("0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, "
           "192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4")
WEB = "/run/netincidentlab/www"
TIP, RESET = "\033[36m", "\033[0m"

RULES = """
table inet netincidentlab_internet
delete table inet netincidentlab_internet
table inet netincidentlab_internet {{
  chain forward {{
    type filter hook forward priority filter; policy accept;
    oifname "eth0" ip daddr {{ {PRIVATE} }} counter drop comment "private"
    oifname "eth0" meta nfproto ipv6 counter drop comment "private"
    iifname "eth0" ct state established,related accept
    iifname "eth0" counter drop comment "inbound"
  }}
  chain input {{
    type filter hook input priority filter; policy accept;
    iifname "eth0" ct state established,related accept
    iifname "eth0" meta l4proto {{ icmp, ipv6-icmp }} accept
    iifname "eth0" counter drop comment "inbound"
  }}
  chain output {{
    type filter hook output priority filter; policy accept;
    # its own shell gets the same limits as the lab (Docker's DNS is 127.0.0.11, on lo),
    # except DNS to the resolvers Docker forwards to from inside this device (see dns_rule)
{dns}    oifname "eth0" ip daddr {{ {PRIVATE} }} counter drop comment "private"
  }}
}}
table ip netincidentlab_internet_nat
delete table ip netincidentlab_internet_nat
table ip netincidentlab_internet_nat {{
  chain postrouting {{
    type nat hook postrouting priority srcnat; policy accept;
    oifname "eth0" counter masquerade comment "nat"
  }}
}}
"""

PAGE = """<!doctype html><title>You reached the internet</title>
<h1>You reached the internet</h1>
<p>This page is served by the lab's Internet device. If you can read it from a
host in your lab, routing (and NAT, if you have a firewall) works all the way out.</p>
"""


def sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


def jcmd(*args: str):
    try:
        return json.loads(sh(*args).stdout or "null")
    except ValueError:
        return None


def upstream_dns(path: str = "/etc/resolv.conf") -> list[str]:
    """IPv4 resolvers Docker's DNS (127.0.0.11) forwards to from inside this device.

    Docker notes them as `# ExtServers: [...]`. `host(1.2.3.4)` entries are asked
    from the host's side and never pass this device's eth0; plain entries are asked
    from inside, so the private-range drop would block them (netincidentlab started with
    plain `docker run` on the default bridge passes e.g. Docker Desktop's
    192.168.65.7 down to the lab)."""
    try:
        text = open(path).read()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        m = re.match(r"#\s*ExtServers:\s*\[(.*)\]", line.strip())
        if m:
            for s in m.group(1).split():
                try:
                    if s.startswith("host(") or ipaddress.ip_address(s).version != 4:
                        continue
                except ValueError:
                    continue
                if s not in out:
                    out.append(s)
    return out


def dns_rule(servers: list[str]) -> str:
    if not servers:
        return ""
    return (f'    oifname "eth0" ip daddr {{ {", ".join(servers)} }} meta l4proto {{ udp, tcp }} '
            f'th dport 53 counter accept comment "upstream dns"\n')


def rules() -> str:
    return RULES.format(PRIVATE=PRIVATE, dns=dns_rule(upstream_dns()))


def init() -> int:
    r = subprocess.run(["nft", "-f", "-"], input=rules(), capture_output=True, text=True)
    if r.returncode:
        print(r.stderr, file=sys.stderr)
        return 1
    os.makedirs(WEB, exist_ok=True)
    with open(f"{WEB}/index.html", "w") as f:
        f.write(PAGE)
    # DNS for the lab: everything but eth0, picks up eth1 once the link exists
    subprocess.Popen(["dnsmasq", "--bind-dynamic", "--except-interface=eth0",
                      "--interface-name=isp.lab,eth1", "--local=/lab/", "--cache-size=500",
                      "--pid-file=/run/netincidentlab/dnsmasq.pid"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(["python3", "-m", "http.server", "80", "--directory", WEB],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def counters() -> dict[str, int]:
    out: dict[str, int] = {}
    for table in (["inet", "netincidentlab_internet"], ["ip", "netincidentlab_internet_nat"]):
        data = jcmd("nft", "-j", "list", "table", *table) or {}
        for item in data.get("nftables", []):
            rule = item.get("rule") or {}
            for e in rule.get("expr", []):
                if "counter" in e and rule.get("comment"):
                    out[rule["comment"]] = out.get(rule["comment"], 0) + e["counter"]["packets"]
    return out


def addrs(dev: str) -> list[str]:
    data = jcmd("ip", "-j", "-4", "addr", "show", "dev", dev) or []
    return [f"{a['local']}/{a['prefixlen']}" for e in data for a in e.get("addr_info", [])]


def status() -> int:
    c = counters()
    lab = [d for d in sorted(os.listdir("/sys/class/net")) if d.startswith("eth") and d != "eth0"]
    up = sh("ping", "-c", "1", "-W", "2", "1.1.1.1").returncode == 0
    print("Internet device: connects this lab to the real internet, through this PC.")
    for d in lab:
        print(f"  lab side   {d} {', '.join(addrs(d)) or '(no address)'}"
              + ("   point your network's default route here" if len(lab) == 1 else
                 "   a site: its default route points at this address"))
    if len(lab) > 1:
        print(f"  between    the {len(lab)} sites reach each other's 100.64 addresses through here, like the real "
              "internet; the private networks behind them only through a VPN")
    print(f"  uplink     eth0 {', '.join(addrs('eth0')) or '(none!)'} → Docker → this PC → the internet: "
          + ("reachable" if up else "NOT reachable (is this PC online?)"))
    first = (addrs(lab[0]) or ["?/"])[0].split("/")[0] if lab else "?"
    print(f"  DNS        {first} answers name lookups (`nslookup example.com {first}`); isp.lab is this device")
    print(f"  web        http://{first}/ shows a test page")
    print(f"  NAT        {c.get('nat', 0)} connections went out as this PC")
    print(f"  blocked    {c.get('private', 0)} packets to private addresses (your home network, this PC), "
          f"{c.get('inbound', 0)} unasked-for packets from outside")
    routes = [r for r in (jcmd("ip", "-j", "route") or []) if r.get("gateway") and r.get("dev") != "eth0"]
    if routes:
        for r in routes:
            print(f"  route back {r['dst']} via {r['gateway']}")
    else:
        print("  route back only to the networks it's plugged into, like a real ISP: anything else must be "
              "NATted on the way out (`nat masquerade outside` on a firewall)")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "console"
    if cmd == "init":
        return init()
    if cmd == "status":
        return status()
    status()
    print(f"{TIP}This is a Linux shell on the Internet device. `internet` shows the status again.{RESET}")
    os.execvp("sh", ["sh", "-l"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
