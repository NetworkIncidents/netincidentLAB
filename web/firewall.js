// netincidentlab firewall panel: a web GUI over a netincidentlab firewall (app/fwpanel.py).
// It opens as a tab next to the consoles. Every change runs the same firewall
// CLI lines a learner would type, and the panel shows them, so the GUI and the
// console always agree and the GUI teaches the commands.
// Uses app.js globals (state, $, esc, api, activateConsole, closeConsole).
"use strict";

function openFirewallPanel(nodeId) {
  const key = `${nodeId} (panel)`;
  if (state.consoles[key]) return activateConsole(key);
  document.querySelector("#panes .empty")?.remove();
  const tab = document.createElement("button");
  tab.className = "tab";
  tab.innerHTML = `🧱 ${esc(nodeId)}<span class="x">×</span>`;
  tab.title = `${nodeId}: firewall panel`;
  $("tabs").appendChild(tab);
  const pane = document.createElement("div");
  pane.className = "pane fw-pane";
  $("panes").appendChild(pane);

  const P = { lab: state.lab.id, node: nodeId, pane, data: null, timer: null, busy: false, last: null };
  const c = {
    tab, pane,
    term: { focus() {}, dispose() {} },
    ws: { close() { clearInterval(P.timer); } },
    sendResize() { fwRefresh(P); },  // called when the tab is shown
  };
  state.consoles[key] = c;
  tab.onclick = (e) => {
    if (e.target.classList.contains("x")) closeConsole(key);
    else activateConsole(key);
  };
  fwSkeleton(P);
  pane.addEventListener("input", () => (P.dirty = true));  // half-typed: don't redraw under it
  // hit counts and tunnel states change by themselves: refresh while visible
  P.timer = setInterval(() => {
    if (pane.classList.contains("active") && !document.hidden && !P.busy && !P.dirty && !pane.contains(document.activeElement)) {
      fwRefresh(P);
    }
  }, 5000);
  activateConsole(key);
}

const FW_ZONE_HELP = { inside: "your network, trusted", outside: "the internet side; can't reach the firewall itself",
                       dmz: "servers others may reach (rules decide)" };

