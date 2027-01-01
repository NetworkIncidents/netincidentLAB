"""Tests for app/decode.py (click a packet → its headers) and the capture's hex
parsing. The frames are real ones captured from the small-office and
ospf-triangle labs, and a VPN between two firewalls. Needs only Python, no lab:

  docker exec netincidentlab python3 tests/test_decode.py
"""
import asyncio
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import decode  # noqa: E402
from app.capture import HEX_RE, HOLD, LabCapture, demo_frame, parse_line  # noqa: E402

FRAMES = {
    "stp": "0180c2000000aac1abcc301d002642420300000000008000aac1ab42363a000000008000aac1ab42363a80010000140002000400",
    "arp": "ffffffffffffaac1ab904c5e08060001080006040001aac1ab904c5e0a01010a0000000000000a010101",
    "dns_q": "aac1ab2509ddaac1ab904c5e080045000050fc8d000040110dc40a01010a644001018f3f0035003c2fe1006501200001000000000001"
             "076578616d706c6503636f6d0000010001000029100000000000000c000a00084112f0dacdddefce",
    "dns_a": "aac1ab904c5eaac1ab2509dd080045000059496b40003f1181dd644001010a01010a00358f3f0045610e006581800001000200000000"
             "076578616d706c6503636f6d0000010001c00c000100010000002200046814179ac00c00010001000000220004ac4293f3",
    "syn": "aac1ab2509ddaac1ab904c5e08004500003ccb1a40004006ff550a01010a64400101e7600050ce66449600000000a002faf0499b0000"
           "020405b40402080a705b281d0000000001030309",
    "hello": "01005e000005aac1ab926c13080045c000442f620000015993380a000c02e0000005020100300202020200000000ca910000000000"
             "0000000000ffffff00000a0201000000280a000c020a000c0101010101",
    # a site-to-site VPN between two netincidentlab firewalls (captured on the ISP's cable)
    "ike_init_r": "aac1ab03f85faac1ab1e4c3808004500013467d540003f110760644002026440010201f401f40120b9614264489d47c2b1803230"
             "69779e82af26212022200000000000000118220000300000002c010100040300000c0100000c800e0080030000080300000c0300"
             "00080200000500000008040000132800004800130000594c6c6130ea9115938d20ca48bf530e32eb20429907ec54dacfd37b98a8"
             "c1a6d7556ce71ae93ff59ab0825c6dd2fa0775eb585323b0285e792bba1ba0f97f872900002408563a4bc712fc75576b9bfa6ffc"
             "e6b6c2cd846de91c611cfadb9552c340bafe2900001c00004004c8820037c6320df4ff27019a6f4b61622a010ac12900001c0000"
             "4005a9260d434703376dd1a93d313011cc0d9becb219290000080000402e290000100000402f0002000300040005290000080000"
             "40220000000800004014",
    "ike_auth_i": "aac1ab1e4c38aac1ab03f85f0800450001b0e9de4000401183da644001026440020211941194019cb411000000004264489d47c2"
             "b180323069779e82af262e2023080000000100000190230001744091f8984c04e747ee2acbf83ab8c9bd176b68e3d6ad14a1fa58"
             "0d855b4ae7d664445f30f74214d405ab",
    "esp": "aac1ab1e4c38aac1ab03f85f08004500008c0000400040326ebc6440010264400202c0fff97700000001d28d670a2ad0f78ee040"
             "05f6209a5a66cd97e82c07ee7ffb683253a766bf584cdee089fe99eeb7badfae386665b737fd9e56753256ee7daa1e3d6e51bd85"
             "ebca9e89c70e55fb4d41156050b2365804418b231a955060705b9d312816a80f8a2bf751fdcc995cfbe71ba18f03ff1930b0",
    "ike_info": "aac1ab1e4c38aac1ab03f85f080045000070e9d8400040118520644001026440020211941194005c652b00000000ee5b0df5eb75"
             "c16c15bbc0f27ffaac712e20250000000001000000502a000034ad0dfbcf2717ee2b90282083b0dd53c9914f33885bde3d062864"
             "30967e1794f8a28557b07f99b932ac9ba7a5106bac82",
}
failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"\n         {detail}"))
    if not cond:
        failures += 1


