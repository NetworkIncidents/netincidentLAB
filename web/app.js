// netincidentlab front-end: topology canvas, packet animation, consoles.
"use strict";

const PROTOS = {
  ICMP: "#4ade80", ARP: "#facc15", OSPF: "#60a5fa", BGP: "#c084fc", TCP: "#fb923c",
  UDP: "#22d3ee", DNS: "#2dd4bf", DHCP: "#f472b6", IKE: "#fda4af", ESP: "#f87171", L2: "#94a3b8", OTHER: "#e5e7eb",
};
// VLAN colours for cables and tags (VLAN 1, the default, stays plain).
const VLAN_COLORS = ["#f472b6", "#a78bfa", "#34d399", "#fbbf24", "#60a5fa", "#fb7185", "#2dd4bf", "#fdba74"];
const vlanColor = (v) => (!v || v === 1 ? null : VLAN_COLORS[((v % 10 === 0 ? v / 10 : v) - 1 + 800) % VLAN_COLORS.length]);
const vlanStyle = (v) => (vlanColor(v) ? `color:${vlanColor(v)};border-color:${vlanColor(v)}` : "");
// Label + colour for a cable's VLAN setting ({vlan, trunk}), or null for a plain cable.
function vlanBadge(l) {
  if (l.trunk) return { text: l.allowed ? `trunk: ${l.allowed.join(",") || "none"}` : "trunk", color: null };
  if (l.vlan && l.vlan !== 1) return { text: `VLAN ${l.vlan}`, color: vlanColor(l.vlan) };
  return null;
}
// The middle-of-cable label: VLAN (if any) and the cable's subnet (if known).
function drawVlanBadge(parent, a, b, l, net) {
  const badge = vlanBadge(l);
  const text = [badge && badge.text, net].filter(Boolean).join(" · ");
  if (!text) return;
  const t = el("text", { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 - 7, class: "vlan-label", "text-anchor": "middle" }, parent);
  if (badge && badge.color) t.setAttribute("fill", badge.color);
  t.textContent = text;
}

// ---------- IP addresses (from the lab's files, see labs.py) ----------
const ipInt = (ip) => ip.split(".").reduce((n, o) => n * 256 + Number(o), 0);
const intIp = (n) => [24, 16, 8, 0].map((s) => (n >>> s) & 255).join(".");
function ipNet(cidr) {
  const [ip, len] = cidr.split("/");
  const bits = Number(len);
  const mask = bits === 0 ? 0 : (0xffffffff << (32 - bits)) >>> 0;
  return `${intIp((ipInt(ip) & mask) >>> 0)}/${bits}`;
}
// Short form of an address inside a subnet that's already labelled: ".1" for a /24.
function ipShort(cidr) {
  const [ip, len] = cidr.split("/");
  const keep = Math.max(1, Math.ceil((32 - Number(len)) / 8));
  return "." + ip.split(".").slice(4 - keep).join(".");
}
const plainIp = (cidr) => cidr.split("/")[0];
// The subnet a cable is on: from an end with a single address (not a trunk).
function linkNet(l) {
  for (const e of [l.a, l.b]) if (e.ips && e.ips.length === 1) return ipNet(e.ips[0].ip);
  return null;
}
// A port's name as its own console calls it: Classic CLI routers (opt.console: classic)
// say Gi0/0 for eth1, Gi0/1.10 for eth2.10 (same rule as learn/classic.py).
function portName(node, iface) {
  const n = state.lab && state.lab.nodes.find((x) => x.id === node);
  const m = /^eth(\d+)(\.\d+)?$/.exec(iface || "");
  if (n && (n.console || [])[0] === "classic" && m && +m[1] >= 1) return `Gi0/${m[1] - 1}${m[2] || ""}`;
  return iface;
}
// Text at a port: "eth1 .1" (subnet shown mid-cable) or "eth2 .1" for a trunk's subinterfaces.
function portLabel(e, net) {
  const name = portName(e.node, e.iface);
  if (!state.showIps || !e.ips || !e.ips.length) return name;
  const shorts = [...new Set(e.ips.map((x) => (net && ipNet(x.ip) === net) || e.ips.length > 1 ? ipShort(x.ip) : plainIp(x.ip)))];
  return `${name} ${shorts.join("/")}`;
}
const SVG_NS = "http://www.w3.org/2000/svg";
const W = 900, H = 560;
const $ = (id) => document.getElementById(id);

const state = {
  lab: null,
  pos: {},             // node id -> {x, y}
  capWs: null,
  paused: false,
  queue: [],           // buffered packets while paused
  filters: new Set(Object.keys(PROTOS)),
  speed: 1,
  inFlight: 0,
  focus: null,         // node id when capturing one device only
  showIps: (() => { try { return localStorage.getItem("pl.showIps") !== "0"; } catch (_) { return true; } })(),
  recording: {},       // node id -> seconds, while recording a .pcapng
  nodeStates: {},      // node id -> docker state ("running", "exited"…), from /status
  recSince: {},        // node id -> Date.now() the recording started
  consoles: {},        // key -> {term, fit, ws, tab, pane}
  activeConsole: null,
  pollTimer: null,
};

// ---------- API ----------
async function api(path, opts) {
  let r;
  try {
    r = await fetch(path, opts);
  } catch (_) {  // no answer at all: Docker stopped, or the app is restarting
    throw Object.assign(new Error("The app isn't answering. Is Docker running?"), { offline: true });
  }
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `the app answered with an error (${r.status})`);
  return r.json();
}
const wsUrl = (p) => `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${p}`;

// ---------- boot ----------
async function boot() {
  const health = await api("/api/health").catch(() => ({}));
  $("demoBadge").hidden = !health.demo;
  state.version = health.version || "";

  buildFilters();
  $("labSelect").onchange = () => loadLab($("labSelect").value);
  await refreshLabs(null);

  $("deployBtn").onclick = () => labAction("deploy");
  $("destroyBtn").onclick = () => labAction("destroy");
  $("captureBtn").onclick = toggleCapture;
  $("pauseBtn").onclick = togglePause;
  $("stepBtn").onclick = step;
  $("speed").oninput = (e) => (state.speed = parseFloat(e.target.value));
  $("clearLog").onclick = () => { $("packetLog").innerHTML = ""; };
  $("showIps").checked = state.showIps;
  $("showIps").onchange = (e) => {
    state.showIps = e.target.checked;
    try { localStorage.setItem("pl.showIps", state.showIps ? "1" : "0"); } catch (_) {}
    if (state.lab && !(typeof B !== "undefined" && B.on)) render();
  };
  $("nodeLook").value = nodeLook;
  $("nodeLook").onchange = (e) => {
    nodeLook = e.target.value;
    try { localStorage.setItem("pl.nodeLook", nodeLook); } catch (_) {}
    if (typeof B !== "undefined" && B.on) renderBuilder();
    else if (state.lab) { render(); pollStatus(); }
  };
  $("capScope").onclick =(e) => { if (e.target.dataset.all != null) captureNode(null); };
  document.addEventListener("click", hideMenu);
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    hideMenu();
    if (!$("pktPanel").hidden && !document.querySelector("dialog[open]")) hidePacket();
  });
  window.addEventListener("blur", hideMenu);
  $("topo").addEventListener("contextmenu", (e) => e.preventDefault());
  initWelcome();
  checkForUpdate();
}

