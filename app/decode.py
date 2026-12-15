"""Decode one captured frame into readable layers, for "click a packet".

decode(raw: bytes) -> {"layers": [...], "length": n, "truncated": bool}

Each layer: {"name": "IPv4", "summary": "10.1.1.10 → 10.3.3.10", "fields": [...]}
Each field: {"name": "TTL", "value": "63", "at": [22, 1], "note": "…"}
  at   = [byte offset in the frame, byte count], so the UI can highlight the hex
  note = a short beginner explanation (optional), about what the field means,
         never about what's wrong in a particular lab

Covers Ethernet, 802.1Q, ARP, IPv4/IPv6, ICMP/ICMPv6, TCP, UDP, OSPFv2, BGP,
DNS, DHCP, STP and IPsec VPNs (ESP, and IKEv2 on UDP 500/4500). Anything else is shown as data. Frames are cut at the
capture's snap length, so a long packet decodes as far as its bytes go.
"""
from __future__ import annotations

import ipaddress
import struct


class Short(Exception):
    """The frame ends before this field (cut at the snap length)."""


class Layer:
    def __init__(self, name: str, raw: bytes, start: int):
        self.name, self.raw, self.start = name, raw, start
        self.summary = ""
        self.fields: list[dict] = []

    def need(self, off: int, n: int) -> bytes:
        if off + n > len(self.raw):
            raise Short()
        return self.raw[off:off + n]

    def add(self, name: str, value, off: int, n: int, note: str = "") -> None:
        self.need(off, n)
        f = {"name": name, "value": str(value), "at": [off, n]}
        if note:
            f["note"] = note
        self.fields.append(f)

    def out(self) -> dict:
        return {"name": self.name, "summary": self.summary, "fields": self.fields}


def u8(b, o): return b[o]
def u16(b, o): return struct.unpack_from("!H", b, o)[0]
def u32(b, o): return struct.unpack_from("!I", b, o)[0]
def mac(b): return ":".join(f"{x:02x}" for x in b)
def ip4(b): return str(ipaddress.IPv4Address(bytes(b)))
def ip6(b): return str(ipaddress.IPv6Address(bytes(b)))


PORTS = {20: "FTP data", 21: "FTP", 22: "SSH", 23: "Telnet", 25: "SMTP", 53: "DNS", 67: "DHCP server",
         68: "DHCP client", 69: "TFTP", 80: "HTTP", 110: "POP3", 123: "NTP", 143: "IMAP", 161: "SNMP",
         179: "BGP", 443: "HTTPS", 500: "IKE", 514: "Syslog", 520: "RIP", 3389: "RDP", 4500: "IKE/IPsec NAT-T",
         8080: "HTTP (alt)"}


def port_name(p: int) -> str:
    return f"{p} ({PORTS[p]})" if p in PORTS else str(p)


def port_note(p: int, other: int) -> str:
    if p in PORTS:
        return f"Port {p} is the usual one for {PORTS[p]}."
    if p >= 32768 and other < 1024:
        return "A temporary (ephemeral) port the client picked for this one connection."
    return ""


# ---------------------------------------------------------------- Ethernet

ETYPES = {0x0800: "IPv4", 0x0806: "ARP", 0x86DD: "IPv6", 0x8100: "802.1Q VLAN tag", 0x88CC: "LLDP",
          0x8847: "MPLS", 0x88A8: "802.1ad (QinQ)"}


def mac_note(m: bytes, dst: bool) -> str:
    s = mac(m)
    if s == "ff:ff:ff:ff:ff:ff":
        return "Broadcast: every device on this network (this VLAN) receives it."
    if s.startswith("01:00:5e"):
        return "IPv4 multicast: only devices that joined the group (e.g. OSPF routers) take it."
    if s.startswith("33:33"):
        return "IPv6 multicast."
    if s.startswith("01:80:c2:00:00:0"):
        return "A reserved address for switches themselves (spanning tree, LLDP); switches don't forward it."
    if dst:
        return "Sent to one device: the next hop's MAC, found with ARP. It changes at every router."
    return "The sender's MAC on this cable. A router puts its own MAC here when it forwards."


def ethernet(raw: bytes, layers: list) -> None:
    L = Layer("Ethernet", raw, 0)
    layers.append(L)
    L.add("Destination", mac(L.need(0, 6)), 0, 6, mac_note(raw[0:6], True))
    L.add("Source", mac(L.need(6, 6)), 6, 6, mac_note(raw[6:12], False))
    L.summary = f"{mac(raw[6:12])} → {mac(raw[0:6])}"
    off = 12
    et = u16(L.need(off, 2), 0)
    while et in (0x8100, 0x88A8):  # VLAN tag(s)
        L.add("Type", f"0x{et:04x} (802.1Q VLAN tag)", off, 2)
        V = Layer("802.1Q", raw, off + 2)
        layers.append(V)
        tci = u16(V.need(off + 2, 2), 0)
        vid = tci & 0xFFF
        V.add("Priority (PCP)", tci >> 13, off + 2, 2, "Quality-of-service class 0–7; 0 is normal.")
        V.add("VLAN ID", vid, off + 2, 2,
              "Switches add this tag on trunk ports so the far end knows which VLAN the frame belongs to. "
              "Access ports (and hosts) send frames without it.")
        V.summary = f"VLAN {vid}"
        off += 4
        et = u16(V.need(off, 2), 0)
        V.add("Type", f"0x{et:04x} ({ETYPES.get(et, 'unknown')})", off, 2)
        L = V
    if L.name == "Ethernet":
        if et < 0x0600:
            L.add("Length", f"{et} (an 802.3 frame: an LLC header follows instead of a type)", off, 2)
            return llc(raw, off + 2, et, layers)
        L.add("Type", f"0x{et:04x} ({ETYPES.get(et, 'unknown')})", off, 2,
              "Says what's inside: 0x0800 IPv4, 0x0806 ARP, 0x86dd IPv6.")
    off += 2
    {0x0800: ipv4, 0x0806: arp, 0x86DD: ipv6}.get(et, data)(raw, off, layers)


