// netincidentlab lab builder: draw routers and hosts, connect them, save as a lab.
// Uses app.js globals (state, $, el, esc, api, loadLab, …). The server does all
// interface naming and addressing (app/builder.py); here we only draw.
"use strict";

const B = {
  on: false,
  nodes: [],        // {id, role, x, y}
  links: [],        // {a, b}
  vpns: [],         // {a, b}: site-to-site VPN between two firewalls
  title: "",
  routing: "ospf",
  editing: null,    // lab id being changed, or null for a new lab
  sel: null,        // {node: id} | {link: index}
  tool: "move",     // move | connect
  linkFrom: null,   // node id while drawing a cable
  drag: null,       // {id, dx, dy}
};

const ROUTING_HELP = {
  ospf: "Routers get their addresses and run OSPF. The network works as soon as it converges.",
  addresses: "Routers get their addresses but no routing. You set up OSPF or static routes.",
  blank: "Routers start empty. You add the addresses (the plan is shown in the lab panel) and the routing.",
};

// ---------- enter / leave ----------
async function openBuilder(mode) {
  if (state.incident && state.incident.state === "live") {
    return alertLine("Finish or stop the incident before building a lab.");
  }
  stopCapture();
  let d = { title: "", routing: "ospf", nodes: [], links: [], vpns: [], editing: null };
  if (mode === "edit" && state.lab) {
    try { d = await api(`/api/builder/labs/${state.lab.id}`); } catch (e) { return alertLine(e.message); }
    // labs not made here may have no saved positions: use what's on screen
    d.nodes.forEach((n) => {
      if (n.x == null || n.y == null) Object.assign(n, state.pos[n.id] || { x: W / 2, y: H / 2 });
    });
  }
  $("bVlanNew").value = 1;
  $("bHowto").open = !d.editing;  // fold the how-to away when changing a lab you built
  B.boxFor = undefined;
  Object.assign(B, { on: true, nodes: d.nodes, links: d.links, vpns: d.vpns || [], title: d.title, routing: d.routing,
                     editing: d.editing || null, sel: null, tool: "move", linkFrom: null, drag: null });
  document.body.classList.add("building");
  $("bTitle").value = B.title;
  $("bRouting").value = B.routing;
  $("bRoutingHelp").textContent = ROUTING_HELP[B.routing];
  $("bDelete").hidden = !B.editing;
  $("builderHead").textContent = B.editing ? `Edit lab: ${B.title}` : (mode === "edit" ? "Edit a copy" : "New lab");
  setTool("move");
  bMsg(B.nodes.length ? "" : "Start by adding a router.");
  renderBuilder();
}

function closeBuilder() {
  B.on = false;
  document.body.classList.remove("building");
  if (state.lab) render();
}

// ---------- drawing ----------
// Same rule as the server: each device numbers its ports eth1, eth2, … in link order.
function ifaceNames() {
  const next = {}, out = [];
  for (const l of B.links) {
    next[l.a] = (next[l.a] || 0) + 1;
    next[l.b] = (next[l.b] || 0) + 1;
    // Classic CLI routers call eth1 GigabitEthernet0/0 (learn/classic.py)
    const name = (id) => ((B.nodes.find((n) => n.id === id) || {}).cli === "classic" ? `Gi0/${next[id] - 1}` : `eth${next[id]}`);
    out.push([name(l.a), name(l.b)]);
  }
  return out;
}

