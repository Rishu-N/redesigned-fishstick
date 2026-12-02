import { Hono } from "hono";
import { bodyLimit } from "hono/body-limit";
import { cors } from "hono/cors";
import { filterShortlist, getCatalog, recommend, refreshCatalog, searchAll, type ModelFilter } from "./catalog";
import { admin } from "./admin";
import { handleMcp } from "./mcp";
import { assertModelAllowed, callOpenRouter, HttpError, sanitizeChatBody, upstreamError } from "./openrouter";
import { clientIp, extractKey, lookupKey, SECURITY_HEADERS, type KeyRecord } from "./security";

export { AuthGuard } from "./security";

type Vars = { keyHash: string; keyRec: KeyRecord };
const app = new Hono<{ Bindings: Env; Variables: Vars }>();

// ---- security headers on every response ----
app.use("*", async (c, next) => {
  await next();
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) c.res.headers.set(k, v);
  if (c.req.path.startsWith("/admin") && !c.req.path.startsWith("/admin/api")) {
    c.res.headers.set(
      "Content-Security-Policy",
      "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    );
  }
  c.res.headers.delete("x-powered-by");
});

// ---- CORS: off unless ALLOWED_ORIGINS is set ----
app.use("*", (c, next) => {
  const allowed = (c.env.ALLOWED_ORIGINS || "").split(",").map((s) => s.trim()).filter(Boolean);
  if (!allowed.length) return next();
  return cors({
    origin: (o) => (allowed.includes(o) ? o : null),
    allowHeaders: ["Authorization", "Content-Type", "X-API-Key", "Mcp-Protocol-Version", "Mcp-Session-Id"],
    allowMethods: ["GET", "POST", "OPTIONS"],
    maxAge: 600,
  })(c, next);
});

// ---- public ----
app.get("/", (c) =>
  c.json({
    name: "openrouter-model-router",
    docs: "Send `Authorization: Bearer <key>`. Endpoints: GET /v1/models, GET /v1/models/{id}, GET /v1/catalog, POST /v1/recommend, POST /v1/chat/completions, POST /mcp",
  }),
);
app.get("/health", (c) => c.json({ ok: true }));

// ---- auth + rate limiting for everything else ----
app.use("/v1/*", authenticate);
app.use("/mcp", authenticate);

async function authenticate(c: any, next: () => Promise<void>) {
  const env = c.env as Env;
  const guard = env.AUTH_GUARD.get(env.AUTH_GUARD.idFromName(clientIp(c.req.raw)));

  // Check the per-IP cooldown BEFORE validating, so a throttled caller learns nothing about key validity.
  const [waitMs, found] = await Promise.all([guard.check(), lookupKey(env, extractKey(c.req.raw))]);
  if (waitMs > 0) return tooMany(c, waitMs, "Too many failed authentication attempts");

  if (!found) {
    const cooldown = await guard.fail();
    c.header("Retry-After", String(Math.ceil(cooldown / 1000)));
    c.header("WWW-Authenticate", 'Bearer realm="openrouter-model-router"');
    return c.json({ error: { message: "Invalid or missing API key" } }, 401);
  }

  const { success } = await env.KEY_LIMITER.limit({ key: found.hash });
  if (!success) return tooMany(c, 60_000, "Rate limit exceeded for this API key");

  c.set("keyHash", found.hash);
  c.set("keyRec", found.rec);
  await next();
}

function tooMany(c: any, ms: number, message: string) {
  c.header("Retry-After", String(Math.ceil(ms / 1000)));
  return c.json({ error: { message } }, 429);
}

// ---- REST API ----
const num = (v: string | undefined) => (v == null || v === "" ? undefined : Number(v));
function parseFilter(q: Record<string, string>): ModelFilter {
  return {
    input_modality: q.input_modality,
    output_modality: q.output_modality,
    tier: q.tier,
    min_context: num(q.min_context),
    max_input_price: num(q.max_input_price),
    max_output_price: num(q.max_output_price),
    require_tools: q.require_tools === "true",
    sort: q.sort as ModelFilter["sort"],
    limit: Math.min(num(q.limit) ?? 100, 100),
  };
}

app.get("/v1/models", async (c) => {
  const cat = await getCatalog(c.env, c.executionCtx);
  return c.json({ updated_at: cat.updated_at, data: filterShortlist(cat.shortlist, parseFilter(c.req.query())) });
});

app.get("/v1/models/:id{.+}", async (c) => {
  const id = c.req.param("id");
  const cat = await getCatalog(c.env, c.executionCtx);
  const m = cat.shortlist.find((x) => x.id === id) ?? cat.all.find((x) => x.id === id);
  return m ? c.json(m) : c.json({ error: { message: "Model not found" } }, 404);
});

app.get("/v1/catalog", async (c) => {
  const q = c.req.query();
  const cat = await getCatalog(c.env, c.executionCtx);
  return c.json({ total_models: cat.total_models, data: searchAll(cat.all, (q.q ?? "").slice(0, 100), parseFilter(q)) });
});

app.post("/v1/recommend", bodyLimit({ maxSize: 16 * 1024 }), async (c) => {
  const body = await c.req.json().catch(() => ({}));
  const cat = await getCatalog(c.env, c.executionCtx);
  return c.json({ data: recommend(cat.shortlist, body ?? {}) });
});

app.post("/v1/chat/completions", bodyLimit({ maxSize: 4 * 1024 * 1024 }), async (c) => {
  const raw = await c.req.json().catch(() => {
    throw new HttpError(400, "Invalid JSON");
  });
  const body = sanitizeChatBody(c.env, raw, c.get("keyHash"));
  await assertModelAllowed(c.env, body.model, c.executionCtx);
  const res = await callOpenRouter(c.env, body, c.req.raw.signal);
  if (!res.ok) throw await upstreamError(res);
  // Pass through (streams SSE when body.stream === true). Only forward safe headers.
  return new Response(res.body, {
    status: res.status,
    headers: { "Content-Type": res.headers.get("Content-Type") ?? "application/json" },
  });
});

// ---- admin UI + API (ADMIN_TOKEN) ----
app.route("/admin", admin);

// ---- MCP (Streamable HTTP, stateless) ----
app.all("/mcp", bodyLimit({ maxSize: 4 * 1024 * 1024 }), (c) => handleMcp(c.req.raw, c.env, c.executionCtx, c.get("keyHash")));

// ---- errors ----
app.notFound((c) => c.json({ error: { message: "Not found" } }, 404));
app.onError((err, c) => {
  if (err instanceof HttpError) return c.json({ error: { message: err.message } }, err.status as any);
  const id = crypto.randomUUID();
  console.error(`[${id}]`, err instanceof Error ? err.message : "unknown error"); // never log request bodies/keys
  return c.json({ error: { message: "Internal error", request_id: id } }, 500);
});

export default {
  fetch: app.fetch,
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(refreshCatalog(env));
  },
} satisfies ExportedHandler<Env>;