def data(raw: bytes, off: int, layers: list, name: str = "Data") -> None:
    n = len(raw) - off
    if n <= 0:
        return
    L = Layer(name, raw, off)
    L.summary = f"{n} bytes"
    preview = raw[off:off + 48]
    text = "".join(chr(c) if 32 <= c < 127 else "." for c in preview)
    L.add("Bytes", text + ("…" if n > 48 else ""), off, n)
    layers.append(L)


# ---------------------------------------------------------------- ARP

def arp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("ARP", raw, off)
    layers.append(L)
    op = u16(L.need(off + 6, 2), 0)
    L.add("Operation", {1: "1 (request)", 2: "2 (reply)"}.get(op, op), off + 6, 2,
          "A request asks \"who has this IP? tell me your MAC\" to everyone (broadcast); "
          "only the owner of the IP replies, straight to the asker." if op == 1 else
          "The answer: the sender's MAC belongs to the sender's IP. Both sides cache it (`ip neigh`, `show arp`).")
    smac, sip = L.need(off + 8, 6), L.need(off + 14, 4)
    tmac, tip = L.need(off + 18, 6), L.need(off + 24, 4)
    L.add("Sender MAC", mac(smac), off + 8, 6)
    L.add("Sender IP", ip4(sip), off + 14, 4)
    L.add("Target MAC", mac(tmac), off + 18, 6,
          "All zeros in a request: that's the unknown being asked for." if op == 1 and not any(tmac) else "")
    L.add("Target IP", ip4(tip), off + 24, 4,
          "Same as the sender IP: a gratuitous ARP, announcing \"this IP is mine\" "
          "(also how duplicate addresses get noticed)." if sip == tip else "")
    L.summary = (f"Who has {ip4(tip)}? Tell {ip4(sip)}" if op == 1 else f"{ip4(sip)} is at {mac(smac)}")


# ---------------------------------------------------------------- IPv4 / IPv6

IPPROTO = {1: "ICMP", 2: "IGMP", 6: "TCP", 17: "UDP", 47: "GRE", 50: "ESP", 58: "ICMPv6", 89: "OSPF", 112: "VRRP"}
SPECIAL4 = {"224.0.0.5": "All OSPF routers on this link (multicast).",
            "224.0.0.6": "The OSPF designated routers on this link (multicast).",
            "224.0.0.1": "All hosts on this link (multicast).",
            "224.0.0.2": "All routers on this link (multicast).",
            "255.255.255.255": "Broadcast to everyone on this network; routers never forward it."}


def ip_note(a: str, dst: bool) -> str:
    if a in SPECIAL4:
        return SPECIAL4[a]
    ip = ipaddress.ip_address(a)
    if a == "0.0.0.0":
        return "\"I don't have an address yet\" (a DHCP client before it gets one)."
    if ip.is_private:
        return "A private address: fine inside a network, but NAT has to swap it before it goes on the internet."
    if ipaddress.ip_address(a) in ipaddress.ip_network("100.64.0.0/10"):
        return "Shared address space (100.64/10), used between an ISP and its customers."
    return ""


def ipv4(raw: bytes, off: int, layers: list) -> None:
    L = Layer("IPv4", raw, off)
    layers.append(L)
    b0 = u8(L.need(off, 1), 0)
    ihl = (b0 & 0xF) * 4
    L.add("Version", b0 >> 4, off, 1)
    L.add("Header length", f"{ihl} bytes", off, 1)
    tos = u8(L.need(off + 1, 1), 0)
    L.add("DSCP", tos >> 2, off + 1, 1, "Quality-of-service marking; 0 means best effort." if tos >> 2 == 0 else
          "Quality-of-service marking (e.g. 46 = voice, 48 = network control like OSPF).")
    total = u16(L.need(off + 2, 2), 0)
    L.add("Total length", f"{total} bytes", off + 2, 2, "Header plus everything inside it.")
    L.add("Identification", u16(L.need(off + 4, 2), 0), off + 4, 2)
    fl = u16(L.need(off + 6, 2), 0)
    flags = [n for bit, n in ((0x4000, "DF (don't fragment)"), (0x2000, "MF (more fragments)")) if fl & bit]
    L.add("Flags", ", ".join(flags) or "none", off + 6, 2,
          "Don't fragment: if a link's MTU is too small for it, the router drops it and sends back "
          "ICMP \"fragmentation needed\" instead of splitting it." if fl & 0x4000 else "")
    if fl & 0x3FFF:
        L.add("Fragment offset", (fl & 0x1FFF) * 8, off + 6, 2, "This is a piece of a bigger packet.")
    ttl = u8(L.need(off + 8, 1), 0)
    L.add("TTL", ttl, off + 8, 1,
          "Time to live: every router lowers it by 1 and drops the packet at 0 (sending back ICMP "
          "\"time exceeded\"; that's how traceroute works). It stops packets looping forever. "
          "Linux hosts start at 64, so 64 minus this ≈ the routers it has crossed."
          if ttl not in (1, 255) else
          "1: meant for this link only (OSPF and other routing protocols, multicast)." if ttl == 1 else
          "255: the maximum. Some protocols use it to prove the sender is directly connected.")
    proto = u8(L.need(off + 9, 1), 0)
    L.add("Protocol", f"{proto} ({IPPROTO.get(proto, 'other')})", off + 9, 1,
          "What's inside: 1 ICMP, 6 TCP, 17 UDP, 89 OSPF.")
    L.add("Header checksum", f"0x{u16(L.need(off + 10, 2), 0):04x}", off + 10, 2,
          "Recomputed by every router, because the TTL changes.")
    src, dst = ip4(L.need(off + 12, 4)), ip4(L.need(off + 16, 4))
    L.add("Source", src, off + 12, 4, ip_note(src, False))
    L.add("Destination", dst, off + 16, 4, ip_note(dst, True) or
          "Stays the same end to end (unless NAT changes it); only the MACs change at each router.")
    if ihl > 20:
        L.add("Options", f"{ihl - 20} bytes", off + 20, ihl - 20,
              "Router alert: asks routers to look at it (IGMP uses this)." if raw[off + 20:off + 21] == b"\x94" else "")
    L.summary = f"{src} → {dst}, TTL {ttl}"
    if fl & 0x1FFF:  # not the first fragment: no transport header here
        return data(raw, off + ihl, layers, "Fragment data")
    end = min(len(raw), off + total) if total >= ihl else len(raw)
    transport(proto, raw[:end], off + ihl, layers, src, dst)