def layers(hexstr):
    return decode.decode(bytes.fromhex(hexstr))


def field(d, layer, name):
    for L in d["layers"]:
        if L["name"] == layer:
            for f in L["fields"]:
                if f["name"] == name:
                    return f
    return None


def names(d):
    return [L["name"] for L in d["layers"]]


print("real frames")
d = layers(FRAMES["stp"])
check("STP: Ethernet / LLC / Spanning tree", names(d) == ["Ethernet", "LLC", "Spanning tree"], names(d))
check("STP: root bridge and timers", field(d, "Spanning tree", "Root bridge")["value"] == "32768.aa:c1:ab:42:36:3a"
      and field(d, "Spanning tree", "Forward delay")["value"] == "4 s", d)
d = layers(FRAMES["arp"])
check("ARP request summary", d["layers"][1]["summary"] == "Who has 10.1.1.1? Tell 10.1.1.10", d)
check("ARP: broadcast note", "Broadcast" in field(d, "Ethernet", "Destination")["note"], d)
d = layers(FRAMES["dns_q"])
check("DNS query: Ethernet / IPv4 / UDP / DNS", names(d) == ["Ethernet", "IPv4", "UDP", "DNS"], names(d))
check("DNS query question", field(d, "DNS", "Question")["value"] == "example.com A", d)
d = layers(FRAMES["dns_a"])
check("DNS answer with compressed names", d["layers"][-1]["summary"] == "answer example.com → 104.20.23.154, 172.66.147.243",
      d["layers"][-1])
check("DNS answer: TTL 63 after one router", field(d, "IPv4", "TTL")["value"] == "63", d)
d = layers(FRAMES["syn"])
check("TCP SYN: flags, port name, MSS", field(d, "TCP", "Flags")["value"] == "SYN"
      and field(d, "TCP", "Destination port")["value"] == "80 (HTTP)"
      and "MSS 1460" in field(d, "TCP", "Options")["value"], d["layers"][-1])
check("TCP SYN: handshake note", "three-way handshake" in field(d, "TCP", "Flags")["note"], d)
d = layers(FRAMES["hello"])
check("OSPF hello summary", d["layers"][-1]["summary"] ==
      "Hello from 2.2.2.2, area 0.0.0.0, hello 10/dead 40, 1 neighbor seen", d["layers"][-1]["summary"])
check("OSPF: dead interval and neighbor", field(d, "OSPF", "Dead interval")["value"] == "40 s"
      and field(d, "OSPF", "Neighbor seen")["value"] == "1.1.1.1", d)
check("OSPF: TTL 1 note", "this link only" in field(d, "IPv4", "TTL")["note"], d)
check("byte offsets: hello interval at 62..63", field(d, "OSPF", "Hello interval")["at"] == [62, 2], d)

d = layers(FRAMES["esp"])
check("ESP: Ethernet / IPv4 / ESP", names(d) == ["Ethernet", "IPv4", "ESP"], names(d))
check("ESP: SPI, sequence, encrypted note", field(d, "ESP", "SPI")["value"] == "0xc0fff977"
      and field(d, "ESP", "Sequence number")["value"] == "1"
      and "You can't see inside" in field(d, "ESP", "Encrypted data")["note"], d["layers"][-1])
check("IPv4 protocol 50 is ESP", field(d, "IPv4", "Protocol")["value"] == "50 (ESP)", d)
d = layers(FRAMES["ike_init_r"])
check("IKE_SA_INIT response on UDP 500", names(d) == ["Ethernet", "IPv4", "UDP", "IKE"]
      and d["layers"][-1]["summary"] == "IKE_SA_INIT response", d["layers"][-1])
check("IKE: payloads SA, KE, Nonce and NAT detection", [f["name"] for f in d["layers"][-1]["fields"]][7:11]
      == ["SA", "KE", "Nonce", "Notify"] and field(d, "IKE", "Notify")["value"] == "NAT_DETECTION_SOURCE_IP",
      d["layers"][-1]["fields"])