function renderBuilder() {
  const svg = $("topo");
  svg.innerHTML = "";
  const gLinks = el("g", {}, svg);
  B.rubber = el("line", { class: "rubber", visibility: "hidden" }, svg);
  const gNodes = el("g", {}, svg);
  const pos = Object.fromEntries(B.nodes.map((n) => [n.id, n]));
  const names = ifaceNames();

  B.links.forEach((l, i) => {
    const a = pos[l.a], b = pos[l.b];
    const sel = B.sel && B.sel.link === i;
    // a wide invisible line makes cables easy to click
    el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: "hitline", "data-blink": i }, gLinks);
    const line = el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, "data-blink": i,
      class: `link-line${sel ? " sel" : ""}${isTrunk(l) && usesVlans() ? " trunk" : ""}` }, gLinks);
    if (!sel && vlanColor(l.vlan)) line.style.stroke = vlanColor(l.vlan);
    drawVlanBadge(gLinks, a, b, { ...l, trunk: isTrunk(l) && usesVlans() });
    for (const [p, q, iface] of [[a, b, names[i][0]], [b, a, names[i][1]]]) {
      const d = Math.hypot(q.x - p.x, q.y - p.y) || 1;
      el("text", { x: p.x + ((q.x - p.x) / d) * 48, y: p.y + ((q.y - p.y) / d) * 48 - 6,
                   class: "iface", "text-anchor": "middle" }, gLinks).textContent = iface;
    }
  });

  // site-to-site VPNs: a dashed tunnel between two firewalls, over the internet
  B.vpns.forEach((v, i) => {
    const a = pos[v.a], b = pos[v.b];
    if (!a || !b) return;
    const sel = B.sel && B.sel.vpn === i;
    el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: "hitline", "data-bvpn": i }, gLinks);
    el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, "data-bvpn": i, class: `vpn-line${sel ? " sel" : ""}` }, gLinks);
    el("text", { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 - 8, class: "vpn-label", "text-anchor": "middle",
                 "data-bvpn": i }, gLinks).textContent = "🔒 VPN";
  });

  for (const n of B.nodes) {
    const g = el("g", { class: "node bnode", "data-bnode": n.id, transform: `translate(${n.x},${n.y})` }, gNodes);
    if (B.sel && B.sel.node === n.id) g.classList.add("sel");
    if (B.linkFrom === n.id) g.classList.add("from");
    nodeShape(g, n.role);
    if (n.type === "dumb") g.classList.add("dumb");
    if (n.type === "l3") g.classList.add("l3");
    el("text", { y: 44, class: "label" }, g).textContent = n.id + ({ dumb: " (dumb)", l3: " (L3)" }[n.type] || "") + (n.cli === "classic" ? " (classic)" : n.cli === "pc" ? " (PC)" : "") + (n.dhcp ? " (DHCP)" : "");
  }
  renderCableBox();
  const warn = [...vlanWarnings(), ...vpnWarnings()];
  $("bWarn").hidden = !warn.length;
  $("bWarn").innerHTML = warn.map((w) => `<li>⚠ ${esc(w)}</li>`).join("");
  const count = (role) => B.nodes.filter((n) => n.role === role).length;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  $("bCount").textContent = [plural(count("router"), "router"), plural(count("switch"), "switch").replace("switchs", "switches"),
    plural(count("host"), "host"), ...(count("firewall") ? [plural(count("firewall"), "firewall")] : []),
    ...(count("internet") ? [`${count("internet")} Internet`] : []), plural(B.links.length, "cable"),
    ...(B.vpns.length ? [plural(B.vpns.length, "VPN")] : [])].join(", ");
}

// ---------- VLANs ----------
const roleOf = (id) => (B.nodes.find((n) => n.id === id) || {}).role;
const isDumb = (id) => (B.nodes.find((n) => n.id === id) || {}).type === "dumb";
const isL3 = (id) => (B.nodes.find((n) => n.id === id) || {}).type === "l3";
// A cable between two switches is a trunk (unless one is dumb); a router's switch port can be one.
const isTrunk = (l) => !!l.trunk || (roleOf(l.a) === "switch" && roleOf(l.b) === "switch" && !isDumb(l.a) && !isDumb(l.b));

// Router selected: which console it gets. Both are the same FRR router underneath.
function renderRouterBox(n) {
  const box = $("bCable");
  box.hidden = false;
  box.innerHTML = `<b>${esc(n.id)}: console</b>
    <label class="opt"><input type="radio" name="bCli" value="frr" ${n.cli !== "classic" ? "checked" : ""}>
      FRR: its own commands (<code>ip address 10.0.0.1/24</code>, ports <code>eth1</code> …). Common Cisco-style habits still work.</label>
    <label class="opt"><input type="radio" name="bCli" value="classic" ${n.cli === "classic" ? "checked" : ""}>
      Classic CLI: the style most courses teach. <code>enable</code>, <code>GigabitEthernet0/0</code>, dotted masks,
      <code>router ospf 1</code> with wildcards.</label>`;
  box.querySelectorAll('input[name="bCli"]').forEach((r) => (r.onchange = () => {
    if (r.value === "classic") n.cli = "classic"; else delete n.cli;
    renderBuilder();
  }));
}

// Host selected: a fixed address, or one from DHCP (its network's router gives it out).
function renderHostBox(n) {
  const box = $("bCable");
  box.hidden = false;
  box.innerHTML = `<b>${esc(n.id)}: address</b>
    <label class="opt"><input type="radio" name="bHostIp" value="fixed" ${n.dhcp ? "" : "checked"}>
      Fixed: set when the lab starts (<code>.10</code>, <code>.11</code> … in its network).</label>
    <label class="opt"><input type="radio" name="bHostIp" value="dhcp" ${n.dhcp ? "checked" : ""}>
      DHCP: it asks for one. The router on its network gives out <code>.100</code> and up, with the gateway
      (and DNS, if the lab has an Internet). See it with <code>show ip dhcp binding</code> in the router's Classic CLI.</label>
    <b>${esc(n.id)}: console</b>
    <label class="opt"><input type="radio" name="bHostCli" value="linux" ${n.cli === "pc" ? "" : "checked"}>
      Linux shell: <code>ip addr</code>, <code>ping</code>, <code>traceroute</code>, <code>curl</code> …</label>
    <label class="opt"><input type="radio" name="bHostCli" value="pc" ${n.cli === "pc" ? "checked" : ""}>
      PC: the commands of a desktop PC's command prompt: <code>ipconfig /all</code>, <code>ping</code>,
      <code>tracert</code>, <code>nslookup</code>, <code>arp -a</code>. Shift-click still opens a Linux shell.</label>`;
  box.querySelectorAll('input[name="bHostIp"]').forEach((r) => (r.onchange = () => {
    if (r.value === "dhcp") n.dhcp = true; else delete n.dhcp;
    renderBuilder();
  }));
  box.querySelectorAll('input[name="bHostCli"]').forEach((r) => (r.onchange = () => {
    if (r.value === "pc") n.cli = "pc"; else delete n.cli;
    renderBuilder();
  }));
}