def ipv6(raw: bytes, off: int, layers: list) -> None:
    L = Layer("IPv6", raw, off)
    layers.append(L)
    w = u32(L.need(off, 4), 0)
    L.add("Version", w >> 28, off, 1)
    L.add("Traffic class", (w >> 20) & 0xFF, off, 2)
    L.add("Flow label", w & 0xFFFFF, off + 1, 3)
    plen = u16(L.need(off + 4, 2), 0)
    L.add("Payload length", f"{plen} bytes", off + 4, 2)
    nh = u8(L.need(off + 6, 1), 0)
    L.add("Next header", f"{nh} ({IPPROTO.get(nh, 'extension header' if nh in (0, 43, 44, 60) else 'other')})",
          off + 6, 1, "IPv6's version of IPv4's protocol field.")
    hl = u8(L.need(off + 7, 1), 0)
    L.add("Hop limit", hl, off + 7, 1, "IPv6's TTL: lowered by every router, dropped at 0." if hl != 255 else
          "255: neighbor discovery requires it, proving the sender is on this link.")
    src, dst = ip6(L.need(off + 8, 16)), ip6(L.need(off + 24, 16))
    L.add("Source", src, off + 8, 16, "Link-local (fe80::): valid only on this cable, every IPv6 interface has one."
          if src.startswith("fe80") else "")
    L.add("Destination", dst, off + 24, 16, "Multicast (ff02::): everyone/everything of a kind on this link."
          if dst.startswith("ff02") else "")
    L.summary = f"{src} → {dst}"
    transport(nh, raw[:off + 40 + plen], off + 40, layers, src, dst)


def transport(proto: int, raw: bytes, off: int, layers: list, src: str, dst: str) -> None:
    fn = {1: icmp, 6: tcp, 17: udp, 50: esp, 58: icmp6, 89: ospf}.get(proto)
    if fn:
        fn(raw, off, layers)
    else:
        data(raw, off, layers, IPPROTO.get(proto, "Data"))


# ---------------------------------------------------------------- ICMP

ICMP_TYPES = {0: "echo reply", 3: "destination unreachable", 5: "redirect", 8: "echo request",
              11: "time exceeded", 12: "parameter problem"}
UNREACH = {0: ("network unreachable", "A router had no route to the destination network."),
           1: ("host unreachable", "The last router got no ARP reply from the destination host."),
           2: ("protocol unreachable", ""),
           3: ("port unreachable", "The host is there, but nothing listens on that port (common with traceroute's last hop)."),
           4: ("fragmentation needed", "The packet was too big for the next link's MTU and had DF set. "
                                       "This message carries the MTU that would fit."),
           9: ("network administratively prohibited", "A filter or firewall rejected it."),
           10: ("host administratively prohibited", "A filter or firewall rejected it."),
           13: ("communication administratively prohibited", "A filter or firewall rejected it.")}


def icmp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("ICMP", raw, off)
    layers.append(L)
    t, c = u8(L.need(off, 1), 0), u8(L.need(off + 1, 1), 0)
    L.add("Type", f"{t} ({ICMP_TYPES.get(t, 'other')})", off, 1,
          {8: "Ping's question: \"are you there?\"", 0: "Ping's answer.",
           11: "A router dropped a packet whose TTL ran out, and tells the sender. Traceroute relies on this "
               "(and so it can also mean a routing loop).",
           3: "Something on the way couldn't deliver the packet; the code says why.",
           5: "A router telling a host \"there's a better gateway for this destination on your network\"."}.get(t, ""))
    code_name, code_note = (UNREACH.get(c, ("", "")) if t == 3 else
                            ({0: "TTL reached 0 in transit", 1: "fragment reassembly timed out"}.get(c, ""), "") if t == 11
                            else ("", ""))
    L.add("Code", f"{c}" + (f" ({code_name})" if code_name else ""), off + 1, 1, code_note)
    L.add("Checksum", f"0x{u16(L.need(off + 2, 2), 0):04x}", off + 2, 2)
    L.summary = ICMP_TYPES.get(t, f"type {t}") + (f", {code_name}" if code_name else "")
    if t in (0, 8):
        ident, seq = u16(L.need(off + 4, 2), 0), u16(L.need(off + 6, 2), 0)
        L.add("Identifier", ident, off + 4, 2, "Tells apart pings from different programs.")
        L.add("Sequence", seq, off + 6, 2, "Counts up with each ping; a gap in the replies means one was lost.")
        L.summary += f", seq {seq}"
        if len(raw) > off + 8:
            L.add("Data", f"{len(raw) - off - 8} bytes", off + 8, len(raw) - off - 8, "Filler; the reply echoes it back.")
    elif t in (3, 11, 5, 12):
        if t == 3 and c == 4:
            L.add("Next-hop MTU", u16(L.need(off + 6, 2), 0), off + 6, 2,
                  "The biggest packet the next link takes. The sender should shrink its packets to fit.")
        if t == 5:
            L.add("Better gateway", ip4(L.need(off + 4, 4)), off + 4, 4)
        inner_summary(L, raw, off + 8)


def inner_summary(L: Layer, raw: bytes, off: int) -> None:
    """ICMP errors quote the start of the packet that failed: show what it was."""
    try:
        ihl = (raw[off] & 0xF) * 4
        proto = raw[off + 9]
        src, dst = ip4(raw[off + 12:off + 16]), ip4(raw[off + 16:off + 20])
        what = f"{IPPROTO.get(proto, proto)} {src} → {dst}"
        if proto in (6, 17) and len(raw) >= off + ihl + 4:
            what += f", port {u16(raw, off + ihl + 2)}"
        L.add("Original packet", what, off, len(raw) - off,
              "The first bytes of the packet that couldn't be delivered, so the sender knows which one it was.")
    except (IndexError, ValueError, struct.error):
        pass


ICMP6_TYPES = {1: "destination unreachable", 2: "packet too big", 3: "time exceeded", 128: "echo request",
               129: "echo reply", 133: "router solicitation", 134: "router advertisement",
               135: "neighbor solicitation", 136: "neighbor advertisement", 137: "redirect"}