check("UDP 500 is named IKE", field(d, "UDP", "Destination port")["value"] == "500 (IKE)", d)
d = layers(FRAMES["ike_auth_i"])
check("IKE_AUTH on 4500: marker, then IKE, encrypted", names(d)[-2:] == ["Non-ESP marker", "IKE"]
      and d["layers"][-1]["summary"] == "IKE_AUTH request, encrypted", d["layers"][-1])
check("…cut at the snap length, it says so", d["truncated"] or field(d, "IKE", "Encrypted") is not None, d)
d = layers(FRAMES["ike_info"])
check("INFORMATIONAL (dead peer check)", d["layers"][-1]["summary"] == "INFORMATIONAL request, encrypted", d["layers"][-1])

print("robustness")
cut = layers(FRAMES["dns_a"][:2 * 60])
check("a frame cut short decodes partly and says so", cut["truncated"] and names(cut)[:3] == ["Ethernet", "IPv4", "UDP"], cut)
rnd = random.Random(7)
ok = True
for i in range(3000):
    base = bytes.fromhex(rnd.choice(list(FRAMES.values())))
    b = bytearray(base[:rnd.randrange(0, len(base) + 1)])
    for _ in range(rnd.randrange(0, 6)):
        if b:
            b[rnd.randrange(len(b))] = rnd.randrange(256)
    try:
        decode.decode(bytes(b))
        decode.decode(bytes(rnd.randrange(256) for _ in range(rnd.randrange(0, 120))))
    except Exception as e:  # noqa: BLE001
        ok = False
        print("    crashed on", bytes(b).hex(), repr(e))
        break
check("3000 mangled/random frames never raise", ok)
for p in ("ICMP", "OSPF", "ARP", "TCP"):
    d = decode.decode(demo_frame(p))
    check(f"demo {p} frame decodes cleanly", not d["truncated"] and len(d["layers"]) >= 2, d)

print("capture parsing")
from app.capture import classify  # noqa: E402
check("classify ESP", classify("IPv4", "100.64.1.2 > 100.64.2.2: ESP(spi=0xc0fff977,seq=0x1), length 120") == "ESP")
check("classify IKE on 500", classify("IPv4", "100.64.1.2.500 > 100.64.2.2.500: isakmp: parent_sa ikev2_init[I]") == "IKE")
check("classify IKE on 4500", classify("IPv4", "100.64.1.2.4500 > 100.64.2.2.4500: NONESP-encap: isakmp: child_sa  ikev2_auth[I]") == "IKE")
check("hex line pattern", HEX_RE.match("\t0x0010:  0300 0000 0000 8000 aac1 ab42 363a 0000\n").group(1).replace(" ", "")
      == "030000000000" "8000aac1ab42363a0000")
p = parse_line("1796359416.785201 aa:c1:ab:90:4c:5e > ff:ff:ff:ff:ff:ff, ethertype ARP (0x0806), length 42: "
               "Request who-has 10.1.1.1 tell 10.1.1.10, length 28")
check("parse_line keeps the destination MAC", p and p["dst"] == "ff:ff:ff:ff:ff:ff", p)


async def in_order():
    """Each cable has its own tcpdump, so packets reach us jumbled; viewers get them as they happened."""
    cap, q, now = LabCapture({"nodes": [], "links": []}), asyncio.Queue(), time.time()
    cap.subscribers.add(q)
    for ms in (3, 1, 2, 0):
        cap.hold({"ts": now + ms / 1000})
    await asyncio.sleep(0.01)
    early = q.qsize()
    cap.hold({"ts": now + 3600})  # from before the clock was set back: must not wait an hour
    cap.hold({"ts": now - 60, "hex": (late := [])})  # very late, and its bytes come after it
    late.append("0a0b")
    await asyncio.sleep(HOLD + 0.1)
    out = [q.get_nowait() for _ in range(q.qsize())]
    return early, [round((e["ts"] - now) * 1000) for e in out], out[0]
early, order, first = asyncio.run(in_order())
check("packets leave in the order they happened", (early, order) == (0, [-60_000, 0, 1, 2, 3, 3_600_000]), (early, order))
check("a packet that came late still has its bytes", first.get("raw") == "Cgs=" and "hex" not in first, first)

print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
sys.exit(1 if failures else 0)