// Fill the lab dropdown and open `selectId` (or the current / first lab).
async function refreshLabs(selectId) {
  const labs = await api("/api/labs");
  state.labs = labs;
  const sel = $("labSelect");
  sel.innerHTML = labs.map((l) => `<option value="${esc(l.id)}">${esc(l.title)}</option>`).join("");
  // the lab asked for, else the open one, else the last one used, else the first of the learning path
  let last = null;
  try { last = localStorage.getItem("pl.lab"); } catch (_) {}
  const starter = labs.filter((l) => l.welcome).sort((a, b) => (a.welcome.order || 99) - (b.welcome.order || 99))[0];
  const want = [selectId, state.lab && state.lab.id, last, starter && starter.id].find((id) => id && labs.some((l) => l.id === id))
    || (labs[0] && labs[0].id);
  if (want) {
    sel.value = want;
    await loadLab(want);
  } else {
    state.lab = null;
    $("topo").innerHTML = "";
    $("labTitle").textContent = "No labs yet. Click ＋ New lab to build one.";
  }
}

const LAB_BUTTONS = ["deployBtn", "destroyBtn", "captureBtn", "editLabBtn", "exportBtn"];

// A lab with a mistake in its files: say what it is, and leave the rest of the app usable.
function cantOpen(id, e) {
  state.lab = null;
  state.incident = null;
  state.incidentList = [];
  $("topo").innerHTML = "";
  $("labTitle").textContent = `${id}: this lab can't be opened`;
  $("labDesc").textContent = e.message;
  $("labObjectives").innerHTML = "";
  for (const p of ["labNote", "labExam", "labMemory"]) $(p).hidden = true;
  $("jobStatus").textContent = "";
  LAB_BUTTONS.forEach((b) => { $(b).disabled = true; });
  renderIncident();
}