def icmp6(raw: bytes, off: int, layers: list) -> None:
    L = Layer("ICMPv6", raw, off)
    layers.append(L)
    t = u8(L.need(off, 1), 0)
    L.add("Type", f"{t} ({ICMP6_TYPES.get(t, 'other')})", off, 1,
          {135: "IPv6's ARP: \"who has this address? tell me your MAC\".",
           136: "The answer to a neighbor solicitation.",
           133: "A host asking routers to announce themselves.",
           134: "A router announcing itself and the network's prefix (hosts can build their address from it).",
           2: "The packet was too big for the next link. IPv6 routers never fragment, so the sender must shrink it."
           }.get(t, ""))
    L.add("Code", u8(L.need(off + 1, 1), 0), off + 1, 1)
    L.summary = ICMP6_TYPES.get(t, f"type {t}")
    if t in (135, 136, 137):
        target = ip6(L.need(off + 8, 16))
        L.add("Target", target, off + 8, 16)
        L.summary += f" {target}"
    elif t in (128, 129):
        L.add("Sequence", u16(L.need(off + 6, 2), 0), off + 6, 2)
    elif t == 2:
        L.add("MTU", u32(L.need(off + 4, 4), 0), off + 4, 4)


# ---------------------------------------------------------------- TCP / UDP

def tcp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("TCP", raw, off)
    layers.append(L)
    sp, dp = u16(L.need(off, 2), 0), u16(L.need(off + 2, 2), 0)
    L.add("Source port", port_name(sp), off, 2, port_note(sp, dp))
    L.add("Destination port", port_name(dp), off + 2, 2, port_note(dp, sp))
    L.add("Sequence number", u32(L.need(off + 4, 4), 0), off + 4, 4,
          "Counts bytes sent, so the receiver can put them in order and spot gaps.")
    L.add("Acknowledgment", u32(L.need(off + 8, 4), 0), off + 8, 4,
          "\"I've received everything up to here\" (only meaningful with the ACK flag).")
    doff = (u8(L.need(off + 12, 1), 0) >> 4) * 4
    fl = u8(L.need(off + 13, 1), 0)
    names = [n for bit, n in ((2, "SYN"), (16, "ACK"), (1, "FIN"), (4, "RST"), (8, "PSH"), (32, "URG")) if fl & bit]
    note = ("SYN: opening a connection (step 1 of the three-way handshake: SYN, SYN+ACK, ACK)."
            if fl & 2 and not fl & 16 else
            "SYN+ACK: the server accepts the connection (step 2 of 3). If you never see this, "
            "the port is closed, filtered, or the reply has no route back." if fl & 2 else
            "RST: the connection is refused or torn down at once. Often a closed port, or a firewall rejecting it."
            if fl & 4 else
            "FIN: this side is done sending; the connection is closing politely." if fl & 1 else
            "PSH: hand this data to the application now." if fl & 8 else "")
    L.add("Flags", " ".join(names) or "none", off + 13, 1, note)
    L.add("Window", u16(L.need(off + 14, 2), 0), off + 14, 2, "How many more bytes the sender can take right now.")
    L.add("Checksum", f"0x{u16(L.need(off + 16, 2), 0):04x}", off + 16, 2)
    if doff > 20:
        opts = tcp_options(raw[off + 20:off + doff])
        L.add("Options", opts or f"{doff - 20} bytes", off + 20, min(doff - 20, len(raw) - off - 20),
              "MSS: the biggest chunk of data this side wants per packet (MTU minus 40)." if "MSS" in opts else "")
    payload = len(raw) - off - doff
    L.summary = f"{sp} → {dp} [{' '.join(names)}]" + (f", {payload} bytes of data" if payload > 0 else "")
    if payload > 0:
        if 179 in (sp, dp):
            bgp(raw, off + doff, layers)
        elif 53 in (sp, dp) and payload > 2:
            dns(raw, off + doff + 2, layers)
        else:
            data(raw, off + doff, layers, {80: "HTTP", 8080: "HTTP", 443: "TLS (encrypted)", 22: "SSH (encrypted)"}
                 .get(dp, {80: "HTTP", 8080: "HTTP", 443: "TLS (encrypted)", 22: "SSH (encrypted)"}.get(sp, "Data")))


def tcp_options(b: bytes) -> str:
    out, i = [], 0
    while i < len(b):
        k = b[i]
        if k == 0:
            break
        if k == 1:
            i += 1
            continue
        if i + 1 >= len(b):
            break
        ln = b[i + 1] or 2
        if k == 2 and ln == 4 and i + 4 <= len(b):
            out.append(f"MSS {u16(b, i + 2)}")
        elif k == 3:
            out.append("window scale")
        elif k == 4:
            out.append("SACK permitted")
        elif k == 8:
            out.append("timestamps")
        i += ln
    return ", ".join(out)


def udp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("UDP", raw, off)
    layers.append(L)
    sp, dp = u16(L.need(off, 2), 0), u16(L.need(off + 2, 2), 0)
    L.add("Source port", port_name(sp), off, 2, port_note(sp, dp))
    L.add("Destination port", port_name(dp), off + 2, 2, port_note(dp, sp))
    L.add("Length", u16(L.need(off + 4, 2), 0), off + 4, 2,
          "UDP has no handshake and no retries: it just sends. DNS, DHCP and many others use it.")
    L.add("Checksum", f"0x{u16(L.need(off + 6, 2), 0):04x}", off + 6, 2)
    L.summary = f"{sp} → {dp}"
    p = off + 8
    if len(raw) <= p:
        return
    if 53 in (sp, dp):
        dns(raw, p, layers)
    elif {67, 68} & {sp, dp}:
        dhcp(raw, p, layers)
    elif 500 in (sp, dp):
        ike(raw, p, layers)
    elif 4500 in (sp, dp):
        # port 4500 carries both: IKE after four zero bytes (the "non-ESP marker"), else ESP
        if raw[p:p + 4] == b"\0\0\0\0":
            M = Layer("Non-ESP marker", raw, p)
            M.add("Marker", "00000000", p, 4, "Four zero bytes: \"this is IKE, not ESP\". On port 4500 both share "
                  "one port, and an ESP packet never starts with zeros.")
            M.summary = "IKE follows"
            layers.append(M)
            ike(raw, p + 4, layers)
        else:
            esp(raw, p, layers)
    else:
        data(raw, p, layers, PORTS.get(dp, PORTS.get(sp, "Data")))


