# Changelog

What changed in each version of Network Incidents Lab. To update, run the
[install command](docs/install.md#update-stop-remove) again: your labs are kept.

## Unreleased

## 0.2.1 (2027-01-01)

- Fixed: on a cable between two switches, the packet view could show a packet going the wrong way.
- Fixed: packets on different cables could be listed in the wrong order, like a ping reaching the server before the PC sent
  it. They now come in the order they happened, so Step follows a packet from cable to cable.

## 0.2.0 (2026-12-31)

- **Setup checks:** the installer looks at your whole computer first, then lists what's missing (WSL, virtualisation,
  Docker…) and how to fix it, in order. Updating keeps the port you chose.
- **When something fails, the app says why:** what went wrong in plain words and what to do about it, instead of
  "see the job log". It also tells you when Docker has stopped, and reconnects by itself.
- **Memory:** each lab shows how much memory it needs, and you get a warning before starting one that may not fit.
- **Updates:** the app shows its version next to its name, and tells you when a newer one is out.
- **More room:** the side panel runs the full height of the window, with the consoles under the diagram.
- Fixed: with Docker 28 or older, no lab would start.
- Fixed: on a layer 3 switch, a deleted VLAN interface kept its old settings, and they came back when you created it again.
- Fixed: when a link between switches failed or came back, traffic could stay stuck for up to 5 minutes, even though spanning tree
  had found the new path. It now recovers in about 10 seconds.

## 0.1.0 (2026-12-15)

The first release: real routers, switches and firewalls running on your own computer, every packet
animated between them, and incidents to practice troubleshooting.

- **Incidents:** a support ticket, a quietly broken network, a timer, hints, and **Check my fix**, which tests the outcome.
- **Consoles in the browser:** FRR routers that also accept common exam-style commands, a Classic CLI option,
  switch and firewall consoles, and a PC console for hosts (`ipconfig`, `ping`, `tracert`, `nslookup`).
- **Packet animation:** every packet drawn along the cables; pause and step through them; click one to see its
  headers layer by layer, with beginner notes.
- **Lab builder:** draw routers, switches, firewalls, hosts and an Internet connection; addresses, VLANs, OSPF,
  DHCP, NAT and VPNs are filled in.
- **Cable actions:** unplug a cable, slow it down or make it lossy; record a device's traffic for Wireshark.
- **Firewall panel:** zones, rules, NAT and VPNs in a window, running the same commands as the console.
- **Import labs** from [github.com/NetworkIncidents/labs](https://github.com/NetworkIncidents/labs) by pasting a link.
- **Labs included:** OSPF Triangle, Small office and Two offices, with 11 incidents between them.