function fwSkeleton(P) {
  P.pane.innerHTML = `
    <div class="fw-head">
      <b>${esc(P.node)}</b> <span class="muted">firewall</span>
      <button class="link fw-reload" title="Read the firewall again">↻ refresh</button>
      <span class="muted small">Changes here run firewall commands on ${esc(P.node)}; you'll see each one below.
        The console (${esc(P.node)}) shows the same configuration.</span>
    </div>
    <div class="fw-ran" hidden></div>
    <ul class="fw-tips" hidden></ul>
    <div class="fw-err" hidden></div>
    <div class="fw-grid">
      <section class="fw-sec fw-zones"><h4>Interfaces and zones</h4><div class="fw-body"></div>
        <div class="fw-form">New zone <input class="fw-newzone" placeholder="e.g. guests" maxlength="16" size="10">
          <button class="fw-addzone">Add zone</button></div></section>
      <section class="fw-sec fw-rules"><h4>Rules <span class="muted">· checked in number order, the first match wins</span></h4>
        <div class="fw-body"></div>
        <div class="fw-form fw-ruleform">
          <input class="r-seq" type="number" min="1" max="9999" title="Rule number" style="width:5em">
          <select class="r-act"><option>allow</option><option>deny</option></select>
          <select class="r-proto"><option>any</option><option>icmp</option><option>tcp</option><option>udp</option></select>
          from <select class="r-src"></select><input class="r-srcip" placeholder="10.1.1.0/24" size="12" hidden>
          to <select class="r-dst"></select><input class="r-dstip" placeholder="10.2.2.10" size="12" hidden>
          port <input class="r-port" placeholder="80 or 8000-8080" size="10" disabled>
          <button class="r-add primary">Add rule</button>
          <div class="muted small">Same number as an existing rule = replace it. Click a rule to copy it here.</div>
        </div></section>
      <section class="fw-sec fw-nat"><h4>NAT</h4><div class="fw-body"></div>
        <div class="fw-form">Masquerade traffic leaving <select class="n-zone"></select> <button class="n-add">Add</button></div>
        <div class="fw-form">Port forward: <select class="f-zone"></select>
          <select class="f-proto"><option>tcp</option><option>udp</option></select>
          port <input class="f-port" size="5" placeholder="80"> to <input class="f-to" size="11" placeholder="10.2.2.10">
          <input class="f-toport" size="5" placeholder="(port)" title="Inside port, if different">
          <button class="f-add">Add</button></div></section>
      <section class="fw-sec fw-vpn"><h4>Site-to-site VPN</h4><div class="fw-body"></div>
        <div class="fw-form">New peer <input class="v-name" placeholder="e.g. branch" maxlength="16" size="10">
          <button class="v-add">Add peer</button></div></section>
    </div>`;
  const q = (s) => P.pane.querySelector(s);
  q(".fw-reload").onclick = () => { P.dirty = false; fwRefresh(P); };
  q(".fw-addzone").onclick = () => {
    const z = q(".fw-newzone").value.trim();
    if (z) fwRun(P, [`zone ${z}`]).then((ok) => ok && (q(".fw-newzone").value = ""));
  };
  // rule form
  const syncRule = () => {
    const tp = ["tcp", "udp"].includes(q(".r-proto").value);
    q(".r-port").disabled = !tp;
    if (!tp) q(".r-port").value = "";
    q(".r-srcip").hidden = q(".r-src").value !== "@";
    q(".r-dstip").hidden = q(".r-dst").value !== "@";
  };
  for (const s of [".r-proto", ".r-src", ".r-dst"]) q(s).onchange = syncRule;
  q(".r-add").onclick = () => {
    const ep = (sel, ip) => (q(sel).value === "@" ? q(ip).value.trim() : q(sel).value);
    const proto = q(".r-proto").value, port = q(".r-port").value.trim();
    const line = `rule ${q(".r-seq").value} ${q(".r-act").value}${proto === "any" ? "" : " " + proto}` +
      ` from ${ep(".r-src", ".r-srcip")} to ${ep(".r-dst", ".r-dstip")}${port ? " port " + port : ""}`;
    fwRun(P, [line]);
  };
  q(".n-add").onclick = () => q(".n-zone").value && fwRun(P, [`nat masquerade ${q(".n-zone").value}`]);
  q(".f-add").onclick = () => {
    const tp = q(".f-toport").value.trim();
    fwRun(P, [`port-forward ${q(".f-zone").value} ${q(".f-proto").value} ${q(".f-port").value.trim()} to ` +
              `${q(".f-to").value.trim()}${tp ? " " + tp : ""}`]);
  };
  q(".v-add").onclick = () => {
    const n = q(".v-name").value.trim();
    if (n) fwRun(P, [`vpn peer ${n}`]).then((ok) => ok && (q(".v-name").value = ""));
  };
  P.syncRule = syncRule;
}

async function fwRefresh(P) {
  try {
    P.data = await api(`/api/labs/${P.lab}/nodes/${P.node}/firewall`);
    P.pane.querySelector(".fw-err").hidden = true;
    fwRender(P);
  } catch (e) {
    const err = P.pane.querySelector(".fw-err");
    err.hidden = false;
    err.textContent = `⚠ ${e.message}`;
  }
}

// Run config lines, show them and what the firewall said, then redraw.
async function fwRun(P, lines) {
  if (P.busy) return false;
  P.busy = true;
  P.pane.classList.add("busy");
  let ok = false;
  try {
    const r = await api(`/api/labs/${P.lab}/nodes/${P.node}/firewall`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lines }),
    });
    ok = r.ok;
    if (ok) P.dirty = false;
    P.last = { lines, ok: r.ok, output: r.output };
    P.data = r.state;
    fwRender(P);
  } catch (e) {
    P.last = { lines, ok: false, output: e.message };
  } finally {
    P.busy = false;
    P.pane.classList.remove("busy");
  }
  fwRenderRan(P);
  return ok;
}