# ---------------------------------------------------------------- OSPF

OSPF_TYPES = {1: "Hello", 2: "Database Description", 3: "Link State Request", 4: "Link State Update",
              5: "Link State Acknowledgment"}
LSA_TYPES = {1: "Router", 2: "Network", 3: "Summary (network)", 4: "Summary (ASBR)", 5: "External", 7: "NSSA external"}


def ospf(raw: bytes, off: int, layers: list) -> None:
    L = Layer("OSPF", raw, off)
    layers.append(L)
    L.add("Version", u8(L.need(off, 1), 0), off, 1)
    t = u8(L.need(off + 1, 1), 0)
    L.add("Type", f"{t} ({OSPF_TYPES.get(t, 'other')})", off + 1, 1,
          {1: "Hellos find neighbors and keep them up. Sent every hello interval; "
              "if none arrives for the dead interval, the neighbor is dropped.",
           2: "Two new neighbors comparing what they each know (the ExStart/Exchange states).",
           3: "\"Send me these routes, mine are missing or older.\"",
           4: "Carries routing information (LSAs): links, networks and their costs.",
           5: "\"Got your update, thanks.\""}.get(t, ""))
    L.add("Packet length", u16(L.need(off + 2, 2), 0), off + 2, 2)
    rid = ip4(L.need(off + 4, 4))
    L.add("Router ID", rid, off + 4, 4, "The sender's name in OSPF, written like an IP. Must be unique in the network.")
    area = ip4(L.need(off + 8, 4))
    L.add("Area", area, off + 8, 4, "Both ends of a link must be in the same area to become neighbors. 0.0.0.0 is area 0, the backbone.")
    L.add("Checksum", f"0x{u16(L.need(off + 12, 2), 0):04x}", off + 12, 2)
    au = u16(L.need(off + 14, 2), 0)
    L.add("Authentication", {0: "none", 1: "plain text", 2: "MD5"}.get(au, au), off + 14, 2,
          "Must match on both ends.")
    L.summary = f"{OSPF_TYPES.get(t, t)} from {rid}, area {area}"
    p = off + 24
    if t == 1:
        L.add("Network mask", ip4(L.need(p, 4)), p, 4,
              "The sender's subnet mask on this link. On Ethernet both ends must match, or no adjacency.")
        hello = u16(L.need(p + 4, 2), 0)
        L.add("Hello interval", f"{hello} s", p + 4, 2, "How often hellos are sent. Must match the neighbor's.")
        L.add("Options", f"0x{u8(L.need(p + 6, 1), 0):02x}", p + 6, 1,
              "Capabilities, e.g. E = this area takes external routes (stub areas clear it; both ends must agree).")
        prio = u8(L.need(p + 7, 1), 0)
        L.add("Priority", prio, p + 7, 1,
              "For the designated-router election: highest wins, 0 = never DR." if prio else
              "0: this router will never be the designated router.")
        dead = u32(L.need(p + 8, 4), 0)
        L.add("Dead interval", f"{dead} s", p + 8, 4,
              "How long to wait without hellos before dropping the neighbor (normally 4 × hello). Must match the neighbor's.")
        L.add("Designated router", ip4(L.need(p + 12, 4)), p + 12, 4,
              "0.0.0.0 = none yet. On a shared network the DR collects and shares everyone's routes.")
        L.add("Backup DR", ip4(L.need(p + 16, 4)), p + 16, 4)
        n = 0
        for q in range(p + 20, len(raw) - 3, 4):
            L.add("Neighbor seen", ip4(raw[q:q + 4]), q, 4,
                  "Router IDs this router has heard hellos from on this link. When a router sees its own ID in "
                  "the neighbor's hello, the two are two-way." if n == 0 else "")
            n += 1
        if n == 0:
            L.fields.append({"name": "Neighbors seen", "value": "none",
                             "note": "It hasn't heard any hello on this link yet (or ignores the ones it hears)."})
        L.summary += f", hello {hello}/dead {dead}, {n} neighbor{'s' if n != 1 else ''} seen"
    elif t == 2:
        L.add("Interface MTU", u16(L.need(p, 2), 0), p, 2,
              "Must match on both ends, or the neighbors get stuck in ExStart/Exchange.")
        fl = u8(L.need(p + 3, 1), 0)
        L.add("Flags", " ".join(n for b, n in ((4, "I (init)"), (2, "M (more)"), (1, "MS (master)")) if fl & b) or "none",
              p + 3, 1)
        L.add("DD sequence", u32(L.need(p + 4, 4), 0), p + 4, 4)
    elif t == 4:
        cnt = u32(L.need(p, 4), 0)
        L.add("LSAs", cnt, p, 4, "Each LSA describes one router's links, or one network.")
        q = p + 4
        for _ in range(min(cnt, 20)):
            if q + 20 > len(raw):
                break
            lt = raw[q + 3]
            L.add(f"LSA: {LSA_TYPES.get(lt, lt)}", f"ID {ip4(raw[q + 4:q + 8])}, from {ip4(raw[q + 8:q + 12])}",
                  q, min(u16(raw, q + 18), len(raw) - q))
            q += max(u16(raw, q + 18), 20)
        L.summary += f", {cnt} LSA{'s' if cnt != 1 else ''}"


# ---------------------------------------------------------------- BGP

BGP_TYPES = {1: "OPEN", 2: "UPDATE", 3: "NOTIFICATION", 4: "KEEPALIVE", 5: "ROUTE-REFRESH"}
BGP_ERR = {1: "message header error", 2: "OPEN message error", 3: "UPDATE message error", 4: "hold timer expired",
           5: "finite state machine error", 6: "cease"}