async function loadLab(id) {
  stopCapture();
  hidePacket();
  clearInterval(state.pollTimer);
  state.memory = null;
  renderTrouble(null);
  try {
    state.lab = await api(`/api/labs/${id}`);
  } catch (e) {
    return cantOpen(id, e);
  }
  LAB_BUTTONS.forEach((b) => { $(b).disabled = false; });
  try { localStorage.setItem("pl.lab", id); } catch (_) {}
  const lab = state.lab;
  $("editLabBtn").textContent = lab.builder ? "Edit lab" : "Edit a copy";
  $("editLabBtn").title = lab.builder ? "Change this lab in the lab builder"
    : "Open a copy of this lab in the lab builder (the original stays as it is)";
  $("labTitle").textContent = lab.title;
  $("labDesc").textContent = lab.description || "";
  $("labObjectives").innerHTML = (lab.objectives || [])
    .map((o) => `<li>${esc(o).replace(/`([^`]+)`/g, "<code>$1</code>")}</li>`).join("");
  $("labNote").textContent = lab.note ? `ℹ ${lab.note.trim()}` : "";
  $("labNote").hidden = !lab.note;
  const np = lab.network_plus || [];
  $("labExam").innerHTML = np.length
    ? `<span class="muted">Network+ (N10-009):</span> ` + np.map((o) => `<span class="exam-tag">${esc(o)}</span>`).join(" ")
    : "";
  $("labExam").hidden = !np.length;
  layout(lab.nodes);
  render();
  await loadIncidents();
  pollStatus();
  state.pollTimer = setInterval(() => { pollStatus(); pollIncident(); }, 2000);
}

// ---------- topology ----------
function layout(nodes) {
  state.pos = {};
  const missing = nodes.filter((n) => n.x == null || n.y == null);
  nodes.forEach((n) => { if (n.x != null && n.y != null) state.pos[n.id] = { x: n.x, y: n.y }; });
  missing.forEach((n, i) => {
    const a = (i / missing.length) * Math.PI * 2 - Math.PI / 2;
    state.pos[n.id] = { x: W / 2 + Math.cos(a) * 220, y: H / 2 + Math.sin(a) * 200 };
  });
}

function el(tag, attrs = {}, parent) {
  const e = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}

function render() {
  state.discKey = null;  // the next status poll re-marks disconnected cables on the fresh drawing
  const svg = $("topo");
  svg.innerHTML = "";
  const gLinks = el("g", {}, svg);
  state.pktLayer = el("g", {}, svg);
  const gNodes = el("g", {}, svg);

  for (const l of state.lab.links) {
    const a = state.pos[l.a.node], b = state.pos[l.b.node];
    const line = el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: `link-line${l.trunk ? " trunk" : ""}`, id: `link-${l.id}` }, gLinks);
    if (vlanColor(l.vlan)) line.style.stroke = vlanColor(l.vlan);
    const net = state.showIps ? linkNet(l) : null;
    drawVlanBadge(gLinks, a, b, l, net);
    // right-click a cable: unplug it, slow it down (cables.py). A wide invisible
    // line on top so the 3px cable is easy to hit.
    const hit = el("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: "link-hit" }, gLinks);
    el("title", {}, hit).textContent = `${l.a.node} ${portName(l.a.node, l.a.iface)} ↔ ${l.b.node} ${portName(l.b.node, l.b.iface)}\nRight-click to unplug it or slow it down`;
    hit.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      e.stopPropagation();
      showCableMenu(l, e.clientX, e.clientY);
    });
    // interface labels ~48px from each end, with the port's address
    for (const [p, q, e] of [[a, b, l.a], [b, a, l.b]]) {
      const d = Math.hypot(q.x - p.x, q.y - p.y) || 1;
      const t = el("text", { x: p.x + ((q.x - p.x) / d) * 48, y: p.y + ((q.y - p.y) / d) * 48 - 6, class: "iface", "data-link": l.id, "text-anchor": "middle" }, gLinks);
      t.textContent = portLabel(e, net);
      if (e.ips && e.ips.length) {
        el("title", {}, t).textContent = e.ips.map((x) => `${portName(e.node, x.if)} ${x.ip}`).join("\n");
      }
    }
  }

  for (const n of state.lab.nodes) {
    const p = state.pos[n.id];
    const g = el("g", { class: "node", id: `node-${n.id}`, transform: `translate(${p.x},${p.y})` }, gNodes);
    nodeShape(g, n.role);
    el("text", { y: 44, class: "label" }, g).textContent = n.id + ({ dumb: " (dumb)", l3: " (L3)" }[n.switch_type] || "");
    if (n.switch_type === "dumb") g.classList.add("dumb");
    if (n.switch_type === "l3") g.classList.add("l3");
    // hosts: their address under the name (it's what you ping)
    const hostIps = Object.values(n.addrs || {}).flat();
    if (state.showIps && n.role === "host" && (hostIps.length || (n.dhcp || []).length)) {
      // a DHCP host's address isn't in the lab's files: it gets one when the lab starts
      el("text", { y: 57, class: "ipaddr" }, g).textContent = hostIps.length ? hostIps.map(plainIp).join(", ") : "DHCP";
    }
    // layer 3 switches: their VLAN interfaces (SVIs), each VLAN's gateway
    const svis = Object.entries(n.addrs || {}).filter(([i]) => /^vlan\d+$/.test(i));
    if (state.showIps && svis.length) {
      svis.forEach(([i, al], k) => {
        el("text", { y: 57 + k * 12, class: "ipaddr" }, g).textContent = `${i} ${al.map(plainIp).join(", ")}`;
      });
    }
    const title = el("title", {}, g);
    title.textContent = `${n.id}\n${n.image}\nconsole: ${n.console.join(" ")}`;
    g.addEventListener("click", (e) => openConsole(n.id, e.shiftKey));
    g.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      e.stopPropagation();
      showMenu(n, e.clientX, e.clientY);
    });
  }
  state.cableLayer = el("g", {}, svg);
  state.cablesKey = null;  // redraw the cable marks on the fresh drawing
  renderCables();
  applyFocus();
}

// A device's shape, the same on the lab canvas and in the builder: network-diagram
// icons (drawn here, no vendor icon files) or the simple shapes, as the header's
// "Devices" choice says. Either way the outline is `.body`, which shows the node state.
const CLOUD = "M-28 14 A10 10 0 0 1 -22 -4 A14 14 0 0 1 4 -14 A13 13 0 0 1 26 -2 A9 9 0 0 1 26 14 Z";
let nodeLook = (() => { try { return localStorage.getItem("pl.nodeLook") || "icons"; } catch (_) { return "icons"; } })();

// a line from (x1,y1) to (x2,y2) with an arrowhead at (x2,y2)
function arrowPath(x1, y1, x2, y2, head = 5) {
  const a = Math.atan2(y2 - y1, x2 - x1), s = 0.5;
  const h = (t) => `${(x2 - head * Math.cos(a + t)).toFixed(1)} ${(y2 - head * Math.sin(a + t)).toFixed(1)}`;
  return `M${x1} ${y1} L${x2} ${y2} M${h(s)} L${x2} ${y2} L${h(-s)}`;
}

function nodeIcon(g, role) {
  if (role === "router") {
    // a router "puck": a short cylinder, four arrows on top (two in, two out)
    el("path", { d: "M-28 -5 A28 10 0 0 1 28 -5 L28 7 A28 10 0 0 1 -28 7 Z", class: "body" }, g);
    el("path", { d: "M-28 -5 A28 10 0 0 0 28 -5", class: "ico thin" }, g);
    const top = el("g", { transform: "translate(0,-5) scale(1,0.36)" }, g);
    const d = [arrowPath(6, -6, 19, -19, 6), arrowPath(-6, 6, -19, 19, 6),       // out
               arrowPath(-21, -21, -7, -7, 6), arrowPath(21, 21, 7, 7, 6)].join(" "); // in
    el("path", { d, class: "ico", "vector-effect": "non-scaling-stroke" }, top);
  } else if (role === "switch") {
    // a box with four arrows, two each way
    el("rect", { x: -31, y: -17, width: 62, height: 34, rx: 4, class: "body" }, g);
    el("path", { class: "ico", d: [arrowPath(-20, -9, 4, -9), arrowPath(20, -2, -4, -2),
                                    arrowPath(-4, 5, 20, 5), arrowPath(4, 12, -20, 12)].join(" ") }, g);
  } else if (role === "firewall") {
    // a brick wall, four courses
    el("rect", { x: -26, y: -22, width: 52, height: 44, rx: 2, class: "body" }, g);
    const lines = [];
    for (const y of [-11, 0, 11]) lines.push(`M-26 ${y} H26`);
    [[-22, -11, [-13, 4, 18]], [-11, 0, [-21, -4, 12]], [0, 11, [-13, 4, 18]], [11, 22, [-21, -4, 12]]]
      .forEach(([y1, y2, xs]) => xs.forEach((x) => lines.push(`M${x} ${y1} V${y2}`)));
    el("path", { d: lines.join(" "), class: "brick" }, g);
  } else if (role === "internet") {
    // a cloud with a globe in it
    el("path", { d: "M-30 15 A11 11 0 0 1 -23 -4 A15 15 0 0 1 5 -16 A14 14 0 0 1 28 -3 A10 10 0 0 1 28 15 Z", class: "body" }, g);
    el("circle", { cx: 0, cy: 2, r: 9, class: "ico thin" }, g);
    el("path", { d: "M-9 2 H9 M0 -7 V11 M0 -7 A5 9 0 0 0 0 11 M0 -7 A5 9 0 0 1 0 11", class: "ico thin" }, g);
  } else {
    // a PC: monitor on a stand
    el("rect", { x: -22, y: -21, width: 44, height: 31, rx: 3, class: "body" }, g);
    el("rect", { x: -17, y: -16, width: 34, height: 21, rx: 1, class: "screen" }, g);
    el("path", { d: "M-4 10 L-5 16 M4 10 L5 16", class: "ico thin" }, g);
    el("rect", { x: -13, y: 16, width: 26, height: 4, rx: 2, class: "body" }, g);
  }
}

function nodeShape(g, role) {
  g.classList.add(`look-${nodeLook}`);
  if (nodeLook === "icons") {
    nodeIcon(g, role);
  } else if (role === "router") {
    el("circle", { r: 26, class: "body" }, g);
    el("text", { class: "glyph" }, g).textContent = "⇄";
  } else if (role === "switch") {
    el("rect", { x: -30, y: -16, width: 60, height: 32, rx: 4, class: "body" }, g);
    el("text", { class: "glyph" }, g).textContent = "⇆";
  } else if (role === "firewall") {
    el("rect", { x: -26, y: -20, width: 52, height: 40, rx: 3, class: "body" }, g);
    // a brick wall
    for (const [x1, y1, x2, y2] of [[-26, -7, 26, -7], [-26, 7, 26, 7], [-8, -20, -8, -7], [10, -20, 10, -7],
                                    [1, -7, 1, 7], [-17, -7, -17, 7], [19, -7, 19, 7], [-8, 7, -8, 20], [10, 7, 10, 20]]) {
      el("line", { x1, y1, x2, y2, class: "brick" }, g);
    }
  } else if (role === "internet") {
    el("path", { d: CLOUD, class: "body" }, g);
    el("text", { class: "glyph", y: 3 }, g).textContent = "WWW";
  } else {
    el("rect", { x: -22, y: -18, width: 44, height: 36, rx: 5, class: "body" }, g);
    el("text", { class: "glyph" }, g).textContent = "▭";
  }
  g.classList.add(`role-${role}`);
}

// ---------- right-click menu on a node ----------
function showMenu(n, x, y) {
  const ours = n.role === "router" && (n.image || "").startsWith("netincidentlab/frr-router:");
  const classic = (n.console || [])[0] === "classic";
  const pc = n.role === "host" && (n.console || [])[0] === "pc";
  const cli = n.role === "router" ? (classic ? "Console (Classic CLI)" : "Console (vtysh)")
    : n.role === "switch" && n.console[0] === "switch" ? "Console (switch CLI)"
    : n.role === "firewall" && n.console[0] === "firewall" ? "Console (firewall CLI)"
    : n.role === "internet" ? "Console (status and shell)"
    : n.role === "host" ? (pc ? "Console (PC: ipconfig, ping, tracert …)" : "Console (Linux shell)") : "Console";
  const items = [
    [`${cli}`, () => openConsole(n.id, false)],
    ...(ours ? [[classic ? "Console (FRR vtysh)" : "Console (Classic CLI)",
      () => openConsole(n.id, false, classic ? "vtysh" : "classic")]] : []),
    ...(n.role === "host" ? [pc ? ["Console (Linux shell)", () => openConsole(n.id, true)]
      : ["Console (PC: ipconfig, ping, tracert …)", () => openConsole(n.id, false, "pc")]] : []),
    ...(n.role === "firewall" && n.console[0] === "firewall"
      ? [["🧱 Firewall panel (zones, rules, NAT, VPN)", () => openFirewallPanel(n.id)]] : []),
    ...(!["host", "internet"].includes(n.role) ? [["Shell (bash)", () => openConsole(n.id, true)]] : []),
    null,
    state.focus === n.id && state.capWs
      ? [`■ Stop capturing ${n.id}`, () => stopCapture()]
      : [`● Capture packets on ${n.id}`, () => captureNode(n.id)],
    ...(state.focus === n.id && state.capWs ? [["Capture all links instead", () => captureNode(null)]] : []),
    null,
    n.id in state.recording
      ? [`⏹ Stop & download ${n.id}.pcapng`, () => stopRecording(n.id)]
      : ["⏺ Record for Wireshark (.pcapng)", () => startRecording(n.id)],
    // Power button. Turning a device on again also makes its cables again
    // (Docker alone doesn't) and loads its startup config, like a real power cycle.
    ...(!state.nodeStates[n.id] ? [] : [
      null,
      state.nodeStates[n.id] === "running"
        ? [`⏻ Turn ${n.id} off`, () => setPower(n.id, "off")]
        : [`⏻ Turn ${n.id} on`, () => setPower(n.id, "on")],
    ]),
  ];
  openMenu(n.id, items, x, y);
}

// The right-click menu: a title, then [label, action] items (null = a line,
// [label] alone = greyed-out text).
function openMenu(title, items, x, y) {
  const m = $("ctxMenu");
  m.innerHTML = `<div class="ctx-title">${esc(title)}</div>`;
  for (const it of items) {
    if (!it) { m.appendChild(document.createElement("hr")); continue; }
    const b = document.createElement("button");
    b.textContent = it[0];
    if (it[1]) b.onclick = (e) => { e.stopPropagation(); hideMenu(); it[1](); };
    else { b.disabled = true; b.className = "ctx-note"; }
    m.appendChild(b);
  }
  m.hidden = false;
  // keep it on screen
  const r = m.getBoundingClientRect();
  m.style.left = `${Math.min(x, innerWidth - r.width - 4)}px`;
  m.style.top = `${Math.min(y, innerHeight - r.height - 4)}px`;
}

// ---------- cable actions (app/cables.py) ----------
// What netincidentlab did to each cable: {link id: {unplugged, delay, loss}}.
function cableText(c) {
  if (!c) return "";
  if (c.unplugged) return "✂ unplugged";
  return [c.delay && `⏱ ${c.delay} ms`, c.loss && `${c.loss}% loss`].filter(Boolean).join(" · ");
}

function showCableMenu(l, x, y) {
  const c = (state.cables || {})[l.id] || {};
  const up = [l.a.node, l.b.node].every((n) => state.nodeStates[n] === "running");
  const slowed = c.delay || c.loss;
  const incident = state.incident && ["starting", "live"].includes(state.incident.state);
  const items = !up ? [["Deploy the lab to unplug or slow down cables"]] : [
    c.unplugged ? ["🔌 Plug the cable back in", () => setCable(l, { unplugged: false })]
                : ["✂ Unplug the cable", () => setCable(l, { unplugged: true })],
    null,
    ...(incident ? [["Slowing cables down is off during an incident"]] : [
    ["⏱ Slow: 100 ms each way", () => setCable(l, { delay: 100 })],
    ["⏱ Very slow: 500 ms each way", () => setCable(l, { delay: 500 })],
    ["📉 Lossy: drop 20% of packets", () => setCable(l, { loss: 20 })],
    ["Custom delay and loss…", () => customCable(l, c)],
    ...(slowed ? [["✓ Back to full speed", () => setCable(l, { delay: 0, loss: 0 })]] : []),
    ]),
  ];
  openMenu(`${l.a.node} ${portName(l.a.node, l.a.iface)} ↔ ${l.b.node} ${portName(l.b.node, l.b.iface)}`, items, x, y);
}

function customCable(l, c) {
  const d = prompt("Delay in ms, each way (0–2000). A ping's round trip gets twice this.", c.delay || 0);
  if (d === null) return;
  const p = prompt("Packet loss in %, each way (0–100).", c.loss || 0);
  if (p === null) return;
  setCable(l, { delay: Number(d.trim() || 0), loss: Number(p.trim() || 0) });
}

async function setCable(l, change) {
  try {
    state.cables = await api(`/api/labs/${state.lab.id}/cables/${l.id}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(change) });
    renderCables();
    const now = state.cables[l.id];
    const what = now && now.unplugged ? "is unplugged" : now ? `is now ${cableText(now)}` : "is back to normal";
    alertLine(`Cable ${l.a.node} ↔ ${l.b.node} ${what}.`);
  } catch (e) {
    alertLine(e.message);
  }
}

