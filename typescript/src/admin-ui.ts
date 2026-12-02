// Admin UI. Served under a strict CSP (script/style from 'self' only); all DOM built with textContent (no innerHTML).

export const ADMIN_HTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Model Router Admin</title>
<link rel="stylesheet" href="/admin/app.css">
</head>
<body>
<header>
  <h1>Model Router</h1>
  <span id="status" class="muted"></span>
</header>

<section id="login" class="card">
  <h2>Sign in</h2>
  <p class="muted">Enter the <code>ADMIN_TOKEN</code> secret. It is kept in this tab only (sessionStorage).</p>
  <form id="login-form">
    <input id="token" type="password" autocomplete="current-password" placeholder="Admin token" required>
    <button type="submit">Sign in</button>
  </form>
</section>

<main id="app" hidden>
  <section class="card">
    <div class="row between">
      <h2>Available models <span id="count" class="muted"></span></h2>
      <div class="row">
        <button id="refresh" class="ghost">Refresh live stats</button>
        <button id="save">Save changes</button>
      </div>
    </div>
    <p class="muted">These are the models exposed through MCP and the API. The selected <b>default</b> model is used by the <code>delegate</code> tool when Claude doesn't pick one.</p>
    <div class="table-wrap"><table id="shortlist">
      <thead><tr><th>Default</th><th>Model</th><th>Role (shown to Claude)</th><th>Tier</th><th class="num">$ in / 1M</th><th class="num">$ out / 1M</th><th class="num">tok/s</th><th class="num">Context</th><th></th></tr></thead>
      <tbody></tbody>
    </table></div>
  </section>

  <section class="card">
    <h2>Add models from OpenRouter</h2>
    <form id="search-form" class="row wrap">
      <input id="q" placeholder="Search e.g. llama, qwen, flash" autocomplete="off">
      <select id="in-mod"><option value="">any input</option><option>image</option><option>audio</option><option>video</option><option>file</option></select>
      <select id="out-mod"><option value="">any output</option><option>text</option><option>image</option><option>audio</option><option>video</option></select>
      <input id="max-price" type="number" step="0.01" min="0" placeholder="max $ in / 1M">
      <label class="check"><input id="tools" type="checkbox"> tool calling</label>
      <select id="sort"><option value="newest">newest</option><option value="price">cheapest</option><option value="context">longest context</option></select>
      <button type="submit">Search</button>
    </form>
    <div class="table-wrap"><table id="results">
      <thead><tr><th>Model</th><th>Modalities</th><th class="num">$ in / 1M</th><th class="num">$ out / 1M</th><th class="num">Context</th><th></th></tr></thead>
      <tbody></tbody>
    </table></div>
  </section>

  <section class="card">
    <h2>API keys</h2>
    <form id="key-form" class="row">
      <input id="key-name" placeholder="Key name, e.g. claude-code-laptop" maxlength="64" required>
      <button type="submit">Create key</button>
    </form>
    <div id="new-key" class="notice" hidden></div>
    <div class="table-wrap"><table id="keys"><thead><tr><th>Name</th><th>ID</th><th>Created</th><th></th></tr></thead><tbody></tbody></table></div>
  </section>

  <section class="card">
    <h2>Connect to Claude Code</h2>
    <p class="muted">Run this once in a terminal (replace the key):</p>
    <pre id="claude-cmd"></pre>
  </section>