function fwRenderRan(P) {
  const box = P.pane.querySelector(".fw-ran");
  if (!P.last) return;
  box.hidden = false;
  box.className = `fw-ran ${P.last.ok ? "ok" : "bad"}`;
  // what the learner would type at the console, with the prompts it would show
  let mode = "config";
  const shown = [`${P.node}# configure terminal`];
  for (const l of P.last.lines) {
    shown.push(`${P.node}(${mode})# ${l}`);
    if (/^zone /.test(l)) mode = "config-zone";
    else if (/^vpn peer /.test(l)) mode = "config-vpn";
  }
  shown.push(`${P.node}(${mode})# end`);
  box.innerHTML = `<div class="small muted">${P.last.ok ? "Done. Same as typing this in the console:" : "The firewall refused it:"}
      <button class="link fw-ran-x" title="Hide">×</button></div>
    <pre>${esc(shown.join("\n"))}</pre>` +
    (P.last.output ? `<pre class="fw-out">${esc(P.last.output)}</pre>` : "");
  box.querySelector(".fw-ran-x").onclick = () => (box.hidden = true);
}

function fwOptions(sel, values, keep = true) {
  const was = sel.value;
  sel.innerHTML = values.map(([v, label]) => `<option value="${esc(v)}">${esc(label)}</option>`).join("");
  if (keep && values.some(([v]) => v === was)) sel.value = was;
}