async function refreshCables() {
  if (!state.lab) return;
  try {
    state.cables = await api(`/api/labs/${state.lab.id}/cables`);
    renderCables();
  } catch (_) {}
}

// Mark changed cables on the canvas: unplugged = dashed and faded, slowed = amber dots.
function renderCables() {
  const cables = state.cables || {};
  const key = JSON.stringify(cables);
  if (!state.lab || !state.cableLayer || key === state.cablesKey) return;
  state.cablesKey = key;
  state.cableLayer.innerHTML = "";
  for (const l of state.lab.links) {
    const c = cables[l.id];
    const line = $(`link-${l.id}`);
    line?.classList.toggle("unplugged", !!(c && c.unplugged));
    line?.classList.toggle("slowed", !!(c && !c.unplugged && (c.delay || c.loss)));
    if (!c) continue;
    const a = state.pos[l.a.node], b = state.pos[l.b.node];
    const t = el("text", { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 + 14, class: `cable-mark${c.unplugged ? " off" : ""}`, "text-anchor": "middle" }, state.cableLayer);
    t.textContent = cableText(c);
  }
}

function hideMenu() {
  $("ctxMenu").hidden = true;
}

async function setPower(nodeId, action) {
  try {
    await api(`/api/labs/${state.lab.id}/nodes/${nodeId}/power/${action}`, { method: "POST" });
  } catch (e) {
    alertLine(e.message);
  }
  pollStatus();
}