</main>
<script src="/admin/app.js"></script>
</body>
</html>`;

export const ADMIN_CSS = `
:root{--bg:#f7f7f5;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--accent:#c96442;--accent-fg:#fff;--warn:#fff6e5;--danger:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b19;--card:#252523;--fg:#ecebe6;--muted:#a09f99;--line:#3a3a37;--accent:#d97757;--warn:#3a3020;--danger:#f2b8b5}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:0 16px 48px}
header{display:flex;align-items:baseline;gap:12px;max-width:1200px;margin:24px auto 8px}
h1{font-size:20px;margin:0}h2{font-size:16px;margin:0 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;max-width:1200px;margin:16px auto}
.muted{color:var(--muted)}
.row{display:flex;gap:8px;align-items:center}.wrap{flex-wrap:wrap}.between{justify-content:space-between;flex-wrap:wrap}
input,select,button{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 10px}
input[type=password],#q,#key-name{min-width:240px}
button{background:var(--accent);color:var(--accent-fg);border-color:var(--accent);cursor:pointer}
button.ghost{background:transparent;color:var(--fg);border-color:var(--line)}
button.danger{background:transparent;color:var(--danger);border-color:var(--line)}
button:disabled{opacity:.5;cursor:default}
.check{display:flex;gap:4px;align-items:center}
.table-wrap{overflow-x:auto;margin-top:8px}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle;white-space:nowrap}
td.role input{width:100%;min-width:220px}
.num{text-align:right;font-variant-numeric:tabular-nums}
.id{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
.tag{display:inline-block;font-size:11px;padding:1px 6px;border:1px solid var(--line);border-radius:999px;margin-right:4px}
pre,.notice{background:var(--warn);border-radius:6px;padding:10px;overflow-x:auto;font-family:ui-monospace,Menlo,monospace;font-size:12.5px;white-space:pre-wrap;word-break:break-all}
.dirty #save{box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}
`;

export const ADMIN_JS = `(() => {
"use strict";
const $ = (s) => document.querySelector(s);
const TIERS = ["frontier","balanced","budget","free","media","router"];
let token = sessionStorage.getItem("adminToken") || "";
let models = [];        // [{id, role, tier, notes}]
let stats = new Map();  // id -> live ModelInfo
let defaultModel = "";
let maxModels = 40;

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (const k of kids.flat()) if (k != null) el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  return el;
}
const money = (n) => n == null ? "dynamic" : n === 0 ? "free" : "$" + (n < 1 ? n.toFixed(3) : n.toFixed(2));
const ctx = (n) => n ? (n >= 1e6 ? (n/1e6).toFixed(1) + "M" : Math.round(n/1000) + "k") : "–";
const status = (t) => { $("#status").textContent = t; };
const dirty = (d) => document.body.classList.toggle("dirty", d);

async function api(path, opts = {}) {
  const res = await fetch("/admin/api" + path, {
    ...opts,
    headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  const body = await res.json().catch(() => ({}));
  if (res.status === 401) { signOut(); throw new Error("Invalid admin token"); }
  if (!res.ok) throw new Error((body.error && body.error.message) || ("HTTP " + res.status));
  return body;
}

function signOut() { token = ""; sessionStorage.removeItem("adminToken"); $("#app").hidden = true; $("#login").hidden = false; }

async function load() {
  status("Loading…");
  const data = await api("/config");
  models = data.config.models;
  defaultModel = data.config.default_model;
  maxModels = data.max;
  stats = new Map(data.catalog.shortlist.map((m) => [m.id, m]));
  $("#login").hidden = true; $("#app").hidden = false;
  renderShortlist(); loadKeys(); search();
  $("#claude-cmd").textContent =
    "claude mcp add --transport http --scope user openrouter " + location.origin + "/mcp \\\\\\n  --header \\"Authorization: Bearer ork_YOUR_KEY\\"";
  status("Live stats updated " + new Date(data.catalog.updated_at).toLocaleString());
  dirty(false);
}

function renderShortlist() {
  $("#count").textContent = "(" + models.length + "/" + maxModels + ")";
  const tb = $("#shortlist tbody"); tb.replaceChildren();
  models.forEach((m, i) => {
    const s = stats.get(m.id);
    tb.append(h("tr", {},
      h("td", {}, h("input", { type: "radio", name: "default", checked: m.id === defaultModel, onchange: () => { defaultModel = m.id; dirty(true); } })),
      h("td", { class: "id", title: s ? s.description : "" }, m.id),
      h("td", { class: "role" }, h("input", { value: m.role, maxlength: "200", oninput: (e) => { m.role = e.target.value; dirty(true); } })),
      h("td", {}, h("select", { onchange: (e) => { m.tier = e.target.value; dirty(true); } },
        TIERS.map((t) => h("option", { value: t, selected: t === m.tier }, t)))),
      h("td", { class: "num" }, s ? money(s.pricing.input_per_mtok) : "save to load"),
      h("td", { class: "num" }, s ? money(s.pricing.output_per_mtok) : ""),
      h("td", { class: "num" }, s && s.speed.throughput_tps_median != null ? Math.round(s.speed.throughput_tps_median) : "–"),
      h("td", { class: "num" }, s ? ctx(s.context_length) : ""),
      h("td", {}, h("button", { class: "danger", onclick: () => { models.splice(i, 1); if (defaultModel === m.id) defaultModel = models[0] ? models[0].id : ""; renderShortlist(); dirty(true); } }, "Remove")),
    ));
  });
}

async function search(e) {
  if (e) e.preventDefault();
  const p = new URLSearchParams({ q: $("#q").value, input_modality: $("#in-mod").value, output_modality: $("#out-mod").value, max_input_price: $("#max-price").value, require_tools: $("#tools").checked, sort: $("#sort").value });
  const data = await api("/search?" + p).catch((err) => { status(err.message); return null; });
  if (!data) return;
  const tb = $("#results tbody"); tb.replaceChildren();
  const have = new Set(models.map((m) => m.id));
  for (const r of data.results) {
    tb.append(h("tr", {},
      h("td", { class: "id" }, r.id),
      h("td", {}, r.input_modalities.join("+") + " → " + r.output_modalities.join("+"), r.tools ? h("span", { class: "tag" }, "tools") : null),
      h("td", { class: "num" }, money(r.input_per_mtok)),
      h("td", { class: "num" }, money(r.output_per_mtok)),
      h("td", { class: "num" }, ctx(r.context_length)),
      h("td", {}, h("button", { class: "ghost", disabled: have.has(r.id) || models.length >= maxModels, onclick: (ev) => {
        const price = r.input_per_mtok;
        models.push({ id: r.id, role: r.name, tier: price === 0 ? "free" : r.output_modalities.some((x) => x !== "text") ? "media" : price != null && price < 0.5 ? "budget" : "balanced" });
        ev.target.disabled = true; renderShortlist(); dirty(true);
      } }, have.has(r.id) ? "Added" : "Add")),
    ));
  }
}

async function save() {
  $("#save").disabled = true; status("Saving and fetching live stats…");
  try {
    await api("/config", { method: "PUT", body: JSON.stringify({ models, default_model: defaultModel }) });
    await load();
  } catch (err) { status("Save failed: " + err.message); }
  finally { $("#save").disabled = false; }
}

async function loadKeys() {
  const data = await api("/keys");
  const tb = $("#keys tbody"); tb.replaceChildren();
  for (const k of data.keys) tb.append(h("tr", {},
    h("td", {}, k.name), h("td", { class: "id" }, k.id), h("td", {}, k.created_at ? new Date(k.created_at).toLocaleString() : ""),
    h("td", {}, h("button", { class: "danger", onclick: async () => {
      if (!confirm("Revoke key '" + k.name + "'? Apps using it stop working within about a minute.")) return;
      await api("/keys/" + k.id, { method: "DELETE" }); loadKeys();
    } }, "Revoke"))));
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault(); token = $("#token").value.trim(); sessionStorage.setItem("adminToken", token);
  try { await load(); } catch (err) { status(err.message); }
});
$("#search-form").addEventListener("submit", search);
$("#save").addEventListener("click", save);
$("#refresh").addEventListener("click", async () => { status("Refreshing…"); await api("/refresh", { method: "POST" }); await load(); });
$("#key-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/keys", { method: "POST", body: JSON.stringify({ name: $("#key-name").value }) });
    const box = $("#new-key"); box.hidden = false;
    box.textContent = "New key for '" + r.name + "' (shown once, copy it now):\\n" + r.key;
    $("#claude-cmd").textContent = $("#claude-cmd").textContent.replace(/ork_[A-Za-z0-9_-]+/, r.key);
    $("#key-name").value = ""; loadKeys();
  } catch (err) { status(err.message); }
});
window.addEventListener("beforeunload", (e) => { if (document.body.classList.contains("dirty")) e.preventDefault(); });
if (token) load().catch((err) => status(err.message));
})();`;