// Switch selected: managed or dumb.
function renderSwitchBox(n) {
  const box = $("bCable");
  box.hidden = false;
  box.innerHTML = `<b>${esc(n.id)}: switch type</b>
    <label class="opt"><input type="radio" name="bSwType" value="managed" ${n.type !== "dumb" ? "checked" : ""}>
      Managed: VLANs, trunks, a switch CLI (<code>show running-config</code>, <code>switchport</code> …)</label>
    <label class="opt"><input type="radio" name="bSwType" value="l3" ${n.type === "l3" ? "checked" : ""}>
      Layer 3: a managed switch that also routes. Each VLAN gets an <code>interface vlanN</code> (its gateway),
      cables to routers become routed ports, and it runs OSPF like a router.</label>
    <label class="opt"><input type="radio" name="bSwType" value="dumb" ${n.type === "dumb" ? "checked" : ""}>
      Dumb (unmanaged): plug and play, no VLANs, nothing to configure. Everything on it is one network.</label>`;
  box.querySelectorAll('input[name="bSwType"]').forEach((r) => (r.onchange = () => {
    const was = n.type;
    n.type = r.value === "managed" ? undefined : r.value;
    const mine = B.links.filter((x) => x.a === n.id || x.b === n.id);
    const toRouter = (x) => roleOf(x.a === n.id ? x.b : x.a) === "router";
    if (n.type === "l3") {  // cables to routers become routed ports, unless already set up otherwise
      mine.filter((x) => toRouter(x) && !x.trunk && !x.vlan).forEach((x) => (x.routed = true));
    } else if (was === "l3") {
      mine.forEach((x) => delete x.routed);
    }
    if (n.type === "dumb") {  // its cables lose VLAN settings: plain VLAN 1
      for (const l of B.links.filter((x) => x.a === n.id || x.b === n.id)) {
        delete l.vlan; delete l.trunk; delete l.allowed;
        if (roleOf(l.a) === "switch" && roleOf(l.b) === "switch") l.allowed = [1];
      }
    } else {
      for (const l of B.links.filter((x) => (x.a === n.id || x.b === n.id) && x.allowed && x.allowed.join() === "1")) {
        if (!isDumb(l.a === n.id ? l.b : l.a)) delete l.allowed;
      }
    }
    renderBuilder();
  }));
}
// ---------- site-to-site VPNs ----------
// The Internet devices a node is cabled to.
const netsOf = (id) => new Set(B.links.filter((l) => l.a === id || l.b === id)
  .map((l) => (l.a === id ? l.b : l.a)).filter((x) => roleOf(x) === "internet"));
const sharesNet = (a, b) => [...netsOf(a)].some((x) => netsOf(b).has(x));
const vpnIndex = (a, b) => B.vpns.findIndex((v) => (v.a === a && v.b === b) || (v.a === b && v.b === a));

// Firewall selected: which other firewalls it has a VPN to.
function renderFirewallBox(n) {
  const box = $("bCable");
  box.hidden = false;
  const others = B.nodes.filter((x) => x.role === "firewall" && x.id !== n.id).map((x) => x.id);
  const ok = others.filter((o) => sharesNet(n.id, o) || vpnIndex(n.id, o) >= 0);
  let html = `<b>${esc(n.id)}: site-to-site VPN</b>
    <p class="muted">An encrypted tunnel across the internet to another office's firewall: the two office networks
      reach each other as if cabled together, and the internet in between only sees ESP. The builder writes both
      ends (networks, key, rules, <code>nat exempt vpn</code>).</p>`;
  if (!netsOf(n.id).size) {
    html += `<p class="muted">First cable ${esc(n.id)} to an Internet device: the tunnel runs across the internet.</p>`;
  } else if (!ok.length) {
    html += `<p class="muted">Add another firewall (another office) and cable it to the same Internet device,
      then come back here to join them.</p>`;
  } else {
    html += ok.map((o) => `<label class="opt"><input type="checkbox" value="${esc(o)}" ${vpnIndex(n.id, o) >= 0 ? "checked" : ""}>
      VPN to ${esc(o)}</label>`).join("");
  }
  box.innerHTML = html;
  box.querySelectorAll("input[type=checkbox]").forEach((c) => (c.onchange = () => {
    const i = vpnIndex(n.id, c.value);
    if (c.checked && i < 0) B.vpns.push({ a: n.id, b: c.value });
    if (!c.checked && i >= 0) B.vpns.splice(i, 1);
    bMsg(c.checked ? `VPN between ${n.id} and ${c.value}: their inside networks will reach each other through it.`
                   : `Removed the VPN between ${n.id} and ${c.value}.`);
    renderBuilder();
  }));
}