function fwRender(P) {
  const d = P.data, q = (s) => P.pane.querySelector(s);
  if (!d) return;
  const zones = Object.keys(d.zones);
  const hits = (n) => `<span class="fw-hits" title="packets that matched">${n}</span>`;
  const del = (lines, title) => `<button class="link fw-del" data-lines="${esc(JSON.stringify(lines))}" title="${esc(title)}">✕</button>`;

  // tips (nudges only during an incident: the server decides)
  const tips = q(".fw-tips");
  tips.hidden = !d.tips.length;
  tips.innerHTML = d.tips.map((t) => `<li>💡 ${esc(t)}</li>`).join("");

  // interfaces and zones
  q(".fw-zones .fw-body").innerHTML = `<table class="fw-t">
      <tr><th>Interface</th><th>Address</th><th>Zone</th><th></th></tr>
      ${d.interfaces.map((i) => `<tr><td>${esc(i.name)}</td><td>${esc(i.addr || "-")}</td>
        <td><select class="fw-zsel" data-if="${esc(i.name)}" data-was="${esc(i.zone || "")}">
          <option value="">(no zone: nothing forwarded)</option>
          ${zones.map((z) => `<option value="${esc(z)}" ${i.zone === z ? "selected" : ""}>${esc(z)}</option>`).join("")}
        </select></td><td class="${i.link === "up" ? "ok" : "bad"}">${esc(i.link)}</td></tr>`).join("")}
    </table>
    <div class="small fw-zonelist">${zones.map((z) => `<span class="fw-chip" title="${esc(FW_ZONE_HELP[z] || "")}">${esc(z)}
      ${d.zones[z].length ? "" : `<span class="muted">(empty)</span> ${del([`no zone ${z}`], `Delete zone ${z}`)}`}</span>`).join(" ")}
      <span class="fw-chip muted" title="Built in: traffic through VPN tunnels">vpn (built in)</span></div>`;
  P.pane.querySelectorAll(".fw-zsel").forEach((s) => (s.onchange = () => {
    const ifn = s.dataset.if;
    fwRun(P, s.value ? [`zone ${s.value}`, `interface ${ifn}`] : [`zone ${s.dataset.was}`, `no interface ${ifn}`]);
  }));

  // rules
  const special = (act, text, n) => `<tr class="fw-special"><td>·</td><td>${act}</td><td colspan="4">${text}</td><td>${hits(n)}</td><td></td></tr>`;
  q(".fw-rules .fw-body").innerHTML = `<table class="fw-t">
      <tr><th>#</th><th>Action</th><th>Proto</th><th>From</th><th>To</th><th>Port</th><th>Hits</th><th></th></tr>
      ${special("allow", "replies to allowed connections (stateful)", d.counts.stateful)}
      ${zones.length ? special("allow", "within one zone (e.g. inside to inside)", d.counts.same_zone) : ""}
      ${d.rules.map((r) => `<tr class="fw-rule" data-seq="${r.seq}" title="${esc(r.text)}">
        <td>${r.seq}</td><td class="${r.action === "allow" ? "ok" : "bad"}">${r.action}</td><td>${esc(r.proto)}</td>
        <td>${esc(r.src)}</td><td>${esc(r.dst)}</td><td>${esc(r.port || "-")}</td><td>${hits(r.hits)}</td>
        <td>${del([`no rule ${r.seq}`], `Delete rule ${r.seq}`)}</td></tr>`).join("")}
      ${special("deny", "everything else (default deny)", d.counts.default)}
    </table>`;
  const eps = [["any", "any"], ...zones.map((z) => [z, z]), ["vpn", "vpn (tunnels)"], ["@", "an address…"]];
  fwOptions(q(".r-src"), eps);
  fwOptions(q(".r-dst"), eps);
  if (!q(".r-seq").value) {
    q(".r-seq").value = Math.ceil((Math.max(0, ...d.rules.map((r) => r.seq)) + 1) / 10) * 10;
  }
  P.pane.querySelectorAll(".fw-rule").forEach((tr) => (tr.onclick = (e) => {
    if (e.target.closest(".fw-del")) return;
    const r = d.rules.find((x) => String(x.seq) === tr.dataset.seq);
    q(".r-seq").value = r.seq;
    q(".r-act").value = r.action;
    q(".r-proto").value = r.proto;
    for (const [k, sel, ip] of [["src", ".r-src", ".r-srcip"], ["dst", ".r-dst", ".r-dstip"]]) {
      const known = eps.some(([v]) => v === r[k]);
      q(sel).value = known ? r[k] : "@";
      q(ip).value = known ? "" : r[k];
    }
    P.syncRule();
    q(".r-port").value = r.port || "";
  }));

  // NAT
  const nz = zones.map((z) => [z, z]);
  fwOptions(q(".n-zone"), nz.filter(([z]) => !d.nat.some((n) => n.zone === z)));
  fwOptions(q(".f-zone"), nz);
  const showExempt = d.vpns.length || d.nat_exempt;
  q(".fw-nat .fw-body").innerHTML = `<table class="fw-t">
      <tr><th colspan="2">Source NAT (masquerade): leaving these zones, traffic gets the firewall's address</th><th>Hits</th><th></th></tr>
      ${d.nat.length ? d.nat.map((n) => `<tr><td colspan="2">leaving ${esc(n.zone)}</td><td>${hits(n.hits)}</td>
        <td>${del([`no nat masquerade ${n.zone}`], "Stop translating")}</td></tr>`).join("") : `<tr><td colspan="4" class="muted">(none)</td></tr>`}
      ${showExempt ? `<tr><td colspan="2"><label><input type="checkbox" class="fw-exempt" ${d.nat_exempt ? "checked" : ""}>
        except traffic into a VPN tunnel (<code>nat exempt vpn</code>)</label></td><td>${hits(d.nat_exempt_hits)}</td><td></td></tr>` : ""}
      <tr><th colspan="2">Port forwards: connections to the firewall's port go to a server inside</th><th>Hits</th><th></th></tr>
      ${d.forwards.length ? d.forwards.map((f) => `<tr><td colspan="2">${esc(f.zone)} ${esc(f.proto)} ${esc(f.port)} → ${esc(f.to)}:${esc(f.to_port || f.port)}</td>
        <td>${hits(f.hits)}</td><td>${del([`no port-forward ${f.zone} ${f.proto} ${f.port}`], "Remove this port forward")}</td></tr>`).join("")
        : `<tr><td colspan="4" class="muted">(none)</td></tr>`}
    </table>`;
  const ex = q(".fw-exempt");
  if (ex) ex.onchange = () => fwRun(P, [ex.checked ? "nat exempt vpn" : "no nat exempt vpn"]);

  // VPN peers: one card each, saved as the lines that changed
  const vb = q(".fw-vpn .fw-body");
  vb.innerHTML = d.vpns.length ? "" : `<p class="muted small">None. A site-to-site VPN joins this site's networks to another
    firewall's through an encrypted tunnel. Both ends need the same key and mirrored networks.</p>`;
  for (const v of d.vpns) {
    const card = document.createElement("div");
    card.className = "fw-peer";
    const st = { UP: "ok", shutdown: "muted" }[v.state] || "bad";
    card.innerHTML = `<div><b>${esc(v.name)}</b> <span class="fw-state ${st}">${esc(v.state)}</span>
        ${v.state === "UP" ? `<span class="muted small">${v.in} in / ${v.out} out packets</span>` : ""}
        ${v.missing.length ? `<span class="muted small">missing: ${esc(v.missing.join(", "))}</span>` : ""}
        ${v.problem ? `<div class="small bad">last attempt: ${esc(v.problem)}</div>` : ""}</div>
      <label>Remote (the other firewall's outside address) <input class="p-remote" value="${esc(v.remote)}" size="14"></label>
      <label>Pre-shared key (same on both ends) <input class="p-psk" value="${esc(v.psk)}" size="18"></label>
      <label>Local networks (this side) <input class="p-local" value="${esc(v.local.join(", "))}" size="22" placeholder="10.1.1.0/24"></label>
      <label>Remote networks (the other side) <input class="p-rnets" value="${esc(v.remote_nets.join(", "))}" size="22" placeholder="10.2.1.0/24"></label>
      <label class="inline"><input type="checkbox" class="p-shut" ${v.shutdown ? "checked" : ""}> shut down (keep the tunnel closed)</label>
      <div class="fw-actions"><button class="p-save primary">Save</button>
        <button class="p-clear" title="Close the tunnel and start it again (clear vpn)">Restart tunnel</button>
        <button class="p-del danger">Delete peer</button></div>`;
    const g = (s) => card.querySelector(s);
    const nets = (s) => g(s).value.split(/[\s,]+/).filter(Boolean);
    g(".p-save").onclick = () => {
      const lines = [];
      const set = (key, val, was) => {
        if (val !== was) lines.push(val ? `${key} ${val}` : `no ${key}`);
      };
      set("remote", g(".p-remote").value.trim(), v.remote);
      set("pre-shared-key", g(".p-psk").value.trim(), v.psk);
      for (const [key, now, was] of [["local-network", nets(".p-local"), v.local], ["remote-network", nets(".p-rnets"), v.remote_nets]]) {
        was.filter((n) => !now.includes(n)).forEach((n) => lines.push(`no ${key} ${n}`));
        now.filter((n) => !was.includes(n)).forEach((n) => lines.push(`${key} ${n}`));
      }
      if (g(".p-shut").checked !== v.shutdown) lines.push(g(".p-shut").checked ? "shutdown" : "no shutdown");
      if (lines.length) fwRun(P, [`vpn peer ${v.name}`, ...lines]);
    };
    g(".p-clear").onclick = () => fwRun(P, [`do clear vpn ${v.name}`]);
    g(".p-del").onclick = () => confirm(`Delete VPN peer ${v.name}? Its tunnel closes.`) && fwRun(P, [`no vpn peer ${v.name}`]);
    vb.appendChild(card);
  }

  P.pane.querySelectorAll(".fw-del").forEach((b) => (b.onclick = (e) => {
    e.stopPropagation();
    fwRun(P, JSON.parse(b.dataset.lines));
  }));
}