def bgp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("BGP", raw, off)
    layers.append(L)
    L.add("Marker", "ff × 16", off, 16)
    L.add("Length", u16(L.need(off + 16, 2), 0), off + 16, 2)
    t = u8(L.need(off + 18, 1), 0)
    L.add("Type", f"{t} ({BGP_TYPES.get(t, 'other')})", off + 18, 1,
          {1: "The first message: who I am, my AS number, my hold time.",
           2: "Routes being announced (or withdrawn).",
           3: "An error: the sender is closing the session.",
           4: "\"Still here.\" Sent regularly so the hold timer doesn't run out."}.get(t, ""))
    L.summary = BGP_TYPES.get(t, f"type {t}")
    p = off + 19
    if t == 1:
        asn = u16(L.need(p + 1, 2), 0)
        L.add("My AS", asn, p + 1, 2, "Must equal the `remote-as` the neighbor configured for this router.")
        L.add("Hold time", f"{u16(L.need(p + 3, 2), 0)} s", p + 3, 2,
              "If nothing arrives for this long, the session drops. Both sides use the lower of the two.")
        L.add("BGP identifier", ip4(L.need(p + 5, 4)), p + 5, 4, "The router ID.")
        L.summary += f", AS {asn}"
    elif t == 3:
        code = u8(L.need(p, 1), 0)
        L.add("Error", f"{code} ({BGP_ERR.get(code, 'other')})", p, 1)
        L.add("Subcode", u8(L.need(p + 1, 1), 0), p + 1, 1,
              "With an OPEN error: 2 = bad peer AS (the AS doesn't match `remote-as`)." if code == 2 else "")
        L.summary += f": {BGP_ERR.get(code, code)}"


# ---------------------------------------------------------------- IPsec (VPN)

def esp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("ESP", raw, off)
    layers.append(L)
    spi = u32(L.need(off, 4), 0)
    L.add("SPI", f"0x{spi:08x}", off, 4,
          "Security Parameter Index: which tunnel this packet belongs to. Each direction has its own, "
          "chosen by the end that receives it.")
    seq = u32(L.need(off + 4, 4), 0)
    L.add("Sequence number", seq, off + 4, 4,
          "Counts up by one for every packet. The receiver drops repeats, so a recorded packet can't be "
          "replayed later.")
    n = len(raw) - off - 8
    if n > 0:
        L.add("Encrypted data", f"{n} bytes", off + 8, n,
              "The whole original packet is in here, encrypted: its real addresses, the ping or web page, "
              "everything. You can't see inside, and neither can anyone between the two VPN ends: that's "
              "the point. It ends with a check value that proves nobody changed it on the way.")
    L.summary = f"SPI 0x{spi:08x}, packet #{seq}, encrypted"


IKE_EXCH = {34: "IKE_SA_INIT", 35: "IKE_AUTH", 36: "CREATE_CHILD_SA", 37: "INFORMATIONAL"}
IKE_EXCH_NOTE = {
    34: "Step 1, in the clear: the two ends agree on encryption settings and do a key exchange "
        "(Diffie-Hellman), which gives both the same secret without ever sending it.",
    35: "Step 2, encrypted with that secret: each end proves who it is (here, with the pre-shared key) and "
        "they set up the tunnel for the networks.",
    36: "New keys for a tunnel (rekeying, every few hours) or an extra tunnel.",
    37: "Status messages: errors, closing a tunnel, and \"are you still there?\" checks (dead peer detection).",
}
IKE_PAYLOADS = {33: "SA", 34: "KE", 35: "IDi", 36: "IDr", 37: "CERT", 38: "CERTREQ", 39: "AUTH", 40: "Nonce",
                41: "Notify", 42: "Delete", 43: "Vendor ID", 44: "TSi", 45: "TSr", 46: "Encrypted", 47: "Configuration",
                48: "EAP"}
IKE_PAYLOAD_NOTE = {
    33: "The encryption settings this end offers (or, in a reply, the one it picked).",
    34: "This end's half of the key exchange.",
    35: "Who the initiator says it is.", 36: "Who the responder says it is.",
    39: "The proof of identity (made with the pre-shared key or a certificate).",
    40: "A random number, so every session gets fresh keys.",
    44: "The networks on the initiator's side the tunnel should carry.",
    45: "The networks on the responder's side.",
    46: "Everything else in this message, encrypted: identities, the proof, the networks, even errors.",
}
IKE_NOTIFY = {14: "NO_PROPOSAL_CHOSEN", 17: "INVALID_KE_PAYLOAD", 24: "AUTHENTICATION_FAILED",
              38: "TS_UNACCEPTABLE", 16384: "INITIAL_CONTACT", 16388: "NAT_DETECTION_SOURCE_IP",
              16389: "NAT_DETECTION_DESTINATION_IP", 16390: "COOKIE", 16404: "MULTIPLE_AUTH_SUPPORTED",
              16418: "CHILDLESS_IKEV2_SUPPORTED", 16430: "IKEV2_FRAGMENTATION_SUPPORTED",
              16431: "SIGNATURE_HASH_ALGORITHMS"}
IKE_NOTIFY_NOTE = {
    14: "None of the offered encryption settings is acceptable to the other end.",
    17: "The other end wants a different key-exchange group and asks to start again with it.",
    16388: "A fingerprint of the sender's address and port. If it doesn't match on arrival, a NAT is in "
           "between, and both ends move to UDP 4500.",
    16389: "A fingerprint of the receiver's address and port, for the same NAT check.",
}


