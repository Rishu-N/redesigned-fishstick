(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  let config = { models: [], default_model: "" };
  let live = {};
  const edits = {}; // unsaved descriptions, by model id
  let chat = []; // playground conversation
  let total = 0; // playground spend since the page loaded
  let stop = null; // AbortController of the running request

  // Build DOM with textContent only (never innerHTML) so model names and output can't inject markup.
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
  const spent = (n) => "$" + (n ? n.toFixed(n < 1 ? 4 : 2) : "0");
  const tokens = (n) => (!n ? "–" : n >= 1e6 ? +(n / 1e6).toFixed(1) + "M" : n < 1000 ? String(n) : Math.round(n / 1000) + "k");
  const speed = (n) => (n == null ? "–" : String(Math.round(n)));
  const types = (m) => `${m.inputs.join(" + ")} → ${m.outputs.join(" + ")}`;

  // A line of figures: columns with a heading on wide screens, "label value" pairs on phones.
  const stat = (label, value) => h("span", { class: ["–", "Any"].includes(value) ? "stat none" : "stat", title: value }, h("i", {}, label + " "), value);
  const head = (...labels) => h("div", { class: "line head", "aria-hidden": "true" },
    labels.map((l, i) => h("span", { class: i ? "stat" : "" }, l)));
  // Transcription models are priced per hour of audio instead of per token.
  const prices = (m) => (m.usd_per_audio_hour == null
    ? [stat("In/1M", money(m.input_per_mtok)), stat("Out/1M", money(m.output_per_mtok))]
    : [stat("In", m.usd_per_audio_hour === 0 ? "free" : money(m.usd_per_audio_hour) + "/hr"), stat("Out", "–")]);
  const modelName = (id) => {
    const at = id.indexOf("/") + 1;
    return [h("span", { class: "muted" }, id.slice(0, at)), h("b", {}, id.slice(at))];
  };

  let toastTimer;
  function toast(text, action = "") {
    $("#toast").replaceChildren(text, action);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => $("#toast").replaceChildren(), action ? 10000 : 3000);
  }

  // ---------------------------------------------------------------- loading symbol beside the clicked button
  async function run(button, work) {
    if (button.ariaBusy === "true") return;
    const spot = button.closest(".line") || button; // where an error fits
    if (spot.nextElementSibling?.classList.contains("err")) spot.nextElementSibling.remove();
    button.ariaBusy = "true"; // app.css draws the symbol in the gap beside the button, so nothing moves
    const shown = new Promise((done) => setTimeout(done, 300)); // long enough to notice
    try { await work(); await shown; }
    catch (err) {
      if (err.name === "AbortError") return;
      if (button.isConnected) spot.after(h("span", { class: "err", role: "alert" }, err.message));
      else toast(err.message);
    } finally { button.ariaBusy = null; }
  }
  const button = (label, cls, work) => h("button", { type: "button", class: cls, onclick: (e) => run(e.currentTarget, work) }, label);
  const copyButton = (label, text) => button(label, "ghost", async () => { await navigator.clipboard.writeText(text); toast("Copied"); });
  const onClick = (sel, work) => $(sel).addEventListener("click", (e) => run(e.currentTarget, work));
  const onSubmit = (sel, work) => $(sel).addEventListener("submit", (e) => {
    e.preventDefault(); run($(sel).querySelector("[type=submit]"), work);
  });

  async function request(path, method = "GET", body, signal) {
    const form = body instanceof FormData;
    const res = await fetch("/admin/api" + path, {
      method,
      credentials: "same-origin",
      headers: body && !form ? { "Content-Type": "application/json" } : {},
      body: form ? body : body ? JSON.stringify(body) : undefined,
      signal,
    }).catch((err) => { if (err.name === "AbortError") throw err; throw new Error("Can't reach the server. Check that the admin tunnel is running, then try again."); });
    if (res.ok) return res;
    if (res.status === 401 && path !== "/login") signedIn(false);
    const data = await res.json().catch(() => ({}));
    throw Object.assign(new Error((data.error && data.error.message) || "HTTP " + res.status), { status: res.status });
  }
  const api = async (...args) => (await request(...args)).json();

  function showTab() {
    const tabs = ["#models", "#playground", "#dashboard"], tab = tabs.includes(location.hash) ? location.hash : "#models";
    for (const t of tabs) $("#tab-" + t.slice(1)).hidden = t !== tab;
    for (const a of document.querySelectorAll("#tabs a")) a.ariaCurrent = a.hash === tab ? "page" : null;
    if (tab === "#dashboard" && !$("#app").hidden) loadSpending().catch((err) => toast(err.message));
  }

  function signedIn(yes) {
    $("#loading").hidden = true;
    $("#login").hidden = yes;
    for (const s of ["#tabs", "#app", "#logout"]) $(s).hidden = !yes;
    if (!yes) { $("#add").close(); $("#token").focus(); }
  }

  async function load() {
    const data = await api("/config");
    config = data.config; live = data.live;
    signedIn(true);
    if (!$("#claude-cmd").textContent) {
      $("#claude-cmd").textContent = `claude mcp add --transport http --scope user openrouter ${data.public_url}/mcp ` +
        `--header "Authorization: Bearer <YOUR_KEY>"`;
    }
    const updated = new Date(data.updated_at * 1000).toLocaleTimeString([], { timeStyle: "short" });
    $("#count").textContent = `${config.models.length} of ${data.max}, prices from ${updated}`;
    renderBudget(data.budget); renderModels(); renderPlayground(); awaitDetails();
    await loadKeys();
    if (location.hash === "#dashboard") await loadSpending();
  }

  async function start() {
    try { await load(); } catch (err) {
      if (err.status !== 401) $("#loading").replaceChildren(err.message, h("br"), h("br"), button("Try again", "ghost", start));
    }
  }

  function renderBudget(b) {
    const names = { day: "Today", week: "This week", month: "This month" };
    $("#budget").replaceChildren(...b.periods.map((p) => h("div", { class: "entry" },
      h("div", { class: "row between" }, h("span", {}, names[p.period] || p.period),
        h("strong", {}, spent(p.spent_usd) + (p.limit_usd == null ? "" : " of " + spent(p.limit_usd)))),
      p.limit_usd == null ? null : h("progress", { max: p.limit_usd, value: p.spent_usd, "aria-label": "Share of the limit used" }),
      h("small", {}, (p.percent_used == null ? "No limit" : p.percent_used + "% used") + ", resets " +
        new Date(p.resets_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })))));
  }

  // ---------------------------------------------------------------- models
  // Change the server's current copy, so details it wrote meanwhile aren't overwritten. Saves wait for each other.
  // `settled` is a model whose unsaved text is no longer needed afterwards.
  let saving = Promise.resolve();
  const commit = (change, settled) => (saving = saving.catch(() => {}).then(() => save(change, settled)));
  async function save(change, settled) {
    const { config: next } = await api("/config");
    change(next);
    await api("/config", "PUT", next);
    delete edits[settled];
    await load();
  }
  const commitModel = (id, changes) => commit((next) => {
    const saved = next.models.find((m) => m.id === id);
    if (!saved) throw new Error("This model was removed somewhere else. Reload the page.");
    Object.assign(saved, changes);
  }, id);

  // New details are written in the background after a save. Fill them in as they arrive.
  const writing = (m) => !m.about.trim();
  let detailsTimer;
  function awaitDetails() {
    clearTimeout(detailsTimer);
    if (config.models.some(writing)) detailsTimer = setTimeout(refreshDetails, 5000);
  }
  async function refreshDetails() {
    const data = await api("/config").catch(() => null);
    for (const m of config.models.filter(writing)) {
      const now = data?.config.models.find((x) => x.id === m.id);
      if (!now || writing(now)) continue;
      const { about, size, role, strengths, weaknesses } = now;
      Object.assign(m, { about, size, role, strengths, weaknesses });
      if (!(m.id in edits)) keepFocus(() => rowOf(m.id).replaceWith(freshRow(m)));
      if (m === pgModel()) renderPlaygroundModel();
    }
    if (!$("#app").hidden) awaitDetails();
  }

  const rowOf = (id) => [...document.querySelectorAll(".model")].find((el) => el.dataset.id === id);

  // Rebuild a model's row, keeping it open along with its provider picker.
  function freshRow(m) {
    const old = rowOf(m.id), el = modelRow(m, !!old?.open), open = old?.querySelector(".picker");
    if (open) el.lastChild.append(open);
    return el;
  }

  // Rebuild rows without losing your place in them.
  function keepFocus(rebuild) {
    const at = document.activeElement, id = at.closest(".model")?.dataset.id, caret = at.selectionStart;
    rebuild();
    const row = id && rowOf(id), text = at.matches("textarea") && row?.querySelector("textarea");
    if (!row || document.activeElement === at) return;
    if (at.isConnected) at.focus();
    else if (text) { text.focus(); text.setSelectionRange(caret, caret); }
    else row.firstChild.focus();
  }

  const renderModels = () => keepFocus(() => $("#models").replaceChildren(
    head("Model", "Providers", "Context", "In/1M", "Out/1M", "Tokens/s"), ...config.models.map(freshRow)));

  function modelRow(m, open) {
    const s = live[m.id], isDefault = m.id === config.default_model;
    const text = h("textarea", { rows: 3, maxlength: 800, oninput: () => { edits[m.id] = text.value; mark(); } }, edits[m.id] ?? m.about);
    const mark = () => {
      if (edits[m.id] === m.about) delete edits[m.id];
      el.classList.toggle("unsaved", m.id in edits);
    };
    const el = h("details", { class: "model", "data-id": m.id, open },
      h("summary", {}, h("div", { class: "line" },
        h("div", { class: "name" }, modelName(m.id),
          isDefault ? h("span", { class: "tag on" }, "Default") : null,
          s && s.kind !== "chat" ? h("span", { class: "tag" }, s.kind) : null,
          s ? null : h("span", { class: "tag err" }, "Unavailable"),
          h("span", { class: "tag unsaved-only" }, "Unsaved"),
          h("div", { class: "about" }, writing(m) ? writingNote() : m.role || m.about)),
        stat("Providers", m.providers.length > 1 ? m.providers.length + " chosen" : m.providers[0] || "Any"),
        stat("Context", tokens(s?.context_length)), prices(s || {}), stat("Tokens/s", speed(s?.tps)))),
      h("div", { class: "edit" },
        s ? null : h("div", { class: "err" }, "This model can't be used right now. Remove it, or add another version of it."),
        traits(m),
        writing(m) && !(m.id in edits) ? writingNote() : h("label", {}, "Description", text),
        h("div", { class: "row" },
          button("Save description", "unsaved-only", async () => {
            const about = text.value;
            await commitModel(m.id, { about }); toast("Description saved");
          }),
          button("Undo changes", "ghost unsaved-only", () => { text.value = m.about; delete edits[m.id]; mark(); }),
          button("Rewrite", "ghost", () => commitModel(m.id, { about: "", size: "" })),
          h("span", { class: "muted" }, [m.size, s && types(s)].filter(Boolean).join(", "))),
        h("div", { class: "row" },
          pickerButton("Change providers", m),
          isDefault ? null : button("Make default", "ghost", () => commit((c) => { c.default_model = m.id; })),
          s ? button("Try it", "ghost", () => {
            $("#pg-model").value = m.id; renderPlaygroundModel(); location.hash = "#playground";
          }) : null,
          button("Remove", "danger", () => remove(m)))));
    mark();
    return el;
  }

  const writingNote = () => h("div", { class: "muted" }, h("span", { class: "spin" }), " Writing details…");

  function traits(m) {
    const list = (title, items) => (items?.length ? h("div", {}, h("h3", {}, title), h("ul", {}, items.map((t) => h("li", {}, t)))) : null);
    return h("div", { class: "traits" }, list("Strengths", m.strengths), list("Weaknesses", m.weaknesses));
  }

  async function remove(m) {
    if (config.models.length === 1) throw new Error("Keep at least one model. Add another one first.");
    const at = config.models.indexOf(m), before = config.default_model;
    await commit((c) => { c.models = c.models.filter((x) => x.id !== m.id); }, m.id);
    toast(`Removed ${m.id}`, button("Undo", "", async () => {
      await commit((c) => { c.models.splice(at, 0, m); c.default_model = before; });
      toast("Put back");
    }));
  }

  // ---------------------------------------------------------------- adding a model
  const searchQuery = () => "/search?" + new URLSearchParams({ q: $("#q").value, output_modality: $("#q-type").value });

  async function search() {
    let query, data;
    do { query = searchQuery(); data = await api(query); } while (query !== searchQuery()); // you may have kept typing
    const { results, total } = data;
    $("#found").textContent = !total ? "No models match. Try fewer words or another type."
      : total > results.length ? `Showing the newest ${results.length} of ${total} models` : `${total} model${total === 1 ? "" : "s"}`;
    $("#results").replaceChildren(...(total ? [head("Model", "Context", "In/1M", "Out/1M", "")] : []), ...results.map((r) => {
      const price = r.usd_per_audio_hour ?? r.input_per_mtok;
      const tier = price === 0 ? "free" : r.output_modalities.some((x) => x !== "text") ? "media" : price != null && price < 0.5 ? "budget" : "balanced";
      const entry = { id: r.id, role: r.name, tier, strengths: [], weaknesses: [], providers: [] };
      return h("div", { class: "result" }, h("div", { class: "line" },
        h("div", { class: "name" }, modelName(r.id), h("div", { class: "about" }, types({ inputs: r.input_modalities, outputs: r.output_modalities }))),
        stat("Context", tokens(r.context_length)), prices(r),
        h("div", { class: "row" }, config.models.some((m) => m.id === r.id) ? h("span", { class: "tag on" }, "Added") : pickerButton("Add", entry))));
    }));
    $("#results").scrollTop = 0;
  }

  let searchTimer;
  function searchSoon() {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => $("#search-form").requestSubmit(), 300);
  }

  // ---------------------------------------------------------------- provider picker (opens under the row of its button)
  function pickerButton(label, entry) {
    const b = button(label, "ghost", async () => {
      const row = b.closest(".line, .row:not(.line .row)");
      if (row.nextElementSibling?.classList.contains("picker")) { row.nextElementSibling.remove(); return; }
      const { providers } = await api("/providers?model=" + encodeURIComponent(entry.id));
      row.after(picker(entry, providers, b));
      row.nextElementSibling.scrollIntoView({ block: "nearest" });
    });
    return b;
  }

  function picker(entry, providers, opener) {
    const chosen = new Set(entry.providers);
    const exists = config.models.some((m) => m.id === entry.id);
    // Saved providers that are offline right now stay listed, so saving can't silently drop them.
    const gone = [...chosen].filter((slug) => !providers.some((p) => p.slug === slug));
    const any = h("input", { type: "checkbox", checked: !chosen.size, onchange: () => {
      if (any.checked) { chosen.clear(); boxes.forEach((b) => { b.checked = false; }); } else any.checked = !chosen.size;
    } });
    const boxes = [];
    const choice = (name, slug) => {
      const b = h("input", { type: "checkbox", checked: chosen.has(slug), onchange: () => {
        if (b.checked) chosen.add(slug); else chosen.delete(slug);
        any.checked = !chosen.size;
      } });
      boxes.push(b);
      return h("label", { class: "check" }, b, h("span", {}, name, h("small", {}, slug)));
    };
    const el = h("div", { class: "picker" },
      h("label", { class: "check" }, any, "Any provider (OpenRouter picks the best available)"),
      h("div", { class: "list" },
        head("Or choose one or more", "Context", "In/1M", "Out/1M", "Tokens/s", "Latency", "Uptime", "Precision"),
        gone.map((slug) => h("div", { class: "line" }, choice("Unavailable right now", slug))),
        providers.map((p) => h("div", { class: "line" }, choice(p.provider, p.slug),
          stat("Context", tokens(p.context_length)), prices(p), stat("Tokens/s", speed(p.throughput_tps)),
          stat("Latency", p.latency == null ? "–" : (p.latency / 1000).toFixed(2) + "s"),
          stat("Uptime", p.uptime_1d == null ? "–" : p.uptime_1d.toFixed(1) + "%"),
          stat("Precision", p.quantization || "–")))),
      h("div", { class: "row" },
        button(exists ? "Save providers" : "Add model", "", async () => {
          if (chosen.size > 20) throw new Error("Choose at most 20 providers");
          await commit((c) => {
            const saved = c.models.find((m) => m.id === entry.id);
            if (saved) saved.providers = [...chosen]; else c.models.push({ ...entry, providers: [...chosen] });
          });
          el.remove();
          if (exists) { toast("Providers saved"); return; }
          const added = h("span", { class: "tag on", tabindex: -1 }, "Added");
          opener.replaceWith(added); added.focus();
        }),
        button("Cancel", "ghost", () => { el.remove(); opener.focus(); })));
    return el;
  }

  // ---------------------------------------------------------------- playground
  const pgModel = () => config.models.find((m) => m.id === $("#pg-model").value);

  function renderPlayground() {
    const current = $("#pg-model").value;
    $("#pg-model").replaceChildren(...config.models.filter((m) => live[m.id]).map((m) => h("option", { value: m.id }, m.id)));
    $("#pg-model").value = live[current] ? current : config.default_model;
    renderPlaygroundModel();
  }

  function renderPlaygroundModel() {
    const m = pgModel();
    if (!m) return;
    const s = live[m.id] || {}, current = $("#pg-provider").value;
    $("#pg-provider").replaceChildren(h("option", { value: "" }, m.providers.length > 1 ? "Any saved provider" : m.providers[0] || "Any"),
      ...(m.providers.length > 1 ? m.providers : []).map((p) => h("option", { value: p }, p)));
    $("#pg-provider").value = m.providers.length > 1 && m.providers.includes(current) ? current : "";
    const form = FORMS[s.kind] || FORMS.chat;
    const price = s.usd_per_audio_hour != null ? money(s.usd_per_audio_hour) + " per hour of audio"
      : s.input_per_mtok != null ? `${money(s.input_per_mtok)} in, ${money(s.output_per_mtok)} out` : null;
    $("#pg-about").replaceChildren(m.role ? h("p", {}, h("b", {}, m.role)) : "", writing(m) ? writingNote() : h("p", {}, m.about), traits(m));
    $("#pg-info").replaceChildren(...[["Types", types(s)], ["Size", m.size], ["Context", s.context_length && tokens(s.context_length)],
      [s.usd_per_audio_hour != null ? "Price" : "Price per 1M", price], ["Speed", s.tps && Math.round(s.tps) + " tokens/s"]]
      .filter(([, value]) => value).flatMap(([label, value]) => [h("dt", {}, label), h("dd", {}, value)]));
    $("#pg-empty").textContent = form.info || `Send a message to try ${m.id.split("/").pop()}`;
    $("#pg-settings").hidden = form !== FORMS.chat;
    $("#pg-image-row").hidden = form !== FORMS.chat || !(s.inputs || []).includes("image");
    $("#pg-text").placeholder = form.text;
    $("#pg-text").hidden = s.kind === "transcription";
    $("#pg-file-row").hidden = s.kind !== "transcription";
    if ($("#pg-extra").dataset.kind !== s.kind) { $("#pg-extra").value = ""; $("#pg-extra").dataset.kind = s.kind; }
    $("#pg-extra").hidden = !form.extra;
    $("#pg-extra").placeholder = form.extra || "";
    $("#pg-voices").replaceChildren(...(s.voices || []).map((v) => h("option", { value: v })));
    showFiles();
  }

  // The buttons for choosing files show the chosen file's name.
  function showFiles() {
    const name = (sel, label) => { $(sel).nextElementSibling.textContent = $(sel).files[0]?.name || label; };
    name("#pg-image", "Attach image");
    name("#pg-file", "Choose audio file");
    $("#pg-image-clear").hidden = $("#pg-image-row").hidden || !$("#pg-image").files.length;
  }
  function clearImage() { $("#pg-image").value = ""; showFiles(); }

  // What each model type needs. `input` turns the form into that type's request.
  const FORMS = {
    chat: { text: "Type a message. Enter sends, Shift+Enter adds a line." },
    image: { text: "Describe the image", info: "Makes an image", input: (text) => ({ prompt: text }) },
    video: { text: "Describe the video", info: "Makes a video (takes a few minutes)", input: (text) => ({ prompt: text }) },
    speech: { text: "Text to read aloud", info: "Turns text into speech", extra: "Voice (optional)",
      input: (text, extra) => ({ input: text, ...(extra ? { voice: extra } : {}) }) },
    transcription: { text: "", info: "Choose an audio file (max 25 MB)" },
    decisions: { text: "Text to judge", info: "Answers a yes/no question about your text", extra: "Yes/no question", needsExtra: true,
      input: (text, extra) => ({ state: text, questions: { answer: { type: "noul", instructions: extra } } }) },
    embeddings: { text: "Text to embed", info: "Turns text into numbers for search", input: (text) => ({ input: text }) },
    rerank: { text: "Documents, one per line", info: "Sorts documents by relevance", extra: "Search query", needsExtra: true,
      input: (text, extra) => ({ query: extra, documents: text.split("\n").filter((l) => l.trim()) }) },
  };

  const media = (urls, kind) => urls.filter((u) => /^(https:|data:(image|audio|video)\/)/.test(u)).flatMap((u) => [
    kind === "image" ? h("img", { src: u, alt: "Image" }) : h(kind === "video" ? "video" : "audio", { src: u, controls: true }),
    u.startsWith("https:") ? h("a", { href: u, target: "_blank", rel: "noopener noreferrer" }, "Open file (link works for 24 hours)") : null]);

  function show(cls, who, text, urls = [], kind = "") {
    const el = h("div", { class: "msg " + cls }, h("span", { class: "who" }, who), text, media(urls, kind));
    $("#pg-log").append(el);
    $("#pg-log").scrollTop = $("#pg-log").scrollHeight;
    return el;
  }

  // Change the log and keep its end in view, unless you've scrolled up to read.
  function follow(change) {
    const log = $("#pg-log"), atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    change();
    if (atEnd) log.scrollTop = log.scrollHeight;
  }

  async function result({ job }, signal) {
    for (;;) {
      const r = await api("/playground/" + job, "GET", undefined, signal);
      if (!r.pending) return r;
    }
  }

  const readImage = (file) => new Promise((ok, fail) => {
    if (file.size > 4e6) { fail(new Error("Images can be at most 4 MB")); return; }
    const reader = new FileReader();
    reader.onload = () => ok(reader.result);
    reader.onerror = () => fail(new Error("Couldn't read that image"));
    reader.readAsDataURL(file);
  });

  function summary(r) {
    if (r.cost_usd) { total += r.cost_usd; $("#pg-total").textContent = `${spent(total)} spent`; }
    const rate = r.output_tokens && r.seconds ? `${Math.round(r.output_tokens / r.seconds)} tokens/s` : null;
    return h("span", { class: "muted" }, [r.provider, r.seconds + "s", r.output_tokens ? r.output_tokens + " tokens" : null, rate,
      r.cost_usd == null ? null : "$" + r.cost_usd.toFixed(5)].filter(Boolean).join(", "));
  }

  // Ask the model for the next reply to `talk`, showing it as it's written.
  async function reply(m, provider, signal, talk) {
    const started = performance.now(), system = $("#pg-system").value.trim();
    const text = document.createTextNode(""), el = show("", m.id + " is thinking…", text);
    const r = { provider: null, output_tokens: null, cost_usd: null };
    let images = [];
    try {
      const res = await request("/playground", "POST", { model: m.id, provider,
        temperature: $("#pg-temp").value === "" ? null : +$("#pg-temp").value, max_tokens: +$("#pg-max").value || null,
        messages: [...(system ? [{ role: "system", content: system }] : []), ...talk] }, signal);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      for (let rest = ""; ;) {
        const { done, value } = await reader.read();
        if (done) break;
        const lines = (rest + value).split("\n");
        rest = lines.pop();
        for (const line of lines) {
          if (!line.startsWith("data: {")) continue;
          const c = JSON.parse(line.slice(6));
          if (c.error) throw new Error("The model stopped with an error. Try again or pick another provider.");
          const delta = c.choices?.[0]?.delta || {};
          if (delta.content) follow(() => { text.data += delta.content; el.firstChild.textContent = m.id; });
          images = images.concat((delta.images || []).map((i) => i.image_url?.url).filter(Boolean));
          r.provider = c.provider || r.provider;
          if (c.usage) { r.output_tokens = c.usage.completion_tokens; r.cost_usd = c.usage.cost; }
        }
      }
    } catch (err) {
      if (!text.data) { el.remove(); throw err; } // nothing to keep
      if (err.name !== "AbortError") el.append(h("div", { class: "err" }, err.message));
    }
    r.seconds = +((performance.now() - started) / 1000).toFixed(1);
    el.firstChild.textContent = m.id;
    if (!text.data && !images.length) text.data = "(empty reply: try a higher max reply tokens)";
    const answer = text.data;
    talk.push({ role: "assistant", content: answer });
    document.querySelectorAll(".retry").forEach((b) => b.remove()); // only the latest reply can be retried
    const retry = button("Retry", "plain retry", async () => {
      const next = pgModel();
      if (live[next.id].kind !== "chat") throw new Error("Pick a text model to retry with");
      await withStop(async (s) => {
        const last = talk.pop();
        el.hidden = true;
        try { await reply(next, $("#pg-provider").value || null, s, talk); el.remove(); }
        catch (err) { talk.push(last); el.hidden = false; throw err; }
      });
    });
    const copy = copyButton("Copy", answer);
    copy.className = "plain";
    follow(() => el.append(...media(images, "image").filter(Boolean), h("div", { class: "row" }, copy, retry, summary(r))));
  }

  async function withStop(work) {
    if (stop) throw new Error("Wait for the current reply, or stop it first");
    stop = new AbortController();
    $("#pg-stop").hidden = false;
    try { await work(stop.signal); } finally { stop = null; $("#pg-stop").hidden = true; }
  }

  async function send(signal) {
    const m = pgModel(), provider = $("#pg-provider").value || null;
    if (!m) throw new Error("Add a model first");
    const kind = (live[m.id] || {}).kind || "chat", form = FORMS[kind];
    if (!form) throw new Error(`The playground can't run ${kind} models yet`);
    const text = $("#pg-text").value.trim(), extra = $("#pg-extra").value.trim();
    const file = $("#pg-file").files[0], picture = $("#pg-image-row").hidden ? null : $("#pg-image").files[0];
    if (kind === "transcription" ? !file : !text) throw new Error(kind === "transcription" ? "Choose an audio file first" : "Type something first");
    if (form.needsExtra && !extra) throw new Error(`Fill in: ${form.extra}`);
    if (kind === "video" && !confirm("A video can cost from a few cents to several dollars. Make it?")) return;
    const image = picture ? await readImage(picture) : null;
    const sent = show("user", "You", kind === "transcription" ? file.name : form.needsExtra ? `${extra}\n\n${text}` : text,
      image ? [image] : [], "image");
    const talk = chat, before = talk.length; // "New chat" may replace `chat` while this runs
    try {
      if (kind === "chat") {
        talk.push({ role: "user", content: image ? [{ type: "text", text }, { type: "image_url", image_url: { url: image } }] : text });
        $("#pg-text").value = "";
        await reply(m, provider, signal, talk);
        clearImage();
        return;
      }
      let job;
      if (kind === "transcription") {
        const body = new FormData();
        body.append("model", m.id); body.append("provider", provider || ""); body.append("file", file);
        job = await api("/playground/transcribe", "POST", body, signal);
      } else job = await api("/playground", "POST", { model: m.id, provider, input: form.input(text, extra) }, signal);
      const r = await result(job, signal);
      $("#pg-text").value = "";
      show("", m.id, r.text || (r.urls.length ? "" : "(empty reply)"), r.urls, r.kind).append(h("div", { class: "row" }, summary(r)));
    } catch (err) {
      talk.length = before;
      sent.remove();
      if (talk === chat && !$("#pg-text").value) $("#pg-text").value = text;
      throw err;
    }
  }

  // ---------------------------------------------------------------- keys
  async function loadKeys() {
    const data = await api("/keys");
    const entry = (k) => h("div", { class: "entry" }, h("div", { class: "row between" },
      h("div", {}, h("strong", {}, k.name), k.is_admin ? h("span", { class: "tag" }, "Admin") : null,
        h("small", {}, `ork_${k.kid}_…, created ${new Date(k.created_at * 1000).toLocaleDateString()}`),
        h("small", {}, `${spent(k.today?.usd)} of $${data.daily_budget_usd} spent today`)),
      k.revoked_at ? null : button("Revoke", "danger", async () => {
        if (confirm(`Revoke "${k.name}"? It stops working immediately.`)) { await api("/keys/" + k.kid, "DELETE"); await loadKeys(); }
      })));
    const active = data.keys.filter((k) => !k.revoked_at), revoked = data.keys.filter((k) => k.revoked_at);
    $("#keys").replaceChildren(
      ...(active.length ? active.map(entry) : [h("p", { class: "muted" }, "No keys yet. Claude needs one to connect.")]),
      revoked.length ? h("details", { class: "entry" }, h("summary", { class: "muted" }, `${revoked.length} revoked`), revoked.map(entry)) : "");
  }

  // ---------------------------------------------------------------- dashboard
  let by = "day";

  async function loadSpending() {
    const data = await api("/spending?by=" + by);
    $("#by").replaceChildren(...["day", "week", "month", "year"].map((p) => {
      const b = button(p[0].toUpperCase() + p.slice(1), "ghost", async () => { by = p; await loadSpending(); });
      b.ariaPressed = String(p === by);
      return b;
    }));
    renderSpending(data);
  }

  function renderSpending({ periods, models, total_usd: sum }) {
    const label = (day, long) => new Date(day + "T00:00Z").toLocaleDateString([], { timeZone: "UTC", year: by === "year" || long ? "numeric" : undefined,
      month: by === "year" ? undefined : "short", day: by === "day" || by === "week" ? "numeric" : undefined });
    const name = (day) => (by === "week" ? "Week of " : "") + label(day, true);
    const totals = periods.map((_, i) => models.reduce((t, m) => t + m.by_period[i], 0));
    $("#dash-total").replaceChildren(h("strong", {}, spent(sum)), h("span", { class: "muted" },
      ` in the last ${periods.length} ${by}s, ${spent(totals.at(-1))} so far this ${by}`.replace("this day", "today")));

    // Coloured models first, in colour order; the rest share one grey block.
    const series = models.filter((m) => m.colour && m.usd > 0).sort((a, b) => a.colour - b.colour)
      .map((m) => ({ name: m.model, colour: m.colour, values: m.by_period }));
    const rest = models.filter((m) => !m.colour && m.usd > 0);
    if (rest.length) series.push({ name: "Other models", colour: 0, values: periods.map((_, i) => rest.reduce((t, m) => t + m.by_period[i], 0)) });

    const most = Math.max(...totals), step = 10 ** Math.floor(Math.log10(most || 1));
    const top = [1, 2, 2.5, 5, 10].map((n) => n * step).find((n) => n >= most) || step;
    const dollars = (n) => "$" + (n >= 10 ? n.toFixed(0) : String(+n.toPrecision(3)));
    const every = Math.ceil(periods.length / 6);
    $("#chart").hidden = $("#legend").hidden = !most;
    $("#chart").replaceChildren(
      h("div", { class: "grid", "aria-hidden": "true" }, [top, top / 2, 0].map((n) => h("span", {}, dollars(n)))),
      h("div", { class: "columns" }, periods.map((day, i) => {
        const parts = series.filter((s) => s.values[i] > 0);
        const bar = h("div", { class: "bar" }, parts.map((s) => {
          const part = h("i", { class: "c" + s.colour });
          part.style.flexGrow = (s.values[i] / totals[i]) * 100; // shares below 1 in total wouldn't fill the bar
          return part;
        }));
        bar.style.height = (totals[i] / top) * 100 + "%";
        const lines = parts.map((s) => [s, s.values[i]]).sort((a, b) => b[1] - a[1]);
        return h("div", { class: "column" + (i > periods.length / 2 ? " late" : ""), tabindex: "0", role: "img",
          "aria-label": `${name(day)}: ${spent(totals[i])}. ` + lines.map(([s, v]) => `${s.name} ${spent(v)}`).join(", ") },
          bar, (periods.length - 1 - i) % every ? null : h("small", {}, label(day)),
          h("div", { class: "tip" }, h("b", {}, spent(totals[i])), h("span", { class: "muted" }, name(day)),
            lines.map(([s, v]) => h("div", {}, h("i", { class: "c" + s.colour }), h("b", {}, spent(v)), " " + s.name))));
      })));
    $("#legend").replaceChildren(...series.map((s) => h("span", {}, h("i", { class: "c" + s.colour }), s.name)));

    $("#by-model").replaceChildren(head("Model", "Spent", "Share", "Requests", "Tokens"), ...(models.length ? models.map((m) =>
      h("div", { class: "line" }, h("span", {}, h("i", { class: "key c" + m.colour }), m.model === "other" ? "Not recorded by model" : modelName(m.model)),
        stat("Spent", m.usd > 0 ? spent(m.usd) : "free"), stat("Share", sum ? Math.round((m.usd / sum) * 100) + "%" : "–"),
        stat("Requests", String(m.requests)), stat("Tokens", tokens(m.tokens)))) : [h("p", { class: "muted" }, "Nothing spent yet in this period.")]));

    const paid = models.filter((m) => m.usd > 0);
    $("#by-period").hidden = !paid.length;
    $("#by-period .scroll").replaceChildren(h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Period"), h("th", {}, "Total"), paid.map((m) => h("th", {}, m.model)))),
      h("tbody", {}, periods.map((day, i) => [day, i]).filter(([, i]) => totals[i] > 0).reverse().map(([day, i]) =>
        h("tr", {}, h("th", {}, name(day)), h("td", {}, spent(totals[i])), paid.map((m) => h("td", {}, m.by_period[i] ? spent(m.by_period[i]) : "–")))))));
  }

  // ---------------------------------------------------------------- wiring
  onSubmit("#login-form", async () => { await api("/login", "POST", { token: $("#token").value }); $("#token").value = ""; await load(); });
  onClick("#logout", async () => { await api("/logout", "POST").catch(() => {}); signedIn(false); });
  onClick("#add-open", async () => { $("#add").showModal(); $("#results").replaceChildren(); await search(); });
  $("#add-close").addEventListener("click", () => $("#add").close());
  onSubmit("#search-form", search);
  $("#q").addEventListener("input", searchSoon);
  $("#q-type").addEventListener("change", searchSoon);
  onSubmit("#key-form", async () => {
    const r = await api("/keys", "POST", { name: $("#key-name").value, admin: $("#key-admin").checked });
    $("#new-key").hidden = false;
    $("#new-key").replaceChildren(h("strong", {}, `Copy "${r.name}" now. It's only shown once.`), h("pre", {}, r.key), copyButton("Copy key", r.key));
    $("#claude-cmd").textContent = $("#claude-cmd").textContent.replace(/Bearer [^"]+/, "Bearer " + r.key);
    $("#claude-help").textContent = `Uses your new key "${r.name}". Copy this and run it in a terminal.`;
    $("#key-name").value = ""; $("#key-admin").checked = false;
    await loadKeys();
    $("#new-key").scrollIntoView({ block: "nearest" });
  });
  onClick("#copy-cmd", async () => {
    if ($("#claude-cmd").textContent.includes("<YOUR_KEY>")) throw new Error("Create an API key first");
    await navigator.clipboard.writeText($("#claude-cmd").textContent);
    toast("Command copied");
  });
  $("#pg-model").addEventListener("change", renderPlaygroundModel);
  $("#pg-image").addEventListener("change", showFiles);
  $("#pg-file").addEventListener("change", showFiles);
  $("#pg-image-clear").addEventListener("click", clearImage);
  onSubmit("#pg-form", () => withStop(send));
  $("#pg-stop").addEventListener("click", () => stop?.abort());
  onClick("#pg-clear", () => { stop?.abort(); chat = []; $("#pg-log").replaceChildren(); $("#pg-text").focus(); });
  $("#pg-text").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#pg-form").requestSubmit(); }
  });
  $("#pg-more").open = matchMedia("(min-width: 901px)").matches;
  window.addEventListener("beforeunload", (e) => { if (Object.keys(edits).length) e.preventDefault(); });
  window.addEventListener("hashchange", showTab);
  showTab();
  start();
})();