// Capture only the links that touch one device (null = every link).
// The server already captures every link; this just filters what's shown.
function captureNode(nodeId) {
  if (state.focus !== nodeId) $("packetLog").innerHTML = "";
  state.focus = nodeId;
  if (!state.capWs) startCapture();
  applyFocus();
}

function applyFocus() {
  const f = state.focus;
  const touches = (l) => !f || l.a.node === f || l.b.node === f;
  for (const l of state.lab ? state.lab.links : []) {
    $(`link-${l.id}`)?.classList.toggle("dim", !touches(l));
    document.querySelectorAll(`.iface[data-link="${l.id}"]`).forEach((t) => t.classList.toggle("dim", !touches(l)));
  }
  document.querySelectorAll(".node").forEach((g) => g.classList.toggle("focus", !!f && g.id === `node-${f}`));
  $("capScope").innerHTML = f
    ? `· <b>${esc(f)}</b> only <button class="link" data-all>show all</button>`
    : "";
  $("captureBtn").textContent = state.capWs ? (f ? `■ Stop capture (${f})` : "■ Stop capture") : "● Capture";
}

// ---------- record a device to a file for Wireshark ----------
async function startRecording(nodeId) {
  try {
    await api(`/api/labs/${state.lab.id}/nodes/${nodeId}/pcap/start`, { method: "POST" });
    state.recording[nodeId] = 0;
    state.recSince[nodeId] = Date.now();
  } catch (e) {
    alertLine(e.message);
  }
  renderRecording();
}

async function stopRecording(nodeId) {
  try {
    const r = await api(`/api/labs/${state.lab.id}/nodes/${nodeId}/pcap/stop`, { method: "POST" });
    const a = document.createElement("a");
    a.href = r.download;
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
  } catch (e) {
    alertLine(e.message);
  }
  delete state.recording[nodeId];
  renderRecording();
}

// The red REC chips under the speed bar, and a red ring on recording nodes.
function renderRecording() {
  const bar = $("recBar");
  const ids = Object.keys(state.recording);
  bar.hidden = !ids.length;
  bar.innerHTML = ids.map((id) => {
    const secs = Math.floor((Date.now() - state.recSince[id]) / 1000);
    return `<span class="rec"><span class="dot">⏺</span> Recording <b>${esc(id)}</b> ${fmtTime(secs)}
      <button data-stop="${esc(id)}">Stop &amp; download</button></span>`;
  }).join("");
  bar.querySelectorAll("[data-stop]").forEach((b) => (b.onclick = () => stopRecording(b.dataset.stop)));
  document.querySelectorAll(".node").forEach((g) =>
    g.classList.toggle("rec", ids.some((id) => g.id === `node-${id}`)));
}

// Which of the focused device's interfaces a packet used.
function focusIface(ev) {
  const l = state.lab.links.find((x) => x.id === ev.link);
  if (!l) return "";
  const e = l.a.node === state.focus ? l.a : l.b;
  return portName(e.node, e.iface);
}

// ---------- status / jobs ----------
async function pollStatus() {
  if (!state.lab) return;
  try {
    const s = await api(`/api/labs/${state.lab.id}/status`);
    state.nodeStates = s.nodes;
    for (const n of state.lab.nodes) {
      const g = $(`node-${n.id}`);
      if (!g) continue;
      g.classList.remove("running", "exited", "dead");
      const st = s.nodes[n.id];
      if (st) g.classList.add(st);
    }
    // Recordings live on the server, so they survive a page reload.
    const rec = s.recording || {};
    for (const id of Object.keys(rec)) {
      if (!(id in state.recording)) state.recSince[id] = Date.now() - rec[id] * 1000;
    }
    state.recording = rec;
    renderRecording();
    const up = Object.values(s.nodes).filter((x) => x === "running").length;
    const job = s.job;
    const disc = s.disconnected || [];
    renderDisconnected(disc);
    state.memory = s.memory || null;
    renderMemory(state.memory);
    renderTrouble(job);
    contact(true);
    let txt = `${up}/${state.lab.nodes.length} nodes running` + (disc.length ? " · cables disconnected" : "");
    if (job && job.state === "running") txt = job.action === "incident" ? "starting the incident…" : `${job.action}ing…`;
    else if (job && job.state === "failed") txt = `${job.action} failed`;
    $("jobStatus").textContent = txt;
    if (job) {
      const pre = $("jobLog");
      const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 5;
      pre.textContent = job.log;
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    }
    $("deployBtn").disabled = $("destroyBtn").disabled = !!(job && job.state === "running");
    refreshCables();  // a redeploy or Docker restart gives fresh cables
  } catch (e) {
    $("jobStatus").textContent = e.offline ? "not connected" : e.message;
    if (e.offline) contact(false);
  }
}

// Running devices whose cables are gone (Docker or the PC restarted): say so,
// mark the cut cables, and offer the fix.
function renderDisconnected(disc) {
  const banner = $("discBanner");
  const key = disc.join();
  if (key === state.discKey) return;
  state.discKey = key;
  const cut = new Set(disc);
  for (const l of state.lab ? state.lab.links : []) {
    const broken = cut.has(`${l.a.node}:${l.a.iface}`) || cut.has(`${l.b.node}:${l.b.iface}`);
    $(`link-${l.id}`)?.classList.toggle("cut", broken);
  }
  const nodes = new Set(disc.map((x) => x.split(":")[0]));
  document.querySelectorAll(".node").forEach((g) => g.classList.toggle("disc", nodes.has(g.id.replace(/^node-/, ""))));
  banner.hidden = !disc.length;
  if (!disc.length) return;
  banner.innerHTML = `<b>⚠ This lab's cables are disconnected.</b>
    The devices are running, but ${disc.length === 1 ? "a cable is" : `${disc.length} cable ends are`} missing
    (${esc(disc.slice(0, 4).join(", "))}${disc.length > 4 ? ", …" : ""}), so they can't reach each other.
    This happens when Docker or the computer restarts: Docker brings the devices back, but not their cables.
    Network Incidents Lab plugs them back in on its own within half a minute.
    <button class="primary" data-a="reconnect">Reconnect now</button>
    <button data-a="deploy" title="Start the whole lab over from its saved files">Redeploy instead</button>`;
  banner.querySelectorAll("button").forEach((b) => b.onclick = () => labAction(b.dataset.a));
}

async function labAction(action) {
  if (state.incident && state.incident.state === "live" &&
      !confirm(`This ends the current incident. ${action} anyway?`)) return;
  if (action === "deploy" && !memoryOk()) return;
  if (action === "destroy") stopCapture();
  try {
    await api(`/api/labs/${state.lab.id}/${action}`, { method: "POST" });
    $("jobPanel").open = true;
  } catch (e) {
    alertLine(e.message);
  }
  state.incident = null;
  renderIncident();
  pollStatus();
}