def ike(raw: bytes, off: int, layers: list) -> None:
    L = Layer("IKE", raw, off)
    layers.append(L)
    L.add("Initiator SPI", L.need(off, 8).hex(), off, 8,
          "Picked by the end that started the conversation; with the responder's SPI it names this IKE session.")
    rspi = L.need(off + 8, 8)
    L.add("Responder SPI", rspi.hex(), off + 8, 8,
          "All zeros in the very first message: the other end hasn't answered yet." if not any(rspi) else "")
    nxt = u8(L.need(off + 16, 1), 0)
    ver = u8(L.need(off + 17, 1), 0)
    L.add("Version", f"{ver >> 4}.{ver & 15}", off + 17, 1,
          "IKEv2. (IKEv1 is the older, different version.)" if ver >> 4 == 2 else "")
    ex = u8(L.need(off + 18, 1), 0)
    L.add("Exchange", f"{ex} ({IKE_EXCH.get(ex, 'other')})", off + 18, 1, IKE_EXCH_NOTE.get(ex, ""))
    fl = u8(L.need(off + 19, 1), 0)
    resp = bool(fl & 0x20)
    L.add("Flags", ", ".join(([] if not fl & 0x08 else ["from the initiator"]) + (["response"] if resp else ["request"])),
          off + 19, 1, "Every IKE exchange is a request and its response.")
    L.add("Message ID", u32(L.need(off + 20, 4), 0), off + 20, 4,
          "Counts the exchanges in this session; a response repeats its request's ID.")
    total = u32(L.need(off + 24, 4), 0)
    L.add("Length", f"{total} bytes", off + 24, 4)
    L.summary = f"{IKE_EXCH.get(ex, f'exchange {ex}')} {'response' if resp else 'request'}"
    p, end, seen = off + 28, min(len(raw), off + total) if total >= 28 else len(raw), 0
    while nxt and p + 4 <= end and seen < 16:
        seen += 1
        this, plen = nxt, u16(L.need(p + 2, 2), 0)
        nxt = u8(L.need(p, 1), 0)
        name = IKE_PAYLOADS.get(this, f"payload {this}")
        if plen < 4:
            break
        if this == 46:
            n = min(plen, len(raw) - p)
            L.add("Encrypted", f"{plen - 4} bytes", p, n, IKE_PAYLOAD_NOTE[46])
            L.summary += ", encrypted"
            break
        if this == 41 and p + 8 <= len(raw):
            t = u16(L.need(p + 6, 2), 0)
            tn = IKE_NOTIFY.get(t, f"type {t}")
            L.add("Notify", tn, p, min(plen, len(raw) - p), IKE_NOTIFY_NOTE.get(t, ""))
            if t < 16384:
                L.summary += f": {tn}"
        else:
            L.add(name, f"{plen - 4} bytes", p, min(plen, len(raw) - p), IKE_PAYLOAD_NOTE.get(this, ""))
        p += plen


# ---------------------------------------------------------------- DNS

QTYPES = {1: "A", 2: "NS", 5: "CNAME", 6: "SOA", 12: "PTR", 15: "MX", 16: "TXT", 28: "AAAA", 33: "SRV", 65: "HTTPS"}
RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}


def dns_name(raw: bytes, base: int, p: int) -> tuple[str, int]:
    """Read a (possibly compressed) name; returns (name, offset after it)."""
    labels, end, hops = [], None, 0
    while True:
        if p >= len(raw) or hops > 30:
            raise Short()
        n = raw[p]
        if n == 0:
            p += 1
            break
        if n & 0xC0 == 0xC0:
            if end is None:
                end = p + 2
            p = base + (((n & 0x3F) << 8) | raw[p + 1])
            hops += 1
            continue
        labels.append(raw[p + 1:p + 1 + n].decode(errors="replace"))
        p += 1 + n
    return ".".join(labels) or ".", end if end is not None else p


def dns(raw: bytes, off: int, layers: list) -> None:
    L = Layer("DNS", raw, off)
    layers.append(L)
    L.add("ID", f"0x{u16(L.need(off, 2), 0):04x}", off, 2, "Matches a reply to its question.")
    fl = u16(L.need(off + 2, 2), 0)
    resp = bool(fl & 0x8000)
    rcode = fl & 0xF
    L.add("Kind", "response" if resp else "query", off + 2, 2)
    if resp:
        L.add("Result", f"{rcode} ({RCODES.get(rcode, 'other')})", off + 2, 2,
              {3: "NXDOMAIN: the name doesn't exist.",
               2: "SERVFAIL: the server couldn't get an answer (often it can't reach its own upstream).",
               5: "REFUSED: this server won't answer you."}.get(rcode, ""))
    qd, an = u16(L.need(off + 4, 2), 0), u16(L.need(off + 6, 2), 0)
    L.add("Questions / answers", f"{qd} / {an}", off + 4, 4)
    p = off + 12
    qname = ""
    for _ in range(min(qd, 5)):
        name, q = dns_name(raw, off, p)
        qt = u16(L.need(q, 2), 0)
        L.add("Question", f"{name} {QTYPES.get(qt, qt)}", p, q + 4 - p,
              "A = IPv4 address, AAAA = IPv6 address." if qt in (1, 28) else "")
        qname = qname or name
        p = q + 4
    answers = []
    for _ in range(min(an, 10)):
        name, q = dns_name(raw, off, p)
        rt, ttl, rl = u16(L.need(q, 2), 0), u32(L.need(q + 4, 4), 0), u16(L.need(q + 8, 2), 0)
        rd = L.need(q + 10, rl)
        val = (ip4(rd) if rt == 1 and rl == 4 else ip6(rd) if rt == 28 and rl == 16 else
               dns_name(raw, off, q + 10)[0] if rt in (2, 5, 12) else f"{rl} bytes")
        L.add(f"Answer ({QTYPES.get(rt, rt)})", f"{name} → {val}", p, q + 10 + rl - p,
              f"Cached for {ttl} s." if ttl else "")
        answers.append(val)
        p = q + 10 + rl
    L.summary = (f"{'answer' if resp else 'query'} {qname}"
                 + (f" → {', '.join(answers[:3])}" if answers else
                    f" ({RCODES.get(rcode, rcode)})" if resp else ""))


# ---------------------------------------------------------------- DHCP

DHCP_MSG = {1: "DISCOVER", 2: "OFFER", 3: "REQUEST", 4: "DECLINE", 5: "ACK", 6: "NAK", 7: "RELEASE", 8: "INFORM"}
DHCP_NOTE = {1: "A new client shouting \"is there a DHCP server?\" (broadcast, it has no address yet).",
             2: "A server offering an address.", 3: "The client asking for the offered address.",
             5: "Done: the client may use the address.", 6: "Refused: the client must start over."}


