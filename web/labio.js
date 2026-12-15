// Download a lab as .zip, and import one (.zip or .clab.yml) after a review.
// Uses app.js globals (state, $, esc, api, refreshLabs, alertLine).
"use strict";

function downloadLab() {
  if (!state.lab) return;
  const a = document.createElement("a");
  a.href = `/api/labs/${state.lab.id}/export`;
  a.download = `${state.lab.id}.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function uploadLab(file) {
  if (!file) return;
  let preview;
  try {
    const r = await fetch(`/api/import?filename=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
    preview = await r.json();
    if (!r.ok) throw new Error(preview.detail || r.statusText);
  } catch (e) {
    return alertLine(`Import: ${e.message}`);
  }
  showImport(preview, file.name);
}

function showImport(p, filename) {
  const blocked = p.blocked.length > 0;
  const facts = [`${p.nodes.length} device${p.nodes.length === 1 ? "" : "s"}`, `${p.links} cable${p.links === 1 ? "" : "s"}`];
  if (p.incidents.length) facts.push(`${p.incidents.length} incident${p.incidents.length === 1 ? "" : "s"}`);
  if (p.builder) facts.push("editable in the lab builder");
  $("importBody").innerHTML = `
    <p class="muted small">${esc(filename)}${p.title ? ` · “${esc(p.title)}”` : ""} · ${facts.join(" · ")}</p>
    <label class="field">Lab name <input id="importId" required pattern="[A-Za-z0-9._\\-]+" value="${esc(p.suggested_id)}"></label>
    ${blocked ? `<div class="banner lose">Can't import this lab:<ul>${p.blocked.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>` : ""}
    ${p.review.length ? `<ul class="warn small">${p.review.map((w) => `<li>⚠ ${esc(w)}</li>`).join("")}</ul>` : ""}
    <table class="nodes small"><tr><th>Device</th><th>Image</th></tr>
      ${p.nodes.map((n) => `<tr><td>${esc(n.id)}</td><td><code>${esc(n.image || "?")}</code></td></tr>`).join("")}</table>
    ${p.exec.length ? `<details class="small"><summary>Commands it runs on start (${p.exec.length})</summary>
      <pre>${p.exec.map((x) => `${esc(x.node)}: ${esc(x.cmd)}`).join("\n")}</pre></details>` : ""}
    <details class="small"><summary>Files (${p.files.length})</summary><pre>${p.files.map(esc).join("\n")}</pre></details>
    <p class="muted small">Network Incidents Lab only imports labs that run like its own: unprivileged, offline, with no access to this PC's files or network.</p>`;
  $("importGo").disabled = blocked;
  const dlg = $("importDlg");
  dlg.returnValue = "";
  dlg.onclose = async () => {
    if (dlg.returnValue !== "go" || blocked) return;
    const id = $("importId").value.trim();
    try {
      const r = await api(`/api/import/${p.token}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id }) });
      await refreshLabs(r.id);
      alertLine(`Imported "${r.id}". Click Deploy to start it.`);
    } catch (e) {
      alertLine(`Import: ${e.message}`);
      showImport(p, filename);  // e.g. name taken: let them pick another
    }
  };
  dlg.showModal();
}

$("exportBtn").onclick = downloadLab;
// Import: a link to a Network Incidents lab on GitHub, or a file.
$("importBtn").onclick = () => {
  $("importSrcMsg").hidden = true;
  $("importSrcDlg").showModal();
  $("importLink").focus();
};
$("importPickFile").onclick = () => { $("importSrcDlg").close(); $("importFile").click(); };
$("importSrcCancel").onclick = () => $("importSrcDlg").close();
$("importSrcForm").onsubmit = async (e) => {
  e.preventDefault();
  const url = $("importLink").value.trim();
  if (!url) return;
  const msg = $("importSrcMsg"), go = $("importLinkGo");
  msg.hidden = false;
  msg.className = "small muted";
  msg.textContent = "Getting it from GitHub…";
  go.disabled = true;
  try {
    const p = await api("/api/import-link", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }) });
    $("importSrcDlg").close();
    $("importLink").value = "";
    showImport(p, p.source || url);
  } catch (err) {
    msg.className = "small bad";
    msg.textContent = `⚠ ${err.message}`;
  } finally {
    go.disabled = false;
  }
};
$("importFile").onchange = (e) => {
  uploadLab(e.target.files[0]);
  e.target.value = "";  // so picking the same file again still triggers
};