// ---------- capture / simulation ----------
function buildFilters() {
  $("filters").innerHTML = Object.entries(PROTOS).map(([p, c]) =>
    `<label><input type="checkbox" data-p="${p}" checked><span class="sw" style="background:${c}"></span>${p}</label>`
  ).join("");
  $("filters").onchange = (e) => {
    const p = e.target.dataset.p;
    e.target.checked ? state.filters.add(p) : state.filters.delete(p);
  };
}

function toggleCapture() {
  state.capWs ? stopCapture() : startCapture();
}

function startCapture() {
  if (!state.lab) return;
  const ws = new WebSocket(wsUrl(`/ws/capture/${state.lab.id}`));
  state.capWs = ws;
  ws.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.warning) return alertLine(ev.warning);
    onPacket(ev);
  };
  ws.onclose = () => { if (state.capWs === ws) stopCapture(); };
  $("captureBtn").classList.add("on");
  $("pauseBtn").disabled = false;
  applyFocus();
}

function stopCapture() {
  const ws = state.capWs;
  state.capWs = null;
  if (ws) ws.close();
  state.focus = null;
  hideMenu();
  $("captureBtn").classList.remove("on");
  $("pauseBtn").disabled = true;
  if (state.paused) togglePause();
  applyFocus();
}

function onPacket(ev) {
  if (!state.filters.has(ev.proto)) return;
  if (state.focus && ev.from !== state.focus && ev.to !== state.focus) return;
  if (state.paused) {
    state.queue.push(ev);
    if (state.queue.length > 1000) state.queue.shift();
    $("queueCount").textContent = `${state.queue.length} queued`;
  } else {
    play(ev);
  }
}

function togglePause() {
  state.paused = !state.paused;
  $("pauseBtn").textContent = state.paused ? "Resume" : "Pause";
  $("stepBtn").disabled = !state.paused;
  if (!state.paused) {
    state.queue = [];
    $("queueCount").textContent = "";
  }
}

function step() {
  const ev = state.queue.shift();
  $("queueCount").textContent = state.queue.length ? `${state.queue.length} queued` : "";
  if (ev) play(ev, true);
}

function play(ev, highlight = false) {
  const li = logPacket(ev);
  animate(ev, highlight, li);
  // stepping with the details open: follow along, one packet at a time
  if (highlight && state.pktShown && ev.raw) showPacket(ev, li);
}

function animate(ev, highlight, li) {
  const a = state.pos[ev.from], b = state.pos[ev.to];
  if (!a || !b || state.inFlight > 120) return;
  const color = PROTOS[ev.proto] || PROTOS.OTHER;
  const dot = el("circle", { r: highlight ? 9 : 6, fill: color, class: "pkt", style: `color:${color}` }, state.pktLayer);
  if (ev.raw) dot.addEventListener("click", (e) => { e.stopPropagation(); showPacket(ev, li); });
  const line = $(`link-${ev.link}`);
  if (line) line.classList.add("hot");
  const dur = (highlight ? 1400 : 800) / state.speed;
  const t0 = performance.now();
  state.inFlight++;
  const tick = (now) => {
    const t = Math.min(1, (now - t0) / dur);
    const e = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2; // easeInOutQuad
    dot.setAttribute("cx", a.x + (b.x - a.x) * e);
    dot.setAttribute("cy", a.y + (b.y - a.y) * e);
    if (t < 1) requestAnimationFrame(tick);
    else {
      dot.remove();
      state.inFlight--;
      if (line) line.classList.remove("hot");
    }
  };
  requestAnimationFrame(tick);
}

function logPacket(ev) {
  const ul = $("packetLog");
  const li = document.createElement("li");
  const c = PROTOS[ev.proto] || PROTOS.OTHER;
  // Capturing one device: say which of its interfaces, and in or out.
  const f = state.focus && ev.link != null ? state.focus : null;
  const dir = !f ? `${esc(ev.from)} → ${esc(ev.to)}`
    : ev.from === f ? `${esc(f)} ${esc(focusIface(ev))} <b class="out">out</b> → ${esc(ev.to)}`
    : `${esc(f)} ${esc(focusIface(ev))} <b class="in">in</b> ← ${esc(ev.from)}`;
  li.innerHTML = `<span class="tag" style="color:${c}">${ev.proto}</span>` +
    (ev.vlan != null ? `<span class="vtag" title="802.1Q tag on this cable" style="${vlanStyle(ev.vlan)}">VLAN ${ev.vlan}</span>` : "") +
    `<span class="dir">${dir}</span>` +
    `<span class="sum" title="${esc(ev.summary)}">${esc(ev.summary)}</span>`;
  if (ev.raw) {
    li.classList.add("clickable");
    li.title = "Show this packet's headers";
    li.onclick = () => showPacket(ev, li);
  }
  ul.prepend(li);
  while (ul.children.length > 300) ul.lastChild.remove();
  return li;
}

function alertLine(msg) {
  logPacket({ proto: "OTHER", from: "the app", to: "you", summary: `⚠ ${msg}` });
}

