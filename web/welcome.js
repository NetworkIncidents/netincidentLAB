// netincidentlab "Start here": what netincidentlab is, a first-10-minutes path, and the
// labs in learning order (each lab.yml's `welcome: {order, level, teaches}`).
// Opens by itself on the first visit; the header's "Start here" reopens it.
// Uses app.js globals (state, $, esc, refreshLabs).
"use strict";

const WELCOMED = "pl.welcomed";
const MORE_LABS = "https://github.com/NetworkIncidents/labs";  // one lab per Network Incidents video
const REPO = "https://github.com/NetworkIncidents/netincidentLAB/blob/main";
const CHANGELOG = `${REPO}/CHANGELOG.md`;
const UPDATE_HELP = `${REPO}/docs/install.md#update-stop-remove`;

// The image's version (state.version, from /api/health): "0.1.0" is a release, "edge-abc1234" was built
// from the newest code on GitHub, "dev" (or nothing) was built on this PC from the source.
function versionInfo(v) {
  v = v || "";
  if (/^\d+\.\d+\.\d+/.test(v)) return { short: `v${v}`, long: `Version ${v}`, installed: true };
  if (v.startsWith("edge")) return { short: "edge", long: `Test build ${v}: the newest code, not a release yet`, installed: true };
  return { short: "dev", long: "Built from the source on this PC, not a release", installed: false };
}

function pathLabs() {
  return (state.labs || []).filter((l) => l.welcome).sort((a, b) => (a.welcome.order || 99) - (b.welcome.order || 99));
}

function showWelcome() {
  const path = pathLabs();
  const first = path[0];
  const others = (state.labs || []).length - path.length;
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const vi = versionInfo(state.version);
  $("welcomeBody").innerHTML = `
    <p class="lead">Real network devices, running on this PC. You use them like the real thing: open a
      device's console, watch every packet move between them, and fix what breaks.</p>
    ${first ? `<h3>Your first 10 minutes</h3>
    <ol class="wl-steps">
      <li>Open <b>${esc(first.title)}</b> and click <b>Deploy</b>. The first time takes a minute or two.</li>
      <li>Click a router for its console. Try <code>show ip route</code>: the networks it knows and how it reaches them.</li>
      <li>Click <b>● Capture</b>, then click a host and <code>ping</code> the other one (its address is under its name). Watch the packets travel,
        and click one to see what's inside.</li>
      <li>Under <b>Incidents</b>, start the first one (●○○○○). You get a support ticket and a timer: find the
        problem, fix it, then click <b>Check my fix</b>. Hints are there if you need them.</li>
    </ol>` : ""}
    ${path.length ? `<h3>Labs, in order</h3>
    <div class="wl-labs">${path.map((l) => `
      <div class="wl-lab">
        <div class="wl-top"><span class="wl-level">${esc(l.welcome.level || "")}</span>
          <b>${esc(l.title)}</b>${l.incidents ? `<span class="muted small">${plural(l.incidents, "incident")}</span>` : ""}</div>
        <div class="small">${esc(l.welcome.teaches || "")}</div>
        <button class="wl-open${l === first ? " primary" : ""}" data-lab="${esc(l.id)}">
          ${l === first ? "Start here" : "Open"}</button>
      </div>`).join("")}</div>` : ""}
    <h3>More labs</h3>
    <p class="small">Every <a href="https://networkincidents.ca" target="_blank" rel="noopener">Network Incidents</a>
      video comes with its lab, free on GitHub:
      <a href="${MORE_LABS}" target="_blank" rel="noopener">github.com/NetworkIncidents/labs</a>.
      Open one there, copy the link from your address bar, then <b>⬆ Import</b> and paste it.</p>
    <p class="muted small">${others > 0 ? `Plus ${plural(others, "more lab")} in the list at the top. ` : ""}
      <b>＋ New lab</b> draws your own: add devices, connect them, and the addresses are filled in for you.
      Right-click a device for more (capture just that device, record for Wireshark, a firewall's panel).</p>
    <p class="small wl-version">${state.update ? `<b>Version ${esc(state.update.latest)} is out.</b> <button type="button" class="link" id="wlUpdate">How to update</button> · ` : ""}${esc(vi.long)} ·
      <a href="${CHANGELOG}" target="_blank" rel="noopener">What's new</a>${vi.installed && !state.update ? ` ·
      <a href="${UPDATE_HELP}" target="_blank" rel="noopener">How to update</a>` : ""}</p>`;
  $("welcomeBody").querySelectorAll(".wl-open").forEach((b) => (b.onclick = async () => {
    $("welcomeDlg").close();
    if (!state.lab || state.lab.id !== b.dataset.lab) await refreshLabs(b.dataset.lab);
    nudgeDeploy();
  }));
  if ($("wlUpdate")) $("wlUpdate").onclick = showUpdate;
  const dlg = $("welcomeDlg");
  if (!dlg.open) dlg.showModal();
  try { localStorage.setItem(WELCOMED, "1"); } catch (_) {}  // opens by itself once; "Start here" brings it back
}

// Point at Deploy until it's clicked, if the lab isn't running yet.
function nudgeDeploy() {
  const running = Object.values(state.nodeStates || {}).some((s) => s === "running");
  if (running) return;
  const btn = $("deployBtn");
  btn.classList.add("nudge");
  btn.addEventListener("click", () => btn.classList.remove("nudge"), { once: true });
  $("labSelect").addEventListener("change", () => btn.classList.remove("nudge"), { once: true });
}

function initWelcome() {
  const vi = versionInfo(state.version), tag = $("appVersion");
  tag.textContent = vi.short;
  tag.title = `Network Incidents Lab: ${vi.long.charAt(0).toLowerCase()}${vi.long.slice(1)}. Start here has what's new.`;
  tag.hidden = false;
  $("welcomeBtn").onclick = showWelcome;
  let seen = false;
  try { seen = !!localStorage.getItem(WELCOMED); } catch (_) {}
  if (!seen) showWelcome();
}
