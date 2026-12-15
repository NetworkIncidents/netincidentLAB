"""Tests for app/pcconsole.py, the PC console of lab hosts (ipconfig, ping,
tracert, nslookup, arp, route, netsh).

The first part needs only Python: output parsing on real lines from the host
image's tools. Give a running host container to also try the console on it
(read-only commands, plus a route added and deleted again):

  docker exec netincidentlab python3 tests/test_pcconsole.py
  docker exec netincidentlab python3 tests/test_pcconsole.py clab-<lab>-h1
"""
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import pcconsole as pc  # noqa: E402

ok = bad = 0


def check(name, cond, got=None):
    global ok, bad
    if cond:
        ok += 1
    else:
        bad += 1
        print(f"FAIL {name}" + (f": {got!r}" if got is not None else ""))


# ---------- helpers ----------
check("mask_of", pc.mask_of(24) == "255.255.255.0" and pc.mask_of(0) == "0.0.0.0")
check("plen_of", pc.plen_of("255.255.252.0") == 22)
try:
    pc.plen_of("255.0.255.0")
    check("plen_of refuses holes", False)
except pc.Refused:
    check("plen_of refuses holes", True)
check("dashes", pc.dashes("aa:c1:ab:73:27:0a") == "AA-C1-AB-73-27-0A")
lines = [pc.field(l, "x") for l in ("IPv4 Address", "Subnet Mask", "Default Gateway", "Host Name", "DNS Servers")]
check("field: colons line up", len({l.index(" : ") for l in lines}) == 1, lines)
check("field: dots end next to the colon", all(l[:l.index(" : ")].endswith(".") for l in lines), lines)
check("opt", pc.opt("/ALL") == "all" and pc.opt("-n") == "n" and pc.opt("10.1.1.1") is None)

# ---------- ping (iputils `ping -n -O`) ----------
t = pc.PingTally(32)
out = []
for l in ["PING 10.1.2.10 (10.1.2.10) 32(60) bytes of data.",
          "40 bytes from 10.1.2.10: icmp_seq=1 ttl=62 time=3.12 ms",
          "no answer yet for icmp_seq=2",
          "40 bytes from 10.1.2.10: icmp_seq=3 ttl=62 time=0.081 ms",
          "40 bytes from 10.1.2.10: icmp_seq=3 ttl=62 time=0.081 ms (DUP!)",
          "", "--- 10.1.2.10 ping statistics ---",
          "4 packets transmitted, 2 received, 50% packet loss, time 3004ms",
          "rtt min/avg/max/mdev = 0.081/1.600/3.120/1.519 ms"]:
    out += t.line(l)
out += t.missing()
check("ping header", out[1] == "Pinging 10.1.2.10 with 32 bytes of data:", out)
check("ping reply", "Reply from 10.1.2.10: bytes=32 time=3ms TTL=62" in out, out)
check("ping <1ms", "Reply from 10.1.2.10: bytes=32 time<1ms TTL=62" in out, out)
check("ping timeouts (seq 2 and the last one)", out.count("Request timed out.") == 2, out)
s = t.summary()
check("ping summary", "    Packets: Sent = 4, Received = 2, Lost = 2 (50% loss)" in s, s)

t = pc.PingTally(32)
r = t.line("PING example.com (104.20.23.154) 32(60) bytes of data.")
check("ping name header", r[1] == "Pinging example.com [104.20.23.154] with 32 bytes of data:", r)
r = t.line("From 10.1.1.20 icmp_seq=1 Destination Host Unreachable")
check("ping unreachable", r == ["Reply from 10.1.1.20: Destination host unreachable."] and t.unreach_self, r)
r = t.line("From 10.0.1.2 icmp_seq=2 Time to live exceeded")
check("ping ttl exceeded", r == ["Reply from 10.0.1.2: TTL expired in transit."], r)
r = t.line("From 10.1.1.1 icmp_seq=3 Frag needed and DF set (mtu = 1400)")
check("ping frag needed", r and r[0].startswith("Packet needs to be fragmented but DF set.") and "1400" in r[0], r)
check("unreachable replies aren't received", t.summary()[2].endswith("Received = 0, Lost = 3 (100% loss)"), t.summary())
t = pc.PingTally(32)
check("ping no route", t.line("ping: connect: Network is unreachable") and t.no_route)
t = pc.PingTally(32)
t.line("ping: nosuch.invalid: Name does not resolve")
check("ping name failure", t.name_failed == "nosuch.invalid", t.name_failed)
t = pc.PingTally(1472)
r = t.line("ping: local error: message too long, mtu=1500")
check("ping too big with -f", r and "1500" in r[0], r)

