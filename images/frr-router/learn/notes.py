"""Plain-English notes for the commands beginners use most.

Each note:
  cmd   the command in FRR template syntax (matched against what was typed,
        so abbreviations and small typos still find it)
  node  where it runs: view/enable = main prompt, config, interface, ospf, bgp,
        or any
  what  one or two sentences: what it does / shows. The first sentence is
        also the one-line summary in `help <topic>`.
  look  optional: what to look for in the output
  tags  extra search words for `help <topic>`

Keep these short and true for the FRR version in the image. Every cmd must
exist in FRR's grammar (tests/test_learn.py checks this).
"""
from __future__ import annotations

import advisor

_RAW = [
    # --- main prompt: looking around ----------------------------------------
    dict(cmd="show ip route", node="enable",
         what="Shows the routing table: for each destination network, where this router sends the packets.",
         look="The letter at the start says how the route was learned: C = directly connected, "
              "O = learned from OSPF, S = static, B = BGP. '>' and '*' mark the route in use. "
              "No line for a destination means no route, so traffic to it is dropped.",
         tags="routes routing table path next hop gateway destination"),
    dict(cmd="show ip route A.B.C.D", node="enable",
         what="Shows how this router would reach one specific address.",
         look="'Routing entry for' names the matching network; 'via' is the next router.",
         tags="route path lookup address reach destination"),
    dict(cmd="show interface brief", node="enable",
         what="Lists every interface with its status and IP address.",
         look="Status should be 'up'. A missing address or a 'down' interface breaks anything behind it.",
         tags="interfaces status up down ip address link port"),
    dict(cmd="show interface IFNAME", node="enable",
         what="Shows the full details of one interface: state, addresses, MTU and counters.",
         look="'is up, line protocol is up' means the link works. Compare MTU with the neighbor.",
         tags="interface status mtu counters link port"),
    dict(cmd="show running-config", node="enable",
         what="Shows the router's whole configuration as it is right now.",
         look="Compare it with a router that works. Look for settings that differ between neighbors.",
         tags="config configuration settings running"),
    dict(cmd="show version", node="enable",
         what="Shows the FRR version and how long it has been running.",
         tags="version uptime software"),
    dict(cmd="ping WORD", node="enable",
         what="Sends test packets to an address and reports whether replies come back.",
         look="Replies mean there's a working path both ways. No replies: check routes on every router along the way.",
         tags="ping reach test connectivity reachability"),
    dict(cmd="traceroute WORD", node="enable",
         what="Lists each router the packets pass through on the way to an address.",
         look="Where the list stops (or shows * * *) is roughly where the path breaks.",
         tags="traceroute path hops route trace"),

    # --- main prompt: OSPF ---------------------------------------------------
    dict(cmd="show ip ospf neighbor", node="enable",
         what="Lists the routers this one is talking OSPF with (its neighbors).",
         look="State 'Full' means the two routers have swapped their maps and routes can flow. "
              "A neighbor that's missing, or stuck in Init or ExStart, means something is blocking it: "
              "mismatched timers or area, a passive interface, or MTU. 2-Way/DROther is normal between "
              "two routers that are neither DR nor BDR.",
         tags="ospf neighbors adjacency peers full state hello"),
    dict(cmd="show ip ospf interface [INTERFACE]", node="enable",
         what="Shows the OSPF settings on each interface: area, cost, hello and dead timers, DR, neighbor count.",
         look="Two routers on the same link must agree on area and Hello/Dead timers. "
              "'No Hellos (Passive interface)' means OSPF won't talk on that interface.",
         tags="ospf interface timers hello dead passive cost area dr"),
    dict(cmd="show ip ospf", node="enable",
         what="Shows the OSPF process as a whole: router ID, areas and how often routes were recalculated.",
         look="Every router needs a different router ID.",
         tags="ospf router-id process areas spf"),
    dict(cmd="show ip ospf database", node="enable",
         what="Shows OSPF's database: the map of routers and links that every router in the area shares.",
         look="Each router in the area should appear under 'Router Link States'. A missing router "
              "means its information isn't reaching this one.",
         tags="ospf database lsdb lsa map topology"),
    dict(cmd="show ip ospf route", node="enable",
         what="Shows the routes OSPF calculated, before they go into the routing table.",
         tags="ospf routes paths"),

    # --- main prompt: BGP ------------------------------------------------------
    dict(cmd="show ip bgp summary", node="enable",
         what="Lists BGP neighbors and whether each session is up.",
         look="A number in the State/PfxRcd column means the session is up and that many routes "
              "arrived. A word like Active or Idle means it isn't connected.",
         tags="bgp neighbors peers sessions summary established"),
    dict(cmd="show ip bgp", node="enable",
         what="Shows the BGP table: every route learned over BGP, with its path.",
         look="'>' marks the best path that's actually used.",
         tags="bgp routes table paths"),

    # --- moving between modes ----------------------------------------------------
    dict(cmd="configure terminal", node="enable",
         what="Enters configuration mode so you can change settings. The prompt changes to (config)#.",
         tags="configure config change settings edit mode conf"),
    dict(cmd="end", node="any",
         what="Leaves configuration mode and goes back to the main prompt.",
         tags="end exit leave back mode"),
    dict(cmd="exit", node="any",
         what="Goes back up one level (from an interface to config, from config to the main prompt).",
         tags="exit leave back up mode"),
    dict(cmd="write memory", node="enable",
         what="Saves the configuration so it survives a restart. In these labs saving is switched off, "
              "so it reports a failure. Your changes still work until the lab is redeployed.",
         tags="save write memory keep"),
    dict(cmd="clear ip ospf process", node="enable",
         what="Restarts OSPF on this router: it drops its neighbors and builds them again.",
         look="Only needed after changing the router ID. Expect a short outage.",
         tags="ospf restart reset clear process"),

    # --- configuration mode ----------------------------------------------------------
    dict(cmd="interface IFNAME", node="config",
         what="Starts configuring one interface. The prompt changes to (config-if)#.",
         tags="interface configure port edit"),
    dict(cmd="router ospf", node="config",
         what="Starts configuring OSPF. The prompt changes to (config-router)#.",
         tags="ospf configure router enable"),
    dict(cmd="router bgp", node="config",
         what="Starts configuring BGP (add your AS number). The prompt changes to (config-router)#.",
         tags="bgp configure router"),
    dict(cmd="ip route A.B.C.D/M A.B.C.D", node="config",
         what="Adds a static route: traffic for the network goes to the given next-hop address.",
         look="The next hop must be on a network this router is directly connected to.",
         tags="static route add default gateway next hop"),
    dict(cmd="hostname WORD", node="config",
         what="Changes the router's name (and its prompt).",
         tags="hostname name"),

    # --- interface settings -------------------------------------------------------------
    dict(cmd="ip address A.B.C.D/M", node="interface",
         what="Gives this interface an IPv4 address, like 10.0.12.1/24.",
         look="Both ends of a link need addresses in the same network.",
         tags="ip address addressing subnet interface"),
    dict(cmd="shutdown", node="interface",
         what="Turns this interface off (`no shutdown` turns it back on).",
         tags="shutdown disable enable interface down up link"),
    dict(cmd="description LINE...", node="interface",
         what="Adds a note to the interface, shown in show interface.",
         tags="description note label interface"),
    dict(cmd="ip ospf passive", node="interface",
         what="Stops OSPF from sending hellos on this interface, while still advertising its network. "
              "Use it on interfaces that face hosts, not routers.",
         look="On a link to another router this stops the neighbor from forming.",
         tags="ospf passive hello interface host"),
    dict(cmd="ip ospf hello-interval (1-65535)", node="interface",
         what="Sets how often (in seconds) OSPF says hello on this interface. The default is 10.",
         look="Must match the router on the other end, or they won't become neighbors.",
         tags="ospf hello timer interval interface"),
    dict(cmd="ip ospf dead-interval (1-65535)", node="interface",
         what="Sets how long (in seconds) to wait without hellos before declaring a neighbor dead. The default is 40.",
         look="Must match the router on the other end.",
         tags="ospf dead timer interval interface"),
    dict(cmd="ip ospf cost (1-65535)", node="interface",
         what="Sets OSPF's cost for this link. OSPF prefers the path with the lowest total cost.",
         look="Raise the cost to make traffic avoid a link.",
         tags="ospf cost metric path prefer interface"),

    # --- inside router ospf -------------------------------------------------------------------
    dict(cmd="network A.B.C.D/M area A.B.C.D", node="ospf",
         what="Turns OSPF on for every interface whose address falls inside this network, in the given area.",
         look="If an interface isn't covered by any network line, OSPF ignores it.",
         tags="ospf network area enable advertise"),
    dict(cmd="ospf router-id A.B.C.D", node="ospf",
         what="Sets this router's OSPF ID. It looks like an IP address but is just a name.",
         look="Every router needs a different one. A change needs `clear ip ospf process` to take effect.",
         tags="ospf router-id id"),
    dict(cmd="passive-interface IFNAME", node="ospf",
         what="Same as `ip ospf passive`, set from the OSPF side: no hellos on that interface.",
         tags="ospf passive interface"),
    dict(cmd="redistribute connected", node="ospf",
         what="Advertises all directly connected networks into OSPF, including ones not covered by a network line.",
         tags="ospf redistribute connected advertise"),
    dict(cmd="default-information originate", node="ospf",
         what="Advertises this router's default route to the other OSPF routers.",
         look="Needs a default route on this router first, unless you add 'always'.",
         tags="ospf default route originate internet"),
]

for _n in _RAW:
    _n["seq"] = advisor.parse(_n["cmd"])

NOTES = _RAW