function renderVpnBox(v) {
  const box = $("bCable");
  box.hidden = false;
  box.innerHTML = `<b>VPN ${esc(v.a)} ↔ ${esc(v.b)}</b><p class="muted">A site-to-site IPsec VPN (IKEv2, pre-shared key).
    Both firewalls get a <code>vpn peer</code> block, each the mirror image of the other: their inside networks
    reach each other through it. Press Delete (or 🗑) to remove it.</p>`;
}

function vpnWarnings() {
  return B.vpns.filter((v) => !sharesNet(v.a, v.b))
    .map((v) => `The VPN ${v.a}–${v.b} needs both firewalls cabled to the same Internet device.`);
}

const usesVlans = () => B.links.some((l) => l.trunk || l.allowed || (l.vlan && l.vlan !== 1));

// The settings box for the selected cable. Rebuilt only when the selection
// changes, so typing in it isn't interrupted.
function renderCableBox() {
  const before = B.boxFor;
  renderCableBoxInner();
  const idx = B.sel && B.sel.link != null ? B.sel.link : null;
  if (idx == null || B.boxFor === before) return;  // not a cable, or the box wasn't rebuilt
  const l = B.links[idx];
  const box = $("bCable");
  const net = [l.a, l.b].find((x) => roleOf(x) === "internet");
  if (net) {
    box.innerHTML = `<b>${esc(l.a)} ↔ ${esc(l.b)}</b><p class="muted">The connection to the Internet (${esc(net)}), like a
      real ISP line: its own small network (100.64.x.0/24). ${esc(net)} reaches the real internet through this PC
      and blocks your home network.</p>`;
  }
  // a firewall's port: which zone it's in
  for (const fw of [l.a, l.b].filter((x) => roleOf(x) === "firewall")) {
    const other = fw === l.a ? l.b : l.a;
    const def = roleOf(other) === "internet" ? "outside" : "inside";
    const cur = l.zone || def;
    const div = document.createElement("div");
    div.className = "allowed";
    div.innerHTML = `${esc(fw)}'s port toward ${esc(other)} is in zone:
      ${["inside", "outside", "dmz"].map((z) => `<label class="opt"><input type="radio" name="bZone-${esc(fw)}" value="${z}"
        ${cur === z ? "checked" : ""}> ${z}${{ inside: ": your network, trusted", outside: ": the internet side; NAT goes out here",
        dmz: ": servers others may reach (rules decide)" }[z]}</label>`).join("")}`;
    box.appendChild(div);
    div.querySelectorAll("input").forEach((r) => (r.onchange = () => {
      l.zone = r.value === def ? undefined : r.value;
      renderBuilder();
    }));
  }
}