# ---------- tracert (busybox `traceroute -n -I`) ----------
check("trace hop", pc.trace_line(" 1  10.1.1.1  0.010 ms  0.005 ms  0.004 ms")
      == "  1   <1 ms    <1 ms    <1 ms    10.1.1.1", pc.trace_line(" 1  10.1.1.1  0.010 ms  0.005 ms  0.004 ms"))
check("trace slow hop", "12 ms" in pc.trace_line(" 2  10.0.1.2  12.3 ms  11.9 ms  *"))
check("trace timeout", pc.trace_line(" 3  *  *  *").endswith("Request timed out."))
check("trace !H", "reports: Destination host unreachable." in pc.trace_line(" 4  10.1.1.1  1.0 ms !H  *  *"))
check("trace header isn't a hop", pc.trace_line("traceroute to 10.1.1.1 (10.1.1.1), 30 hops max") is None)
m = pc.NAME_FAIL.match("traceroute: bad address 'nope.invalid'")
check("trace name failure", m and m.group(1) == "nope.invalid")

# ---------- nslookup (dig) ----------
d = pc.dig_parse(""";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1
;; flags: qr rd ra; QUERY: 1, ANSWER: 3, AUTHORITY: 0, ADDITIONAL: 1

;; ANSWER SECTION:
www.example.com.	300	IN	CNAME	example.com.
example.com.	300	IN	A	104.20.23.154
example.com.	300	IN	A	172.66.147.243

;; SERVER: 100.64.1.1#53(100.64.1.1)""")
check("dig answers", [x[2] for x in d["answers"]] == ["example.com", "104.20.23.154", "172.66.147.243"], d)
check("dig not authoritative", d["status"] == "NOERROR" and not d["aa"])
d = pc.dig_parse(";; ->>HEADER<<- opcode: QUERY, status: NXDOMAIN, id: 2\n;; flags: qr aa rd ra; QUERY: 1")
check("dig nxdomain", d["status"] == "NXDOMAIN" and d["aa"] and not d["answers"])
d = pc.dig_parse(";; connection timed out; no servers could be reached")
check("dig timeout", d["timeout"])

# ---------- Info (one INFO round trip) ----------
info = pc.Info("""@hostname
h1
@addr
[{"ifindex":1,"ifname":"lo","flags":["LOOPBACK","UP","LOWER_UP"],"link_type":"loopback","addr_info":[]},
 {"ifindex":6,"ifname":"eth1","flags":["BROADCAST","MULTICAST","UP","LOWER_UP"],"link_type":"ether",
  "address":"aa:c1:ab:73:27:0a","addr_info":[{"family":"inet","local":"10.1.1.100","prefixlen":24}]},
 {"ifindex":7,"ifname":"eth2","flags":["BROADCAST","MULTICAST"],"link_type":"ether","address":"aa:c1:ab:00:00:01",
  "addr_info":[]}]
@route
[{"dst":"default","gateway":"10.1.1.1","dev":"eth1","metric":206}]
@resolv
nameserver 100.64.1.1
@procs
1 sleep infinity
42 udhcpc -i eth1 -b -t 3 -T 2 -A 3 -x hostname:h1
43 sh -c echo udhcpc -i eth2
@lease
if=eth1
server=10.1.1.1
lease=86400
obtained=1797207940
@end
""")
check("info hostname", info.hostname == "h1")
check("info adapters skip lo", [l["ifname"] for l in info.adapters()] == ["eth1", "eth2"])
check("info gateway", info.gateway("eth1") == "10.1.1.1" and info.gateway("eth2") == "")
check("info dhcp only real udhcpc", info.dhcp == {"eth1": 42}, info.dhcp)
check("info lease", info.lease["eth1"]["server"] == "10.1.1.1")
check("info down link", info.up(info.adapters()[0]) and not info.up(info.adapters()[1]))
check("info dns", info.dns == ["100.64.1.1"])