// ---------- consoles ----------
function openConsole(nodeId, shell, cli) {
  // cli: a router's other console ("classic" or "vtysh") or a host's PC console ("pc"), in a tab of its own
  const key = `${nodeId}${shell ? " (sh)" : cli ? ` (${cli})` : ""}`;
  if (state.consoles[key]) return activateConsole(key);

  document.querySelector("#panes .empty")?.remove();
  const tab = document.createElement("button");
  tab.className = "tab";
  tab.innerHTML = `${esc(key)}<span class="x">×</span>`;
  $("tabs").appendChild(tab);
  const pane = document.createElement("div");
  pane.className = "pane";
  $("panes").appendChild(pane);

  const term = new Terminal({
    fontSize: 13, cursorBlink: true, convertEol: false,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    theme: { background: "#08090c", cursor: "#f0a050", selectionBackground: "#5a3d1f" },
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(pane);

  const ws = new WebSocket(wsUrl(`/ws/console/${state.lab.id}/${nodeId}?shell=${shell ? 1 : 0}${cli ? `&cli=${cli}` : ""}`));
  ws.binaryType = "arraybuffer";
  const sendResize = () => {
    try { fit.fit(); } catch (_) {}
    if (ws.readyState === 1) ws.send(JSON.stringify({ t: "r", c: term.cols, r: term.rows }));
  };
  ws.onopen = sendResize;
  ws.onmessage = (e) => term.write(typeof e.data === "string" ? e.data : new Uint8Array(e.data));
  ws.onclose = () => term.write("\r\n\x1b[90m[disconnected]\x1b[0m\r\n");
  term.onData((d) => ws.readyState === 1 && ws.send(JSON.stringify({ t: "i", d })));
  new ResizeObserver(sendResize).observe(pane);

  const c = { term, fit, ws, tab, pane, sendResize };
  state.consoles[key] = c;
  tab.onclick = (e) => {
    if (e.target.classList.contains("x")) closeConsole(key);
    else activateConsole(key);
  };
  activateConsole(key);
}

function activateConsole(key) {
  for (const [k, c] of Object.entries(state.consoles)) {
    const on = k === key;
    c.tab.classList.toggle("active", on);
    c.pane.classList.toggle("active", on);
  }
  state.activeConsole = key;
  const c = state.consoles[key];
  setTimeout(() => { c.sendResize(); c.term.focus(); }, 0);
}

function closeConsole(key) {
  const c = state.consoles[key];
  c.ws.close();
  c.term.dispose();
  c.tab.remove();
  c.pane.remove();
  delete state.consoles[key];
  const next = Object.keys(state.consoles)[0];
  if (next) activateConsole(next);
  else $("panes").innerHTML = '<div class="empty muted">No consoles open</div>';
}

// ---------- incidents ----------
const dots = (n) => `<span class="dots">${"●".repeat(n)}${"○".repeat(Math.max(0, 5 - n))}</span>`;
const fmtTime = (sec) => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, "0")}`;

async function loadIncidents() {
  state.incidentList = await api(`/api/labs/${state.lab.id}/incidents`).catch(() => []);
  state.incident = await api(`/api/labs/${state.lab.id}/incident`).catch(() => null);
  renderIncident();
}

async function pollIncident() {
  if (!state.lab) return;
  const inc = await api(`/api/labs/${state.lab.id}/incident`).catch(() => null);
  const changed = JSON.stringify(inc) !== JSON.stringify(state.incident);
  state.incident = inc;
  if (changed) renderIncident();
}

function renderIncident() {
  const body = $("incidentBody");
  const inc = state.incident;
  $("labPanel").hidden = !!inc; // keep the free-play objectives out of the way (and spoiler-free)
  body.classList.remove("muted");

  if (!inc) {
    const list = state.incidentList || [];
    if (!list.length) {
      body.classList.add("muted");
      body.textContent = "No incidents for this lab.";
      return;
    }
    body.innerHTML = list.map((i) => `
      <div class="inc-card">
        <span class="t">${esc(i.title)}${dots(i.difficulty)}</span>
        <span class="s muted">${esc(i.summary || "")}</span>
        <button data-start="${esc(i.id)}">Start</button>
      </div>`).join("");
    body.querySelectorAll("[data-start]").forEach((b) => (b.onclick = () => startIncident(b.dataset.start)));
    return;
  }

  let html = `<div class="inc-head"><span class="title">${esc(inc.title)}${dots(inc.difficulty)}</span>
    <span class="timer" id="incTimer"></span></div>
    <div class="ticket">${esc(inc.ticket.trim())}</div>`;

  if (inc.state === "starting") {
    html += `<p class="muted"><span class="spin">◐</span> Deploying a clean lab, waiting until its network is healthy, then breaking something… (the job log shows each step)</p>`;
  } else if (inc.state === "failed") {
    const job = state.failedJob && state.failedJob.action === "incident" ? state.failedJob : null;
    html += `<div class="banner lose">${esc(job ? job.problem.title : "This incident couldn't start.")}</div>
      ${job ? `<div class="trouble">${troubleHtml(job)}${TROUBLE_BUTTONS}</div>` : ""}
      <div class="inc-actions"><button class="primary" data-act="restart">Try again</button><button data-act="stop">Back to incidents</button></div>`;
  } else {
    if (inc.state === "solved") {
      html += `<div class="banner win">✔ Resolved in ${fmtTime(inc.solved_at - inc.live_at)} · ${inc.hints.length} hint${inc.hints.length === 1 ? "" : "s"} · ${inc.attempts} check${inc.attempts === 1 ? "" : "s"}</div>`;
    } else if (inc.state === "revealed") {
      html += `<div class="banner lose">Gave up. Here's what was going on:</div>`;
    }
    if (inc.state === "live") {
      const more = inc.hints.length < inc.hints_total;
      html += `<div class="inc-actions">
        <button class="primary" data-act="check">Check my fix</button>
        <button data-act="hint" ${more ? "" : "disabled"}>Hint (${inc.hints.length}/${inc.hints_total})</button>
        <button data-act="reveal">Give up</button></div>`;
      // The lab panel is hidden during incidents; keep its note visible here.
      if (state.lab && state.lab.note) html += `<p class="lab-note">ℹ ${esc(state.lab.note.trim())}</p>`;
    }
    html += inc.hints.map((h, i) => `<div class="inc-hint">💡 ${i + 1}. ${esc(h)}</div>`).join("");
    if (inc.last_check) {
      html += `<ul class="checks">${inc.last_check.results.map((r) =>
        `<li class="${r.ok ? "ok" : "bad"}">${r.ok ? "✔" : "✘"} ${esc(r.name)}</li>`).join("")}</ul>`;
    }
    if (inc.explain) html += `<div class="explain">${esc(inc.explain.trim())}</div>`;
    if (inc.state !== "live") {
      html += `<div class="inc-actions"><button data-act="restart">Try again</button><button data-act="stop">Back to incidents</button></div>`;
    }
  }
  body.innerHTML = html;
  body.querySelectorAll("[data-act]").forEach((b) => (b.onclick = () => incidentAction(b.dataset.act, b)));
  if (body.querySelector(".trouble")) wireTrouble(body, state.failedJob);
  tickTimer();
}

function tickTimer() {
  const t = $("incTimer");
  const inc = state.incident;
  if (!t || !inc || !inc.live_at) return;
  const end = inc.solved_at || (inc.state === "live" ? Date.now() / 1000 : inc.live_at);
  t.textContent = fmtTime(end - inc.live_at);
}

async function startIncident(id) {
  if (!memoryOk()) return;
  stopCapture();
  $("packetLog").innerHTML = "";
  try {
    state.incident = await api(`/api/labs/${state.lab.id}/incidents/${id}/start`, { method: "POST" });
    $("jobPanel").open = true;
  } catch (e) {
    alertLine(e.message);
  }
  renderIncident();
  pollStatus();
}

async function incidentAction(act, btn) {
  const base = `/api/labs/${state.lab.id}/incident`;
  try {
    if (act === "restart") return startIncident(state.incident.id);
    if (act === "reveal" && !confirm("Give up and see the answer?")) return;
    if (btn) { btn.disabled = true; if (act === "check") btn.textContent = "Checking…"; }
    const res = await api(`${base}/${act}`, { method: "POST" });
    state.incident = act === "stop" ? null : res;
  } catch (e) {
    alertLine(e.message);
  }
  renderIncident();
}

setInterval(() => { tickTimer(); if (Object.keys(state.recording).length) renderRecording(); }, 1000);

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

document.addEventListener("DOMContentLoaded", boot);  // once every script is loaded