function renderCableBoxInner() {
  const box = $("bCable");
  const idx = B.sel && B.sel.link != null ? B.sel.link : null;
  const swNode = B.sel && B.sel.node ? B.nodes.find((n) => n.id === B.sel.node && n.role === "switch") : null;
  const fwNode = B.sel && B.sel.node ? B.nodes.find((n) => n.id === B.sel.node && n.role === "firewall") : null;
  const rtNode = B.sel && B.sel.node ? B.nodes.find((n) => n.id === B.sel.node && n.role === "router") : null;
  const hostNode = B.sel && B.sel.node ? B.nodes.find((n) => n.id === B.sel.node && n.role === "host") : null;
  const vpn = B.sel && B.sel.vpn != null ? B.vpns[B.sel.vpn] : null;
  const key = swNode ? `node:${swNode.id}:${swNode.type}`
    : rtNode ? `rt:${rtNode.id}:${rtNode.cli}`
    : hostNode ? `host:${hostNode.id}:${!!hostNode.dhcp}`
    : fwNode ? `fw:${fwNode.id}:${JSON.stringify(B.vpns)}:${B.links.length}`
    : vpn ? `vpn:${vpn.a}-${vpn.b}` : idx == null ? null
    : `${idx}:${B.links[idx].a}-${B.links[idx].b}:${B.links[idx].routed}:${[B.links[idx].a, B.links[idx].b].map((x) => (B.nodes.find((n) => n.id === x) || {}).type).join()}`;
  if (key === B.boxFor) return;
  B.boxFor = key;
  if (swNode) return renderSwitchBox(swNode);
  if (fwNode) return renderFirewallBox(fwNode);
  if (rtNode) return renderRouterBox(rtNode);
  if (hostNode) return renderHostBox(hostNode);
  if (vpn) return renderVpnBox(vpn);
  if (idx == null) { box.hidden = true; return; }
  const l = B.links[idx];
  const ra = roleOf(l.a), rb = roleOf(l.b);
  box.hidden = false;
  if (isDumb(l.a) || isDumb(l.b)) {
    const d = isDumb(l.a) ? l.a : l.b;
    box.innerHTML = `<b>${esc(l.a)} ↔ ${esc(l.b)}</b><p class="muted">${esc(d)} is a dumb switch: its ports have no settings.
      Everything plugged into it is one network (VLAN 1). Click ${esc(d)} to make it a managed switch.</p>`;
    return;
  }
  if (ra !== "switch" && rb !== "switch") {
    box.innerHTML = `<b>${esc(l.a)} ↔ ${esc(l.b)}</b><p class="muted">A direct cable is its own network. VLANs are set on switch ports.</p>`;
    return;
  }
  if (ra === "switch" && rb === "switch") {
    box.innerHTML = `<b>${esc(l.a)} ↔ ${esc(l.b)}</b><p class="muted">Switch to switch: a <b>trunk</b>. It carries VLANs tagged, so each one reaches both switches.</p>
      <div id="bAllowed"></div>`;
    allowedPicker(l, groupOf(l.a));
    return;
  }
  const sw = ra === "switch" ? l.a : l.b, dev = sw === l.a ? l.b : l.a;
  const router = ["router", "firewall"].includes(roleOf(dev));
  const l3 = isL3(sw);
  const mode = l.routed ? "routed" : l.trunk ? "trunk" : "access";
  box.innerHTML = `<b>${esc(sw)} port to ${esc(dev)}</b>
    ${l3 && router ? `<label class="opt"><input type="radio" name="bMode" value="routed" ${mode === "routed" ? "checked" : ""}>
      Routed port (<code>no switchport</code>): its own subnet to ${esc(dev)}, routed by ${esc(sw)}</label>` : ""}
    <label class="opt"><input type="radio" name="bMode" value="access" ${mode === "access" ? "checked" : ""}>
      Access port in VLAN <input id="bVlan" type="number" min="1" max="4094" value="${l.vlan || 1}"></label>
    ${router ? `<label class="opt"><input type="radio" name="bMode" value="trunk" ${mode === "trunk" ? "checked" : ""}>
      Trunk (router-on-a-stick): ${esc(dev)} gets a subinterface in each allowed VLAN and routes between them</label>
      <div id="bAllowed"></div>` : ""}
    <p class="muted">Devices in the same VLAN share a network. Different VLANs are separate networks and need a router
      ${l3 ? `(here, ${esc(sw)} itself: it's a layer 3 switch)` : ""} between them.</p>`;
  const apply = () => {
    const m = router ? box.querySelector('input[name="bMode"]:checked').value : "access";
    const v = Math.min(Math.max(parseInt($("bVlan").value, 10) || 1, 1), 4094);
    l.trunk = m === "trunk" || undefined;
    l.routed = m === "routed" || undefined;
    l.vlan = m !== "access" || v === 1 ? undefined : v;
    if (m !== "trunk") delete l.allowed;
    $("bVlan").disabled = m !== "access";
    if (router) allowedPicker(l, groupOf(sw), m !== "trunk");
    renderBuilder();
  };
  box.querySelectorAll('input[name="bMode"]').forEach((r) => (r.onchange = apply));
  $("bVlan").onchange = apply;
  $("bVlan").disabled = mode !== "access";
  if (router) allowedPicker(l, groupOf(sw), mode !== "trunk");
}

// Switches cabled together, and the VLANs their access ports use (1 if none).
function groupOf(sw) {
  const seen = new Set([sw]), todo = [sw];
  while (todo.length) {
    const s = todo.pop();
    for (const l of B.links) {
      const o = l.a === s ? l.b : l.b === s ? l.a : null;
      if (o && roleOf(o) === "switch" && !seen.has(o)) { seen.add(o); todo.push(o); }
    }
  }
  const vlans = new Set();
  for (const l of B.links) {
    const sws = [l.a, l.b].filter((x) => roleOf(x) === "switch");
    if (sws.length === 1 && seen.has(sws[0]) && !l.trunk && !l.routed) vlans.add(l.vlan || 1);
  }
  if (!vlans.size) vlans.add(1);
  return { switches: seen, vlans: [...vlans].sort((a, b) => a - b) };
}

// "All VLANs" or a chosen list, for one trunk.
function allowedPicker(l, group, hidden = false) {
  const div = $("bAllowed");
  if (!div) return;
  div.hidden = hidden;
  if (hidden) return;
  const all = l.allowed == null;
  const choices = [...new Set([...group.vlans, ...(l.allowed || [])])].sort((a, b) => a - b);
  div.innerHTML = `<div class="allowed">Allowed VLANs on this trunk:
    <label class="opt"><input type="radio" name="bAll" value="all" ${all ? "checked" : ""}> All (also ones added later)</label>
    <label class="opt"><input type="radio" name="bAll" value="some" ${all ? "" : "checked"}> Only these:</label>
    <div class="vchecks">${choices.map((v) => `<label style="${vlanStyle(v)}"><input type="checkbox" value="${v}"
      ${all || l.allowed.includes(v) ? "checked" : ""} ${all ? "disabled" : ""}> ${v}</label>`).join("")}</div></div>`;
  const apply = () => {
    const some = div.querySelector('input[name="bAll"]:checked').value === "some";
    const boxes = [...div.querySelectorAll(".vchecks input")];
    boxes.forEach((c) => (c.disabled = !some));
    if (some) l.allowed = boxes.filter((c) => c.checked).map((c) => Number(c.value));
    else delete l.allowed;
    renderBuilder();
  };
  div.querySelectorAll("input").forEach((i) => (i.onchange = apply));
}

// Not errors, just consequences worth knowing before you deploy.
function vlanWarnings() {
  const out = [], done = new Set();
  const carries = (l, v) => l.allowed == null || l.allowed.includes(v);
  for (const sw of B.nodes.filter((n) => n.role === "switch").map((n) => n.id)) {
    if (done.has(sw)) continue;
    const g = groupOf(sw);
    g.switches.forEach((s) => done.add(s));
    for (const v of g.vlans) {
      // which switches have VLAN v devices, and which can reach each other in VLAN v
      const where = new Set(), routed = [];
      for (const l of B.links) {
        const sws = [l.a, l.b].filter((x) => roleOf(x) === "switch");
        if (sws.length !== 1 || !g.switches.has(sws[0])) continue;
        const dev = sws[0] === l.a ? l.b : l.a;
        if (l.routed) continue;
        if (l.trunk ? carries(l, v) : (l.vlan || 1) === v) {
          where.add(sws[0]);
          if (["router", "firewall"].includes(roleOf(dev))) routed.push(dev);
        }
      }
      if (!where.size) continue;
      const comp = (start) => {
        const seen = new Set([start]), todo = [start];
        while (todo.length) {
          const s = todo.pop();
          for (const l of B.links) {
            if (roleOf(l.a) !== "switch" || roleOf(l.b) !== "switch" || !carries(l, v)) continue;
            const o = l.a === s ? l.b : l.b === s ? l.a : null;
            if (o && !seen.has(o)) { seen.add(o); todo.push(o); }
          }
        }
        return seen;
      };
      const first = comp([...where][0]);
      const cut = [...where].filter((s) => !first.has(s));
      if (cut.length) {
        out.push(`VLAN ${v} is cut off between ${[...first].filter((s) => where.has(s)).join(", ")} and ${cut.join(", ")}: ` +
          `a trunk between them doesn't allow VLAN ${v}, so its devices can't reach each other.`);
      }
      const hosts = B.links.some((l) => !l.trunk && (l.vlan || 1) === v &&
        [l.a, l.b].some((x) => roleOf(x) === "host") && [l.a, l.b].some((x) => g.switches.has(x)));
      const l3here = [...g.switches].some(isL3);  // an L3 switch routes every VLAN of its group
      if (hosts && !routed.length && !l3here && B.nodes.some((n) => ["router", "firewall"].includes(n.role) || n.type === "l3")) {
        out.push(`VLAN ${v} has no router, so its hosts can only reach each other.`);
      }
    }
  }
  return out;
}

function bMsg(text, bad = false) {
  $("bMsg").textContent = text;
  $("bMsg").classList.toggle("bad", bad);
}

// ---------- editing ----------
function addNode(role) {
  const prefix = { router: "r", host: "h", switch: "s", firewall: "fw", internet: "isp" }[role];
  let i = 1;
  while (B.nodes.some((n) => n.id === `${prefix}${i}`)) i++;
  // first free spot on a spiral around the middle
  let x = W / 2, y = H / 2;
  for (let k = 0; k < 200; k++) {
    const a = k * 0.9, rad = 20 * Math.sqrt(k) * 2.2;
    x = W / 2 + Math.cos(a) * rad * 1.4;
    y = H / 2 + Math.sin(a) * rad;
    if (x > 40 && x < W - 40 && y > 40 && y < H - 60 && B.nodes.every((n) => Math.hypot(n.x - x, n.y - y) > 140)) break;
  }
  B.nodes.push({ id: `${prefix}${i}`, role, x: Math.round(x), y: Math.round(y) });
  B.sel = { node: `${prefix}${i}` };
  const settings = { host: "its address (fixed or DHCP) and its console (Linux or PC)",
    router: "its console (FRR or Classic CLI)", switch: "its type (managed, layer 3 or dumb)" }[role];
  bMsg((B.nodes.length === 1 ? "Drag it where you like. Add another, then use Connect to cable them. " : "")
    + (settings ? `Pick ${settings} on the right, or click it later.` : ""));
  renderBuilder();
  // Point at the new device's settings so they're noticed, not hidden below the fold.
  const box = $("bCable");
  if (settings && !box.hidden) {
    box.classList.remove("nudge");
    void box.offsetWidth; // restart the pulse
    box.classList.add("nudge");
    box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

function addLink(a, b) {
  const role = (id) => B.nodes.find((n) => n.id === id).role;
  const ports = (id) => B.links.filter((l) => l.a === id || l.b === id).length;
  if (a === b) return;
  if (B.links.some((l) => (l.a === a && l.b === b) || (l.a === b && l.b === a))) {
    return bMsg(`${a} and ${b} are already connected.`, true);
  }
  for (const id of [a, b]) {
    if (role(id) === "host" && ports(id)) {
      return bMsg(`${id} is a host, and hosts have one network port. It's already connected. ` +
        "To put several devices on one network, connect them all to a switch.", true);
    }
    if (role(id) === "internet") {
      const other = id === a ? b : a;
      if (!["router", "firewall"].includes(role(other))) {
        return bMsg(`Connect ${id} (the Internet) to a router or a firewall: it's your network's way out, like a modem.`, true);
      }
      // one cable per site; only one of them may be a plain router (a router can't NAT)
      const plain = B.links.filter((l) => l.a === id || l.b === id).map((l) => (l.a === id ? l.b : l.a))
        .filter((x) => role(x) === "router");
      if (role(other) === "router" && plain.length) {
        return bMsg(`${id} already connects to router ${plain[0]}. Only one plain router can use the Internet ` +
          "(a router can't NAT): make this site's device a firewall.", true);
      }
    }
  }
  const link = { a, b };
  // a new switch port goes in the "VLAN for new cables"
  const v = parseInt($("bVlanNew").value, 10) || 1;
  if ((role(a) === "switch") !== (role(b) === "switch") && !isDumb(a) && !isDumb(b) && v > 1 && v <= 4094) link.vlan = v;
  if (role(a) === "switch" && role(b) === "switch" && (isDumb(a) || isDumb(b))) link.allowed = [1];
  if (role(a) === "router" && isL3(b) || role(b) === "router" && isL3(a)) { delete link.vlan; link.routed = true; }
  B.links.push(link);
  B.sel = { link: B.links.length - 1 };
  bMsg(`Connected ${a} and ${b}${link.vlan ? ` (VLAN ${link.vlan})` : ""}.`);
}

function deleteSelected() {
  if (!B.sel) return;
  if (B.sel.node) {
    const id = B.sel.node;
    B.nodes = B.nodes.filter((n) => n.id !== id);
    B.links = B.links.filter((l) => l.a !== id && l.b !== id);
    B.vpns = B.vpns.filter((v) => v.a !== id && v.b !== id);
  } else if (B.sel.vpn != null) {
    B.vpns.splice(B.sel.vpn, 1);
  } else {
    B.links.splice(B.sel.link, 1);
  }
  B.sel = null;
  renderBuilder();
}

function renameNode(id) {
  const n = B.nodes.find((x) => x.id === id);
  const name = prompt("New name (lowercase letters, digits and -):", id);
  if (!name || name === id) return;
  if (!/^[a-z][a-z0-9-]{0,14}$/.test(name)) return bMsg("Names are lowercase letters, digits and -, starting with a letter (max 15).", true);
  if (B.nodes.some((x) => x.id === name)) return bMsg(`There's already a device called ${name}.`, true);
  for (const l of [...B.links, ...B.vpns]) { if (l.a === id) l.a = name; if (l.b === id) l.b = name; }
  n.id = name;
  B.sel = { node: name };
  renderBuilder();
}

function setTool(t) {
  B.tool = t;
  B.linkFrom = null;
  $("bConnect").classList.toggle("on", t === "connect");
  $("topo").classList.toggle("connecting", t === "connect");
  if (t === "connect") bMsg("Drag from one device to another to connect them (or click one, then the other).");
  if (B.on) renderBuilder();
}

// ---------- pointer ----------
function svgPoint(e) {
  const p = $("topo").createSVGPoint();
  p.x = e.clientX; p.y = e.clientY;
  return p.matrixTransform($("topo").getScreenCTM().inverse());
}

function hitNode(e) {
  const t = document.elementFromPoint(e.clientX, e.clientY);
  const g = t && t.closest("[data-bnode]");
  return g ? g.dataset.bnode : null;
}

function showRubber(from, pt) {
  const n = B.nodes.find((x) => x.id === from);
  Object.entries({ x1: n.x, y1: n.y, x2: pt.x, y2: pt.y, visibility: "visible" })
    .forEach(([k, v]) => B.rubber.setAttribute(k, v));
}

function onDown(e) {
  if (!B.on || e.button !== 0) return;
  const t = e.target;
  const nodeId = t.closest("[data-bnode]")?.dataset.bnode;
  const link = t.closest("[data-blink]")?.dataset.blink;
  const vpnHit = t.closest("[data-bvpn]")?.dataset.bvpn;
  const connecting = B.tool === "connect" || e.shiftKey;
  if (nodeId && connecting) {
    if (B.linkFrom && B.linkFrom !== nodeId) {   // second click of click-click
      addLink(B.linkFrom, nodeId);
      B.linkFrom = null;
      return renderBuilder();
    }
    B.linkFrom = nodeId;
    renderBuilder();
    showRubber(nodeId, svgPoint(e));
  } else if (nodeId) {
    const n = B.nodes.find((x) => x.id === nodeId);
    const p = svgPoint(e);
    B.sel = { node: nodeId };
    B.drag = { id: nodeId, dx: n.x - p.x, dy: n.y - p.y };
    renderBuilder();
  } else if (vpnHit != null) {
    B.sel = { vpn: Number(vpnHit) };
    renderBuilder();
  } else if (link != null) {
    B.sel = { link: Number(link) };
    renderBuilder();
  } else {
    B.sel = null;
    B.linkFrom = null;
    renderBuilder();
  }
  e.preventDefault();
}

function onMove(e) {
  if (!B.on) return;
  if (B.drag) {
    const p = svgPoint(e), n = B.nodes.find((x) => x.id === B.drag.id);
    n.x = Math.round(Math.min(Math.max(p.x + B.drag.dx, 30), W - 30));
    n.y = Math.round(Math.min(Math.max(p.y + B.drag.dy, 30), H - 30));
    renderBuilder();
  } else if (B.linkFrom) {
    showRubber(B.linkFrom, svgPoint(e));
  }
}

function onUp(e) {
  if (!B.on) return;
  B.drag = null;
  if (B.linkFrom) {
    const target = hitNode(e);
    if (target && target !== B.linkFrom) {   // released on another device: drag-to-connect
      addLink(B.linkFrom, target);
      B.linkFrom = null;
      renderBuilder();
    }  // released on the same device: wait for a click on the other one
  }
}

function onKey(e) {
  if (!B.on || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
  if (e.key === "Delete" || e.key === "Backspace") { deleteSelected(); e.preventDefault(); }
  if (e.key === "Escape") { B.linkFrom = null; B.sel = null; renderBuilder(); }
}

// ---------- save / delete ----------
async function waitStopped(labId) {
  for (let i = 0; i < 120; i++) {
    const s = await api(`/api/labs/${labId}/status`);
    const busy = s.job && s.job.state === "running";
    if (!busy && !Object.values(s.nodes).some((x) => x === "running")) return;
    bMsg("Stopping the running lab…");
    await new Promise((r) => setTimeout(r, 2000));
  }
  throw new Error("the lab didn't stop; check the job log");
}

async function saveLab() {
  const body = { title: $("bTitle").value, routing: $("bRouting").value,
                 nodes: B.nodes, links: B.links, vpns: B.vpns, replace: B.editing };
  const btn = $("bSave");
  btn.disabled = true;
  try {
    let r = await fetch("/api/builder/labs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (r.status === 409) {
      if (!confirm("This lab is running. Destroy it and save your changes?")) return;
      await api(`/api/labs/${B.editing}/destroy`, { method: "POST" });
      await waitStopped(B.editing);
      r = await fetch("/api/builder/labs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    }
    const res = await r.json();
    if (!r.ok) return bMsg(res.detail || r.statusText, true);
    closeBuilder();
    await refreshLabs(res.id);
    alertLine(`Saved "${body.title || "My lab"}". Click Deploy to start it.`);
  } catch (e) {
    bMsg(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function deleteLab() {
  if (!B.editing || !confirm(`Delete the lab "${B.title}"? This removes its files and can't be undone.`)) return;
  const r = await fetch(`/api/builder/labs/${B.editing}`, { method: "DELETE" });
  if (!r.ok) return bMsg((await r.json().catch(() => ({}))).detail || r.statusText, true);
  closeBuilder();
  await refreshLabs(null);
}

// ---------- wiring ----------
function initBuilder() {
  $("newLabBtn").onclick = () => openBuilder("new");
  $("editLabBtn").onclick = () => openBuilder("edit");
  $("bAddRouter").onclick = () => addNode("router");
  $("bAddHost").onclick = () => addNode("host");
  $("bAddSwitch").onclick = () => addNode("switch");
  $("bAddFirewall").onclick = () => addNode("firewall");
  $("bAddInternet").onclick = () => addNode("internet");
  $("bConnect").onclick = () => setTool(B.tool === "connect" ? "move" : "connect");
  $("bDeleteSel").onclick = deleteSelected;
  $("bSave").onclick = saveLab;
  $("bCancel").onclick = closeBuilder;
  $("bDelete").onclick = deleteLab;
  $("bRouting").onchange = () => ($("bRoutingHelp").textContent = ROUTING_HELP[$("bRouting").value]);
  $("bRoutingHelp").textContent = ROUTING_HELP.ospf;
  const svg = $("topo");
  svg.addEventListener("pointerdown", onDown);
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  window.addEventListener("keydown", onKey);
  svg.addEventListener("dblclick", (e) => {
    const id = B.on && e.target.closest("[data-bnode]")?.dataset.bnode;
    if (id) renameNode(id);
  });
}

initBuilder();
