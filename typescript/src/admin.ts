import { Hono } from "hono";
import { bodyLimit } from "hono/body-limit";
import { getCatalog, refreshCatalog, searchAll } from "./catalog";
import { ADMIN_CSS, ADMIN_HTML, ADMIN_JS } from "./admin-ui";
import { clientIp, sha256Hex, type KeyRecord } from "./security";
import { loadConfig, MAX_SHORTLIST, saveConfig, type ShortlistEntry } from "./shortlist";

const TIERS = new Set(["frontier", "balanced", "budget", "free", "media", "router"]);

export const admin = new Hono<{ Bindings: Env }>();

// ---- static UI (no auth needed to load the page; every API call needs the admin token) ----
admin.get("/", (c) => c.html(ADMIN_HTML));
admin.get("/app.js", (c) => c.body(ADMIN_JS, 200, { "Content-Type": "text/javascript; charset=utf-8" }));
admin.get("/app.css", (c) => c.body(ADMIN_CSS, 200, { "Content-Type": "text/css; charset=utf-8" }));

// ---- admin auth: ADMIN_TOKEN secret, constant-time compare, same per-IP throttle as API keys ----
admin.use("/api/*", async (c, next) => {
  const env = c.env;
  if (!env.ADMIN_TOKEN || env.ADMIN_TOKEN.length < 24) {
    return c.json({ error: { message: "ADMIN_TOKEN secret is not set (min 24 chars)" } }, 503);
  }
  const guard = env.AUTH_GUARD.get(env.AUTH_GUARD.idFromName(clientIp(c.req.raw)));
  const waitMs = await guard.check();
  if (waitMs > 0) {
    c.header("Retry-After", String(Math.ceil(waitMs / 1000)));
    return c.json({ error: { message: "Too many failed attempts" } }, 429);
  }
  const auth = c.req.header("authorization") ?? "";
  const given = auth.toLowerCase().startsWith("bearer ") ? auth.slice(7).trim() : "";
  const [a, b] = await Promise.all([sha256Hex(given), sha256Hex(env.ADMIN_TOKEN)]);
  const enc = new TextEncoder();
  if (!given || !crypto.subtle.timingSafeEqual(enc.encode(a), enc.encode(b))) {
    const cooldown = await guard.fail();
    c.header("Retry-After", String(Math.ceil(cooldown / 1000)));
    return c.json({ error: { message: "Invalid admin token" } }, 401);
  }
  // Same-origin only: the UI never needs cross-site calls.
  const origin = c.req.header("origin");
  if (origin && origin !== new URL(c.req.url).origin) return c.json({ error: { message: "Bad origin" } }, 403);
  await next();
});

// ---- shortlist config ----
admin.get("/api/config", async (c) => {
  const [config, catalog] = await Promise.all([loadConfig(c.env), getCatalog(c.env, c.executionCtx)]);
  return c.json({ config, catalog: { updated_at: catalog.updated_at, shortlist: catalog.shortlist }, max: MAX_SHORTLIST });
});

admin.put("/api/config", bodyLimit({ maxSize: 64 * 1024 }), async (c) => {
  const body = (await c.req.json().catch(() => null)) as { models?: unknown; default_model?: unknown } | null;
  if (!body || !Array.isArray(body.models)) return c.json({ error: { message: "models[] required" } }, 400);
  if (body.models.length === 0 || body.models.length > MAX_SHORTLIST)
    return c.json({ error: { message: `Between 1 and ${MAX_SHORTLIST} models` } }, 400);

  const catalog = await getCatalog(c.env, c.executionCtx);
  const known = new Set(catalog.all.map((m) => m.id));
  const seen = new Set<string>();
  const models: ShortlistEntry[] = [];
  for (const raw of body.models as Record<string, unknown>[]) {
    const id = String(raw?.id ?? "");
    if (!known.has(id)) return c.json({ error: { message: `Unknown OpenRouter model: ${id.slice(0, 128)}` } }, 400);
    if (seen.has(id)) continue;
    seen.add(id);
    const tier = TIERS.has(String(raw.tier)) ? (raw.tier as ShortlistEntry["tier"]) : "budget";
    const role = String(raw.role ?? "").slice(0, 200) || "Custom";
    const clean = (v: unknown) =>
      Array.isArray(v) ? v.map((x) => String(x).slice(0, 120)).filter(Boolean).slice(0, 10) : undefined;
    const n = raw.notes as Record<string, unknown> | undefined;
    const notes = n ? { strengths: clean(n.strengths), weaknesses: clean(n.weaknesses) } : undefined;
    models.push({ id, role, tier, ...(notes ? { notes } : {}) });
  }
  const default_model = typeof body.default_model === "string" && seen.has(body.default_model) ? body.default_model : models[0].id;

  await saveConfig(c.env, { models, default_model });
  const fresh = await refreshCatalog(c.env); // rebuild immediately so changes are live
  return c.json({ ok: true, updated_at: fresh.updated_at, count: fresh.shortlist.length });
});

admin.post("/api/refresh", async (c) => {
  const fresh = await refreshCatalog(c.env);
  return c.json({ ok: true, updated_at: fresh.updated_at });
});

admin.get("/api/search", async (c) => {
  const q = c.req.query();
  const catalog = await getCatalog(c.env, c.executionCtx);
  const num = (v?: string) => (v ? Number(v) : undefined);
  return c.json({
    total: catalog.total_models,
    results: searchAll(catalog.all, (q.q ?? "").slice(0, 100), {
      input_modality: q.input_modality || undefined,
      output_modality: q.output_modality || undefined,
      max_input_price: num(q.max_input_price),
      require_tools: q.require_tools === "true",
      sort: (q.sort as "price" | "newest" | "context") || "newest",
      limit: 50,
    }),
  });
});

// ---- API keys (only hashes are stored; the raw key is shown once) ----
admin.get("/api/keys", async (c) => {
  const list = await c.env.KV.list<KeyRecord>({ prefix: "apikey:", limit: 1000 });
  const keys = await Promise.all(
    list.keys.map(async (k) => {
      const rec = k.metadata ?? (await c.env.KV.get<KeyRecord>(k.name, "json"));
      return { id: k.name.slice(7, 23), name: rec?.name ?? "?", created_at: rec?.created_at ?? null, disabled: !!rec?.disabled };
    }),
  );
  return c.json({ keys });
});

admin.post("/api/keys", bodyLimit({ maxSize: 4096 }), async (c) => {
  const { name } = ((await c.req.json().catch(() => ({}))) ?? {}) as { name?: string };
  if (!name || !/^[\w .-]{1,64}$/.test(name)) return c.json({ error: { message: "name: 1-64 chars [A-Za-z0-9 _.-]" } }, 400);
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const key = "ork_" + btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const hash = await sha256Hex(key);
  const rec: KeyRecord = { name, created_at: new Date().toISOString() };
  await c.env.KV.put(`apikey:${hash}`, JSON.stringify(rec), { metadata: rec });
  return c.json({ key, id: hash.slice(0, 16), name });
});

admin.delete("/api/keys/:id", async (c) => {
  const id = c.req.param("id");
  if (!/^[0-9a-f]{16}$/.test(id)) return c.json({ error: { message: "Bad id" } }, 400);
  const list = await c.env.KV.list({ prefix: `apikey:${id}`, limit: 2 });
  if (list.keys.length !== 1) return c.json({ error: { message: "Key not found" } }, 404);
  await c.env.KV.delete(list.keys[0].name);
  return c.json({ ok: true });
});