def dhcp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("DHCP", raw, off)
    layers.append(L)
    op = u8(L.need(off, 1), 0)
    L.add("Op", {1: "request (from client)", 2: "reply (from server)"}.get(op, op), off, 1)
    L.add("Transaction ID", f"0x{u32(L.need(off + 4, 4), 0):08x}", off + 4, 4, "Ties the four DORA messages together.")
    for name, o, note in (("Client IP", 12, ""),
                          ("Your IP", 16, "The address the server is giving the client."),
                          ("Server IP", 20, ""),
                          ("Relay (giaddr)", 24, "Set when a router relayed this (`ip helper-address`): "
                                                 "the server picks the subnet from it.")):
        v = ip4(L.need(off + o, 4))
        if v != "0.0.0.0" or name == "Your IP":
            L.add(name, v, off + o, 4, note if v != "0.0.0.0" else "")
    L.add("Client MAC", mac(L.need(off + 28, 6)), off + 28, 6)
    p, kind = off + 240, None
    if raw[off + 236:off + 240] == b"\x63\x82\x53\x63":
        while p < len(raw) and raw[p] != 255:
            o = raw[p]
            if o == 0:
                p += 1
                continue
            if p + 1 >= len(raw):
                break
            ln = raw[p + 1]
            v = raw[p + 2:p + 2 + ln]
            if o == 53 and ln >= 1:
                kind = v[0]
                L.add("Message type", f"{kind} ({DHCP_MSG.get(kind, 'other')})", p, 2 + ln, DHCP_NOTE.get(kind, ""))
            elif o in (1, 3, 6, 50, 54) and ln >= 4 and len(v) == ln:
                vals = ", ".join(ip4(v[i:i + 4]) for i in range(0, ln - 3, 4))
                L.add({1: "Subnet mask", 3: "Router (gateway)", 6: "DNS server", 50: "Requested IP",
                       54: "Server ID"}[o], vals, p, 2 + ln)
            elif o == 51 and ln == 4 and len(v) == 4:
                L.add("Lease time", f"{u32(v, 0)} s", p, 6)
            elif o == 12:
                L.add("Hostname", v.decode(errors="replace"), p, 2 + ln)
            p += 2 + ln
    L.summary = DHCP_MSG.get(kind, "BOOTP")


# ---------------------------------------------------------------- 802.3 / LLC / STP

def llc(raw: bytes, off: int, length: int, layers: list) -> None:
    L = Layer("LLC", raw, off)
    layers.append(L)
    dsap = u8(L.need(off, 1), 0)
    L.add("DSAP / SSAP", f"0x{dsap:02x} / 0x{u8(L.need(off + 1, 1), 0):02x}", off, 2,
          "0x42 = spanning tree." if dsap == 0x42 else "")
    L.add("Control", f"0x{u8(L.need(off + 2, 1), 0):02x}", off + 2, 1)
    L.summary = "spanning tree" if dsap == 0x42 else f"DSAP 0x{dsap:02x}"
    if dsap == 0x42:
        stp(raw[:off + length] if length >= 3 else raw, off + 3, layers)
    else:
        data(raw, off + 3, layers)


def bridge_id(b: bytes) -> str:
    return f"{u16(b, 0)}.{mac(b[2:8])}"


def stp(raw: bytes, off: int, layers: list) -> None:
    L = Layer("Spanning tree", raw, off)
    layers.append(L)
    ver = u8(L.need(off + 2, 1), 0)
    L.add("Version", {0: "0 (STP)", 2: "2 (RSTP)", 3: "3 (MSTP)"}.get(ver, ver), off + 2, 1)
    t = u8(L.need(off + 3, 1), 0)
    L.add("BPDU type", {0: "configuration", 0x80: "topology change notice", 2: "RST/MST"}.get(t, t), off + 3, 1,
          "BPDUs are how switches agree on one loop-free tree: one root, and blocked ports wherever a loop "
          "would form. The root sends one every hello time; the others pass it on.")
    L.summary = {0x80: "topology change notice"}.get(t, "BPDU")
    if t == 0x80:
        return
    fl = u8(L.need(off + 4, 1), 0)
    names = [n for b, n in ((1, "TC (topology change)"), (0x80, "TC ack"), (2, "proposal"), (0x40, "agreement"),
                            (0x10, "learning"), (0x20, "forwarding")) if fl & b]
    if ver >= 2:
        role = (fl >> 2) & 3
        names.append({1: "role alternate/backup", 2: "role root", 3: "role designated"}.get(role, "role unknown"))
    L.add("Flags", ", ".join(names) or "none", off + 4, 1,
          "Topology change: MAC tables are being flushed quickly because a link came up or went down."
          if fl & 1 else "")
    root = bridge_id(L.need(off + 5, 8))
    L.add("Root bridge", root, off + 5, 8,
          "The switch everyone agrees is the root: the lowest priority wins, then the lowest MAC. "
          "Priority goes in steps of 4096; the default is 32768 (plus the VLAN number on some switches).")
    cost = u32(L.need(off + 13, 4), 0)
    L.add("Root path cost", cost, off + 13, 4, "0: the sender is the root itself." if cost == 0 else
          "The sender's total cost to reach the root. Lower is better; each switch keeps its cheapest way there.")
    sender = bridge_id(L.need(off + 17, 8))
    L.add("Sender bridge", sender, off + 17, 8)
    pid = u16(L.need(off + 25, 2), 0)
    L.add("Sender port", f"priority {pid >> 12 << 4}, number {pid & 0xFFF}", off + 25, 2,
          "Breaks ties when two paths to the root cost the same.")
    for name, o, note in (("Message age", 27, "Hops from the root, roughly."), ("Max age", 29, "Drop this info after this long without a fresh BPDU."),
                          ("Hello time", 31, "The root sends a BPDU this often."),
                          ("Forward delay", 33, "Time spent listening, then learning, before a port forwards.")):
        L.add(name, f"{u16(L.need(off + o, 2), 0) / 256:g} s", off + o, 2, note)
    L.summary = f"root {root}, cost {cost}, from {sender}"


# ---------------------------------------------------------------- entry point

def decode(raw: bytes) -> dict:
    layers: list[Layer] = []
    truncated = False
    try:
        ethernet(raw, layers)
    except Short:
        truncated = True
    except (IndexError, ValueError, struct.error):
        truncated = True
    return {"layers": [l.out() for l in layers], "length": len(raw), "truncated": truncated}