// ---------- packet details (click a packet) ----------
// What each layer is for, in one line: the panel's way of teaching the stack.
const LAYER_INFO = {
  "Ethernet": "Layer 2: gets the frame across this one cable or switched network, MAC to MAC. A router replaces it at every hop.",
  "802.1Q": "The VLAN tag: which VLAN this frame belongs to on a trunk.",
  "ARP": "Finds the MAC address that goes with an IP address on this network.",
  "IPv4": "Layer 3: gets the packet from the first host to the last, across routers. Routers read the destination to pick the next hop.",
  "IPv6": "Layer 3, the newer version: 128-bit addresses.",
  "ICMP": "IP's messenger: ping, and the errors routers send back (unreachable, TTL expired).",
  "ICMPv6": "IPv6's messenger: ping, errors, and neighbor discovery (IPv6's ARP).",
  "TCP": "Layer 4: a reliable connection between two programs (ports). Handshake first, then numbered, acknowledged data.",
  "UDP": "Layer 4: quick, connectionless messages between two programs (ports). No handshake, no retries.",
  "OSPF": "The routing protocol: routers find neighbors with hellos, then share their links so everyone can compute routes.",
  "BGP": "The internet's routing protocol, between networks (autonomous systems), over TCP port 179.",
  "DNS": "Turns names into addresses.",
  "DHCP": "Hands out addresses: Discover, Offer, Request, Ack (DORA).",
  "LLC": "An older layer-2 header that spanning tree still uses.",
  "Spanning tree": "Switches talking to each other to keep the network loop-free.",
  "ESP": "IPsec's sealed envelope: the whole original packet travels inside, encrypted, between the two VPN ends.",
  "IKE": "How two VPN ends set up a tunnel: agree on encryption, make shared keys, prove who they are.",
  "Non-ESP marker": "Tells IKE and ESP apart when both use UDP port 4500.",
};

// Device names for addresses, from the lab's starting plan (the same as the IP labels).
function addrOwner(ip) {
  for (const n of (state.lab && state.lab.nodes) || []) {
    for (const [i, al] of Object.entries(n.addrs || {})) {
      if (al.some((c) => plainIp(c) === ip)) return `${n.id} ${portName(n.id, i)}`;
    }
  }
  return null;
}
// MACs: only known for the two ends of this cable. The capture says whether the
// MACs are theirs (src_own/dst_own); a switch passes frames on with the original MACs.
function macOwner(ev, which) {
  const l = state.lab && state.lab.links.find((x) => x.id === ev.link);
  const node = which === "Source" ? ev.from : ev.to;
  if (!l || !(which === "Source" ? ev.src_own : ev.dst_own)) return null;
  const end = l.a.node === node ? l.a : l.b.node === node ? l.b : null;
  return end ? `${node} ${portName(node, end.iface)}` : null;
}
function fieldOwner(layer, f, ev) {
  if (layer === "Ethernet" && (f.name === "Source" || f.name === "Destination")) {
    if (!/^(ff:ff|01:|33:33)/.test(f.value)) return macOwner(ev, f.name);
    return null;
  }
  if (/^(IPv4|ARP)$/.test(layer) && /Source|Destination|Sender IP|Target IP/.test(f.name)) return addrOwner(f.value);
  return null;
}

async function showPacket(ev, li) {
  const box = $("pktPanel");
  document.querySelectorAll("#packetLog li.sel").forEach((x) => x.classList.remove("sel"));
  if (li) li.classList.add("sel");
  state.pktShown = ev;
  box.hidden = false;
  const c = PROTOS[ev.proto] || PROTOS.OTHER;
  const head = `<div class="pk-head"><span class="tag" style="color:${c}">${esc(ev.proto)}</span>
    <span>${esc(ev.from)} → ${esc(ev.to)}</span>${ev.vlan != null ? ` <span class="muted">VLAN ${ev.vlan}</span>` : ""}
    <button class="link pk-close" title="Close (Esc)">✕</button></div>`;
  if (!ev.raw) {
    box.innerHTML = head + `<p class="muted small">No bytes for this packet (it came from an older capture, or isn't a packet).</p>`;
    box.querySelector(".pk-close").onclick = hidePacket;
    return;
  }
  let d;
  try {
    d = await api("/api/decode", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ raw: ev.raw }) });
  } catch (e) {
    box.innerHTML = head + `<p class="small bad">Couldn't decode: ${esc(e.message)}</p>`;
    box.querySelector(".pk-close").onclick = hidePacket;
    return;
  }
  if (state.pktShown !== ev) return;  // another packet was clicked meanwhile
  const bytes = Uint8Array.from(atob(ev.raw), (ch) => ch.charCodeAt(0));
  const last = d.layers.length - 1;
  let html = head + `<p class="muted small pk-hint">Each layer wraps the next. Hover a field to see its bytes; click a layer to open it.</p>`;
  d.layers.forEach((L, k) => {
    const start = Math.min(...L.fields.filter((f) => f.at).map((f) => f.at[0]));
    const end = Math.max(...L.fields.filter((f) => f.at).map((f) => f.at[0] + f.at[1]));
    // open the interesting part: the innermost layer (and IP under ICMP, for the TTL)
    const open = k === last || (k === last - 1 && /^ICMP/.test(d.layers[last].name));
    html += `<details class="pk-layer"${open ? " open" : ""} data-at="${isFinite(start) ? `${start},${end - start}` : ""}">
      <summary><b>${esc(L.name)}</b> <span class="muted">${esc(L.summary)}</span></summary>
      ${LAYER_INFO[L.name] ? `<div class="pk-info">${esc(LAYER_INFO[L.name])}</div>` : ""}
      <table>${L.fields.map((f) => {
        const who = fieldOwner(L.name, f, ev);
        return `<tr data-at="${f.at ? f.at.join(",") : ""}"><th>${esc(f.name)}</th>
          <td><span class="pk-val">${esc(f.value)}</span>${who ? ` <span class="pk-who">${esc(who)}</span>` : ""}
          ${f.note ? `<div class="pk-note">${esc(f.note)}</div>` : ""}</td></tr>`;
      }).join("")}</table></details>`;
  });
  if (d.truncated) html += `<p class="muted small">The capture keeps the first ${bytes.length} bytes of each packet; the rest is cut off.</p>`;
  html += `<details class="pk-bytes"><summary class="small">Bytes (${bytes.length}${d.truncated ? ", cut" : ""})</summary><div class="hex">` +
    Array.from(bytes, (b, i) => `${i % 16 === 0 ? `${i ? "<br>" : ""}<i>${i.toString(16).padStart(4, "0")}</i>` : ""}<span data-i="${i}">${b.toString(16).padStart(2, "0")}</span>`).join("") +
    `</div></details>`;
  box.innerHTML = html;
  box.querySelector(".pk-close").onclick = hidePacket;
  // hover a field (or a layer's title) → highlight its bytes, and open the byte view
  const hex = box.querySelector(".hex");
  const mark = (at) => {
    hex.querySelectorAll("span.on").forEach((s) => s.classList.remove("on"));
    if (!at) return;
    const [o, n] = at.split(",").map(Number);
    for (let i = o; i < o + n; i++) { const s = hex.querySelector(`span[data-i="${i}"]`); if (s) s.classList.add("on"); }
  };
  box.querySelectorAll("tr[data-at], details.pk-layer > summary").forEach((r) => {
    const at = r.dataset.at != null ? r.dataset.at : r.parentElement.dataset.at;
    r.addEventListener("mouseenter", () => mark(at));
    r.addEventListener("mouseleave", () => mark(null));
  });
}

function hidePacket() {
  $("pktPanel").hidden = true;
  state.pktShown = null;
  document.querySelectorAll("#packetLog li.sel").forEach((x) => x.classList.remove("sel"));
}