# ---------- refusals (no host needed: they stop before running anything) ----------
class NoHost:
    def __getattr__(self, name):
        raise AssertionError(f"ran something on the host: {name}")


con = pc.Console(NoHost(), "h1")
con.out = io.StringIO()
for line, want in [("ping", "needs an address"), ("ping -n 0 10.1.1.1", "1 to 1000"),
                   ("ping 10.1.1.1;reboot", "isn't an address"), ("ping $(id)", "isn't an address"),
                   ("ping -l 70000 10.1.1.1", "0 to 65500"), ("tracert", "needs an address"),
                   ("nslookup", "needs a name"), ("nslookup a;b", "isn't a host name"),
                   ("nslookup example.com 1.2.3", "isn't an IPv4"), ("arp -s 10.1.1.1 zz", "isn't a MAC address"),
                   ("route add 10.9.0.0 mask 255.0.255.0 10.1.1.1", "isn't a subnet mask"),
                   ("route add 10.9.0.0 mask 255.255.0.0", "needs a gateway"),
                   ("netsh interface ip set address", "Which adapter"),
                   ("netsh interface ip set address eth1;id static", "isn't an adapter name"),
                   ("ifconfig", "Linux command"), ("dir", "no files"), ("frobnicate", "isn't a command"),
                   ("ping 'unclosed", "quotes")]:
    con.out = io.StringIO()
    con.run_line(line)
    check(f"refuses: {line}", want in con.out.getvalue(), con.out.getvalue())
check("exit", con.run_line("exit") is False)

# ---------- live, on a running host ----------
if len(sys.argv) > 1:
    host = pc.Host(sys.argv[1])
    con = pc.Console(host, sys.argv[1].rsplit("-", 1)[-1])

    def run(line):
        con.out = io.StringIO()
        con.run_line(line)
        return con.out.getvalue()

    o = run("ipconfig /all")
    check("live ipconfig /all", "Ethernet adapter eth1:" in o and "Physical Address" in o and "IPv4 Address" in o, o)
    i = con.info()
    gw = next((i.gateway(l["ifname"]) for l in i.adapters() if i.gateway(l["ifname"])), "")
    if gw:
        o = run(f"ping -n 2 {gw}")
        check("live ping gateway", "Reply from" in o and "Received = 2" in o, o)
        o = run(f"tracert -h 2 {gw}")
        check("live tracert gateway", gw in o and "Trace complete." in o, o)
        o = run("arp -a")
        check("live arp -a", gw in o and "dynamic" in o, o)
        o = run(f"route add 10.250.0.0 mask 255.255.0.0 {gw}")
        check("live route add", "OK" in o, o)
        check("live route print", "10.250.0.0" in run("route print"))
        o = run("route delete 10.250.0.0")
        check("live route delete", "OK" in o and "10.250.0.0" not in run("route print"), o)
    else:
        print("(no default gateway on this host: skipped ping/tracert/arp/route)")
    check("live netstat", "Active Connections" in run("netstat -an"))
    check("live hostname", run("hostname").strip() != "")
    o = run("ping -n 1 192.0.2.1")
    check("live ping a documentation address", "Ping statistics" in o or "no route" in o, o)

print(f"{ok} ok, {bad} failed")
sys.exit(1 if bad else 0)
