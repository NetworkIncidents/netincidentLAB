# netincidentlab router: real FRR, set up for learning labs.
#
# Built automatically by netincidentlab the first time a lab uses it (and again
# whenever this folder changes), so there's nothing to pull or build by hand.
# The tag follows the FRR version underneath.
#
# Manual build, from the repo folder:
#   docker build -t netincidentlab/frr-router:10.1.0 images/frr-router
#
# What it adds on top of stock FRR:
#   - the learning shell (learn/): interactive `vtysh` sessions get beginner
#     tips under FRR's errors (did you mean, wrong mode, `do show`, what comes
#     next) plus `explain <command>` and `help <topic>`, and live-state tips
#     after OSPF/interface/route commands and failed pings (nudges only while
#     an incident runs). `vtysh -c` and scripts get plain vtysh.
#     Tests: tests/test_learn.py
#   - a background OSPF hello watcher feeding those tips (learn/hellowatch.py)
#   - switch mode (NETINCIDENTLAB_ROLE=switch): no FRR; the node is a Linux bridge
#     with a switch CLI (`switch`: show running-config, show vlan, switchport
#     …) and a startup config applied by `switch boot` (learn/switch.py).
#     Tests: tests/test_switch.py
#   - firewall mode (NETINCIDENTLAB_ROLE=firewall): FRR for routing plus a
#     stateful firewall (nftables) with its own CLI: zones, numbered rules,
#     NAT, port forwards and site-to-site IPsec VPNs (strongSwan underneath,
#     started only when a VPN is configured) (learn/firewall.py).
#     Tests: tests/test_firewall.py
#   - Internet mode (NETINCIDENTLAB_ROLE=internet): keeps Docker's network,
#     NATs the lab out, blocks private ranges, DNS + a test page
#     (learn/internet.py)
#   - DHCP server and relay for routers (learn/dhcp.py, dnsmasq with its DNS
#     off): pools and `ip helper-address` from the Classic CLI, `dhcp boot` at
#     lab start. Tests: tests/test_dhcp.py
#   - tcpdump, so learners can capture from the router's own shell
#   - a default daemons file (zebra, ospfd, bgpd) and an empty vtysh.conf,
#     so labs only need to supply frr.conf
#   - a vtysh wrapper that keeps the console free of startup warnings
#   - IP forwarding switched on at boot, like a real router
# A lab can still bind its own /etc/frr/daemons or vtysh.conf to override these.

FROM quay.io/frrouting/frr:10.1.0

RUN apk add --no-cache tcpdump nftables conntrack-tools dnsmasq curl strongswan

COPY --chmod=644 daemons vtysh.conf /etc/frr/
COPY --chmod=644 strongswan-netincidentlab.conf /etc/strongswan.d/netincidentlab.conf
COPY --chmod=755 vtysh switch firewall internet classic dhcp /usr/local/bin/
COPY --chmod=755 start /usr/local/sbin/netincidentlab-start

# Learning shell (see learn/shell.py). Uses the image's own python3.
# FRR's full command grammar, per mode, for typo and wrong-mode tips;
# --dryrun lets vtysh list it without any daemons running.
COPY --chmod=644 learn/*.py /usr/local/lib/netincidentlab/learn/
# Console `ping` sends 5 packets like IOS, `traceroute` skips DNS (learn/ios.py)
COPY --chmod=755 ios-bin/ /usr/local/lib/netincidentlab/ios-bin/
RUN mkdir -p /usr/local/share/netincidentlab \
 && /usr/bin/vtysh --dryrun -c "find ." > /usr/local/share/netincidentlab/commands.txt \
 && test "$(wc -l < /usr/local/share/netincidentlab/commands.txt)" -gt 1000 \
 && python3 -m py_compile /usr/local/lib/netincidentlab/learn/*.py

LABEL org.opencontainers.image.title="netincidentlab frr-router" \
      org.opencontainers.image.description="FRR set up for netincidentlab learning labs" \
      org.opencontainers.image.licenses="GPL-2.0-or-later"

ENTRYPOINT ["/sbin/tini", "--"]
CMD ["/usr/local/sbin/netincidentlab-start"]
