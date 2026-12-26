// netincidentlab notices: what went wrong and what to do about it, memory before Deploy,
// "a newer version is out". Uses app.js globals (state, $, esc, api, labAction) and
// welcome.js (CHANGELOG, versionInfo).
"use strict";

// `code` and links in the server's plain-text advice
function adviceHtml(s) {
  return esc(s).replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/https:\/\/[\w./-]+[\w/]/g, (u) => `<a href="${u}" target="_blank" rel="noopener">${u.replace("https://", "")}</a>`);
}

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (_) {  // no clipboard access (the page isn't on localhost): the old way
    const t = document.createElement("textarea");
    t.value = text;
    (btn.closest("dialog") || document.body).appendChild(t);
    t.select();
    document.execCommand("copy");
    t.remove();
  }
  const was = btn.textContent;
  btn.textContent = "Copied ✓";
  setTimeout(() => { btn.textContent = was; }, 1500);
}

// ---------- a job failed (job.problem, from app/trouble.py) ----------
function troubleDetails(job) {
  return `Network Incidents Lab ${state.version || "?"}\nLab: ${state.lab ? state.lab.id : "?"}\nFailed: ${job.action}\n`
    + `${job.problem ? job.problem.title : ""}\n\n${job.log.slice(-6000)}`;
}

function troubleHtml(job) {
  return `<ul>${job.problem.fix.map((f) => `<li>${adviceHtml(f)}</li>`).join("")}</ul>`;
}

function wireTrouble(el, job) {
  el.querySelector("[data-t=log]").onclick = () => {
    const d = $("jobPanel");
    d.open = true;
    d.scrollIntoView({ block: "end", behavior: "smooth" });
    $("jobLog").scrollTop = $("jobLog").scrollHeight;
  };
  el.querySelector("[data-t=copy]").onclick = (e) => copyText(troubleDetails(job), e.target);
}

const TROUBLE_BUTTONS = `<button data-t="log">Show the job log</button> <button data-t="copy">Copy details</button>`;

function renderTrouble(job) {
  const failed = job && job.state === "failed" && job.problem ? job : null;
  const key = failed ? `${state.lab.id} ${failed.started}` : "";
  state.failedJob = failed;
  if (key === state.troubleKey) return;
  state.troubleKey = key;
  const b = $("troubleBanner");
  b.hidden = !failed || failed.action === "incident";  // an incident's panel shows it instead
  if (failed && failed.action === "incident") renderIncident();
  if (b.hidden) return;
  b.innerHTML = `<button class="link x" title="Close">×</button><b>⚠ ${esc(failed.problem.title)}</b>
    ${troubleHtml(failed)}
    <div class="acts"><button class="primary" data-t="again">Try again</button> ${TROUBLE_BUTTONS}</div>`;
  b.querySelector(".x").onclick = () => { b.hidden = true; };
  b.querySelector("[data-t=again]").onclick = () => { b.hidden = true; labAction(failed.action); };
  wireTrouble(b, failed);
}

// ---------- the app stopped answering (Docker stopped, or it's restarting) ----------
function contact(ok) {
  state.lostPolls = ok ? 0 : (state.lostPolls || 0) + 1;
  $("lostBanner").hidden = state.lostPolls < 2;
}

// ---------- memory ----------
const fmtMem = (b) => (b >= 1000 * 1048576 ? `${(b / 1073741824).toFixed(1)} GB` : `${Math.round(b / 1048576 / 10) * 10} MB`);
const needText = (m) => `${m.exact ? "about" : "at least"} ${fmtMem(m.need)}`;

function renderMemory(m) {
  const p = $("labMemory");
  p.hidden = !m;
  if (!m) return;
  const n = state.lab.nodes.length;
  p.textContent = `${n} device${n === 1 ? "" : "s"}, ${needText(m)} of memory`
    + (m.free ? `. Docker has ${fmtMem(m.free)} free` + (m.low ? ": that may not be enough." : ".") : ".");
  p.classList.toggle("low", m.low);
}

// Before a lab starts: true = go ahead.
function memoryOk() {
  const m = state.memory;
  if (!m || !m.low) return true;
  const others = m.running || [];
  return confirm(`This lab needs ${needText(m)} of memory, and Docker has ${fmtMem(m.free)} free. `
    + "It may be very slow, or some devices may stop.\n\n"
    + (others.length ? `Running now: ${others.join(", ")}. Destroy the ones you aren't using to make room.\n\n`
      : "To make room, close other programs, or give Docker more memory (Docker Desktop: Settings > Resources).\n\n")
    + "Start it anyway?");
}

// ---------- a newer version is out (/api/update, app/updates.py) ----------
const RAW = "https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts";
const UPDATE_LINES = [
  ["Windows (PowerShell)", `irm ${RAW}/install.ps1 | iex`],
  ["Mac or Linux (Terminal)", `curl -fsSL ${RAW}/install.sh | sh`],
];

async function checkForUpdate() {
  const u = await api("/api/update").catch(() => null);
  if (!u || !u.newer) return;
  state.update = u;
  const b = $("updateBtn");
  b.textContent = `Update to v${u.latest}`;
  b.title = `Version ${u.latest} is out. You have ${u.current}.`;
  b.hidden = false;
  b.onclick = showUpdate;
  if ($("welcomeDlg").open) showWelcome();  // its version line says so too
}

function showUpdate() {
  const u = state.update;
  // the visitor's own system first
  const lines = /Windows/i.test(navigator.userAgent) ? UPDATE_LINES : [...UPDATE_LINES].reverse();
  $("updateBody").innerHTML = `
    <h2>Version ${esc(u.latest)} is out</h2>
    <p>You have ${esc(u.current)}. <a href="${CHANGELOG}" target="_blank" rel="noopener">See what's new</a>.</p>
    <p>To update, run the install command again. Your labs are kept, and labs that are running keep running.</p>
    ${lines.map(([os, cmd], i) => `<p class="small up-os">${os}</p>
      <div class="link-row"><input readonly value="${esc(cmd)}" aria-label="${os}">
        <button type="button" class="${i ? "" : "primary"}">Copy</button></div>`).join("")}
    <p class="small muted">In the middle of an incident? Finish it first: updating restarts the app, which ends it.</p>`;
  $("updateBody").querySelectorAll(".link-row").forEach((r) => {
    r.querySelector("button").onclick = (e) => copyText(r.querySelector("input").value, e.target);
    r.querySelector("input").onfocus = (e) => e.target.select();
  });
  if ($("welcomeDlg").open) $("welcomeDlg").close();
  $("updateDlg").showModal();
}
