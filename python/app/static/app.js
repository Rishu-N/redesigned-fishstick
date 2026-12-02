(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  let config = { models: [], default_model: "" };
  let live = {};
  let publicUrl = location.origin;

  // Build DOM with textContent only (never innerHTML) so model names can't inject markup.
  function h(tag, attrs = {}, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (v === true) el.setAttribute(k, "");
      else if (v !== false && v != null) el.setAttribute(k, v);
    }
    for (const kid of kids.flat()) if (kid != null) el.append(kid);
    return el;
  }
  const money = (n) => (n == null ? "–" : n === 0 ? "free" : "$" + n.toFixed(n < 1 ? 3 : 2));
  const status = (t) => ($("#status").textContent = t);

  async function api(path, method = "GET", body) {
    const res = await fetch("/admin/api" + path, {
      method,
      credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401 && path !== "/login") showLogin();
    if (!res.ok) throw new Error((data.error && data.error.message) || "HTTP " + res.status);
    return data;
  }

  function showLogin() { $("#app").hidden = true; $("#logout").hidden = true; $("#login").hidden = false; }

  async function load() {
    const data = await api("/config");
    config = data.config; live = data.live; publicUrl = data.public_url;
    $("#login").hidden = true; $("#app").hidden = false; $("#logout").hidden = false;
    $("#claude-cmd").textContent =
      `claude mcp add --transport http --scope user openrouter ${publicUrl}/mcp \\\n  --header "Authorization: Bearer <YOUR_KEY>"`;
    renderBudget(data.budget); renderModels(); loadKeys();
    status("Live data from " + new Date(data.updated_at * 1000).toLocaleTimeString());
  }

  function renderBudget(b) {
    $("#budget tbody").replaceChildren(...b.periods.map((p) => h("tr", {},
      h("td", {}, "All keys, " + p.period),
      h("td", { class: "num" }, "$" + p.spent_usd.toFixed(4)),
      h("td", { class: "num" }, p.limit_usd == null ? "none" : "$" + p.limit_usd.toFixed(2)),
      h("td", { class: "num" }, p.percent_used == null ? "–" : p.percent_used + "%"),
      h("td", {}, p.resets_at.slice(0, 16).replace("T", " ")))));
  }

  function renderModels() {
    $("#count").textContent = `(${config.models.length})`;
    $("#models tbody").replaceChildren(...config.models.map((m, i) => {
      const s = live[m.id] || {};
      return h("tr", {},
        h("td", {}, h("input", { type: "radio", name: "default", checked: m.id === config.default_model,
          onchange: () => { config.default_model = m.id; } })),
        h("td", { class: "id" }, m.id),
        h("td", { class: "role" }, h("input", { value: m.role, maxlength: "200", oninput: (e) => { m.role = e.target.value; } })),
        h("td", { class: "num" }, money(s.input_per_mtok)),
        h("td", { class: "num" }, money(s.output_per_mtok)),
        h("td", { class: "num" }, s.tps == null ? "–" : String(Math.round(s.tps))),
        h("td", {}, h("button", { class: "danger", onclick: () => { config.models.splice(i, 1); renderModels(); } }, "Remove")));
    }));
  }

  async function search(e) {
    e.preventDefault();
    const data = await api("/search?q=" + encodeURIComponent($("#q").value));
    const have = new Set(config.models.map((m) => m.id));
    $("#results tbody").replaceChildren(...data.results.map((r) => h("tr", {},
      h("td", { class: "id" }, r.id),
      h("td", {}, r.input_modalities.join("+") + " → " + r.output_modalities.join("+")),
      h("td", { class: "num" }, money(r.input_per_mtok)),
      h("td", { class: "num" }, money(r.output_per_mtok)),
      h("td", {}, h("button", { class: "ghost", disabled: have.has(r.id), onclick: (ev) => {
        const p = r.input_per_mtok;
        const tier = p === 0 ? "free" : r.output_modalities.some((x) => x !== "text") ? "media" : p != null && p < 0.5 ? "budget" : "balanced";
        config.models.push({ id: r.id, role: r.name, tier, strengths: [], weaknesses: [] });
        ev.target.disabled = true; renderModels();
      } }, have.has(r.id) ? "Added" : "Add")))));
  }

  async function save() {
    $("#save").disabled = true; status("Saving…");
    try { await api("/config", "PUT", config); await load(); status("Saved"); }
    catch (err) { status("Save failed: " + err.message); }
    finally { $("#save").disabled = false; }
  }

  async function loadKeys() {
    const data = await api("/keys");
    $("#keys tbody").replaceChildren(...data.keys.map((k) => h("tr", {},
      h("td", {}, k.name), h("td", { class: "id" }, "ork_" + k.kid + "_…"),
      h("td", {}, new Date(k.created_at * 1000).toLocaleDateString()),
      h("td", { class: "num" }, (k.today ? "$" + k.today.usd.toFixed(4) : "$0") + " / $" + data.daily_budget_usd),
      h("td", {}, k.revoked_at ? "revoked" : k.is_admin ? "active (admin)" : "active"),
      h("td", {}, k.revoked_at ? null : h("button", { class: "danger", onclick: async () => {
        if (confirm(`Revoke "${k.name}"? It stops working immediately.`)) { await api("/keys/" + k.kid, "DELETE"); loadKeys(); }
      } }, "Revoke")))));
  }

  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try { await api("/login", "POST", { token: $("#token").value }); $("#token").value = ""; await load(); }
    catch (err) { status(err.message); }
  });
  $("#logout").addEventListener("click", async () => { await api("/logout", "POST").catch(() => {}); showLogin(); });
  $("#search-form").addEventListener("submit", (e) => search(e).catch((err) => status(err.message)));
  $("#save").addEventListener("click", save);
  $("#key-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/keys", "POST", { name: $("#key-name").value, admin: $("#key-admin").checked });
      $("#new-key").hidden = false;
      $("#new-key").textContent = `Key "${r.name}" (shown once, copy it now):\n${r.key}`;
      $("#claude-cmd").textContent = $("#claude-cmd").textContent.replace("<YOUR_KEY>", r.key);
      $("#key-name").value = ""; loadKeys();
    } catch (err) { status(err.message); }
  });

  load().catch(showLogin);
})();
