import { loadConfig, type ShortlistEntry } from "./shortlist";

const OR_BASE = "https://openrouter.ai/api/v1";
const CATALOG_KEY = "catalog:v1";
const CATALOG_TTL_SECONDS = 60 * 60; // cron refreshes every 15 min; this is a safety net

// ---------- OpenRouter response shapes (only the fields we use) ----------
interface OrPricing { [k: string]: string | number | undefined }
interface OrModel {
  id: string;
  name: string;
  created: number;
  description?: string;
  context_length?: number;
  architecture?: { input_modalities?: string[]; output_modalities?: string[] };
  pricing?: OrPricing;
  top_provider?: { max_completion_tokens?: number | null; is_moderated?: boolean };
  supported_parameters?: string[];
  reasoning?: { mandatory?: boolean; supported_efforts?: string[] } | null;
  knowledge_cutoff?: string | null;
}
interface OrEndpoint {
  provider_name: string;
  quantization?: string;
  pricing?: OrPricing;
  status?: number;
  uptime_last_1d?: number | null;
  throughput_last_30m?: unknown;
  latency_last_30m?: unknown;
}

// ---------- Public shapes ----------
export interface Pricing {
  /** USD per 1M input tokens (null = dynamic / varies by routed model) */
  input_per_mtok: number | null;
  output_per_mtok: number | null;
  cache_read_per_mtok: number | null;
  /** Other per-unit prices reported by OpenRouter (USD, raw units: per image, per request, etc.) */
  other: Record<string, number>;
}

export interface ProviderStat {
  provider: string;
  throughput_tps: number | null;
  latency: number | null;
  uptime_1d: number | null;
  quantization: string | null;
  input_per_mtok: number | null;
  output_per_mtok: number | null;
}

export interface ModelInfo {
  id: string;
  name: string;
  role: string;
  tier: ShortlistEntry["tier"];
  description: string;
  input_modalities: string[];
  output_modalities: string[];
  context_length: number | null;
  max_output_tokens: number | null;
  knowledge_cutoff: string | null;
  pricing: Pricing;
  capabilities: {
    tools: boolean;
    structured_outputs: boolean;
    reasoning: boolean;
    reasoning_mandatory: boolean;
    moderated: boolean;
  };
  speed: {
    /** Median tokens/sec across providers, last 30 min (from OpenRouter). null = not reported. */
    throughput_tps_median: number | null;
    throughput_tps_best: number | null;
    /** Median latency across providers as reported by OpenRouter (time to first token). */
    latency_median: number | null;
    uptime_1d_best: number | null;
    provider_count: number;
    providers: ProviderStat[];
  };
  strengths: string[];
  weaknesses: string[];
}

export interface CompactModel {
  id: string;
  name: string;
  input_modalities: string[];
  output_modalities: string[];
  context_length: number | null;
  input_per_mtok: number | null;
  output_per_mtok: number | null;
  tools: boolean;
  reasoning: boolean;
  created: number;
}

export interface Catalog {
  updated_at: string;
  default_model: string;
  total_models: number;
  shortlist: ModelInfo[];
  all: CompactModel[];
}

// ---------- helpers ----------
const perMtok = (v: unknown): number | null => {
  const n = typeof v === "string" ? parseFloat(v) : typeof v === "number" ? v : NaN;
  if (!Number.isFinite(n) || n < 0) return null; // -1 means dynamic pricing
  return Math.round(n * 1e6 * 10000) / 10000;
};
const rawNum = (v: unknown): number | null => {
  const n = typeof v === "string" ? parseFloat(v) : typeof v === "number" ? v : NaN;
  return Number.isFinite(n) && n >= 0 ? n : null;
};
/** Stats may be a number or a percentile object ({p50: ...}); normalise to a number. */
const statNum = (v: unknown): number | null => {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    for (const k of ["p50", "median", "avg", "mean"]) if (typeof o[k] === "number") return o[k] as number;
  }
  return null;
};
const median = (xs: number[]): number | null => {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};
const round = (n: number | null, d = 1) => (n == null ? null : Math.round(n * 10 ** d) / 10 ** d);

function toPricing(p: OrPricing | undefined): Pricing {
  const other: Record<string, number> = {};
  for (const [k, v] of Object.entries(p ?? {})) {
    if (["prompt", "completion", "input_cache_read", "discount"].includes(k)) continue;
    const n = rawNum(v);
    if (n != null && n > 0) other[k] = n;
  }
  return {
    input_per_mtok: perMtok(p?.prompt),
    output_per_mtok: perMtok(p?.completion),
    cache_read_per_mtok: perMtok(p?.input_cache_read),
    other,
  };
}

function orHeaders(env: Env): HeadersInit {
  // Authenticated requests return live throughput/latency stats; anonymous ones return null.
  return env.OPENROUTER_API_KEY ? { Authorization: `Bearer ${env.OPENROUTER_API_KEY}` } : {};
}

async function fetchJson<T>(url: string, env: Env): Promise<T | null> {
  try {
    const res = await fetch(url, { headers: orHeaders(env), signal: AbortSignal.timeout(10_000) });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

// ---------- build ----------
export async function buildCatalog(env: Env): Promise<Catalog> {
  const list = await fetchJson<{ data: OrModel[] }>(`${OR_BASE}/models`, env);
  if (!list?.data?.length) throw new Error("OpenRouter model list unavailable");
  const byId = new Map(list.data.map((m) => [m.id, m]));

  const config = await loadConfig(env);
  const entries = config.models.filter((e) => byId.has(e.id));
  const endpointResults = await Promise.all(
    entries.map((e) =>
      fetchJson<{ data: { endpoints: OrEndpoint[] } }>(`${OR_BASE}/models/${e.id}/endpoints`, env),
    ),
  );

  const shortlist = entries.map((e, i) => toModelInfo(e, byId.get(e.id)!, endpointResults[i]?.data?.endpoints ?? []));
  deriveStrengths(shortlist);

  const all: CompactModel[] = list.data.map((m) => {
    const p = toPricing(m.pricing);
    const params = m.supported_parameters ?? [];
    return {
      id: m.id,
      name: m.name,
      input_modalities: m.architecture?.input_modalities ?? [],
      output_modalities: m.architecture?.output_modalities ?? [],
      context_length: m.context_length ?? null,
      input_per_mtok: p.input_per_mtok,
      output_per_mtok: p.output_per_mtok,
      tools: params.includes("tools"),
      reasoning: params.includes("reasoning") || !!m.reasoning,
      created: m.created,
    };
  });

  const default_model = shortlist.some((m) => m.id === config.default_model) ? config.default_model : (shortlist[0]?.id ?? "");
  return { updated_at: new Date().toISOString(), total_models: all.length, default_model, shortlist, all };
}

function toModelInfo(entry: ShortlistEntry, m: OrModel, endpoints: OrEndpoint[]): ModelInfo {
  const params = m.supported_parameters ?? [];
  const providers: ProviderStat[] = endpoints.map((ep) => {
    const p = toPricing(ep.pricing);
    return {
      provider: ep.provider_name,
      throughput_tps: round(statNum(ep.throughput_last_30m)),
      latency: round(statNum(ep.latency_last_30m), 3),
      uptime_1d: round(statNum(ep.uptime_last_1d)),
      quantization: ep.quantization && ep.quantization !== "unknown" ? ep.quantization : null,
      input_per_mtok: p.input_per_mtok,
      output_per_mtok: p.output_per_mtok,
    };
  });
  const tps = providers.map((p) => p.throughput_tps).filter((x): x is number => x != null);
  const lat = providers.map((p) => p.latency).filter((x): x is number => x != null);
  const up = providers.map((p) => p.uptime_1d).filter((x): x is number => x != null);

  return {
    id: m.id,
    name: m.name,
    role: entry.role,
    tier: entry.tier,
    description: (m.description ?? "").slice(0, 800),
    input_modalities: m.architecture?.input_modalities ?? [],
    output_modalities: m.architecture?.output_modalities ?? [],
    context_length: m.context_length ?? null,
    max_output_tokens: m.top_provider?.max_completion_tokens ?? null,
    knowledge_cutoff: m.knowledge_cutoff ?? null,
    pricing: toPricing(m.pricing),
    capabilities: {
      tools: params.includes("tools"),
      structured_outputs: params.includes("structured_outputs") || params.includes("response_format"),
      reasoning: params.includes("reasoning") || !!m.reasoning,
      reasoning_mandatory: !!m.reasoning?.mandatory,
      moderated: !!m.top_provider?.is_moderated,
    },
    speed: {
      throughput_tps_median: round(median(tps)),
      throughput_tps_best: tps.length ? Math.max(...tps) : null,
      latency_median: round(median(lat), 3),
      uptime_1d_best: up.length ? Math.max(...up) : null,
      provider_count: providers.length,
      providers,
    },
    strengths: [...(entry.notes?.strengths ?? [])],
    weaknesses: [...(entry.notes?.weaknesses ?? [])],
  };
}

/** Data-driven strengths/weaknesses, relative to the rest of the shortlist. */
function deriveStrengths(models: ModelInfo[]) {
  const blended = (m: ModelInfo) =>
    m.pricing.input_per_mtok == null || m.pricing.output_per_mtok == null
      ? null
      : (3 * m.pricing.input_per_mtok + m.pricing.output_per_mtok) / 4; // 3:1 input:output mix
  const prices = models.map(blended).filter((x): x is number => x != null).sort((a, b) => a - b);
  const speeds = models.map((m) => m.speed.throughput_tps_median).filter((x): x is number => x != null).sort((a, b) => a - b);
  const q = (xs: number[], f: number) => xs[Math.min(xs.length - 1, Math.floor(xs.length * f))];

  for (const m of models) {
    const s = m.strengths, w = m.weaknesses;
    const price = blended(m);
    if (price === 0) s.push("Free to use");
    else if (price != null && prices.length >= 3) {
      if (price <= q(prices, 0.33)) s.push("Low cost");
      if (price >= q(prices, 0.75)) w.push("Expensive");
    }
    const tps = m.speed.throughput_tps_median;
    if (tps != null && speeds.length >= 3) {
      if (tps >= q(speeds, 0.67)) s.push(`Fast (~${Math.round(tps)} tok/s)`);
      if (tps <= q(speeds, 0.25)) w.push(`Slower (~${Math.round(tps)} tok/s)`);
    }
    const ctx = m.context_length ?? 0;
    if (ctx >= 500_000) s.push(`Very long context (${Math.round(ctx / 1000)}k)`);
    else if (ctx && ctx < 64_000) w.push(`Short context (${Math.round(ctx / 1000)}k)`);
    if (m.capabilities.tools) s.push("Tool / function calling");
    else if (m.output_modalities.includes("text")) w.push("No tool calling");
    if (m.capabilities.structured_outputs) s.push("Structured JSON output");
    if (m.capabilities.reasoning) s.push("Reasoning mode");
    if (m.capabilities.reasoning_mandatory) w.push("Always reasons (adds latency and output tokens)");
    const rich = m.input_modalities.filter((x) => x !== "text");
    if (rich.length) s.push(`Accepts ${rich.join(", ")} input`);
    const outs = m.output_modalities.filter((x) => x !== "text");
    if (outs.length) s.push(`Generates ${outs.join(", ")}`);
    if (m.tier === "free") w.push("Free tier: strict upstream rate limits, may log prompts");
    if (m.capabilities.moderated) w.push("Provider-side moderation");
    if (m.speed.provider_count === 1) w.push("Single provider (no failover)");
    if (m.pricing.input_per_mtok == null) w.push("Dynamic pricing (depends on routed model)");
  }
}

// ---------- cache ----------
let memo: { at: number; catalog: Catalog } | null = null;

export async function refreshCatalog(env: Env): Promise<Catalog> {
  const catalog = await buildCatalog(env);
  await env.KV.put(CATALOG_KEY, JSON.stringify(catalog), { expirationTtl: CATALOG_TTL_SECONDS });
  memo = { at: Date.now(), catalog };
  return catalog;
}

export async function getCatalog(env: Env, ctx?: WaitUntil): Promise<Catalog> {
  if (memo && Date.now() - memo.at < 60_000) return memo.catalog;
  let catalog = await env.KV.get<Catalog>(CATALOG_KEY, "json");
  if (!catalog || !("default_model" in catalog)) {
    catalog = await buildCatalog(env);
    const c = catalog;
    const write = env.KV.put(CATALOG_KEY, JSON.stringify(c), { expirationTtl: CATALOG_TTL_SECONDS });
    ctx ? ctx.waitUntil(write) : await write;
  }
  memo = { at: Date.now(), catalog };
  return catalog;
}

// ---------- query helpers (shared by REST + MCP) ----------
export interface ModelFilter {
  input_modality?: string;
  output_modality?: string;
  tier?: string;
  min_context?: number;
  max_input_price?: number;
  max_output_price?: number;
  require_tools?: boolean;
  sort?: "price" | "speed" | "context" | "newest" | "none";
  limit?: number;
}

const blendedPrice = (m: ModelInfo) =>
  m.pricing.input_per_mtok == null || m.pricing.output_per_mtok == null
    ? Infinity
    : (3 * m.pricing.input_per_mtok + m.pricing.output_per_mtok) / 4;

export function filterShortlist(models: ModelInfo[], f: ModelFilter): ModelInfo[] {
  let out = models.filter((m) => {
    if (f.input_modality && !m.input_modalities.includes(f.input_modality)) return false;
    if (f.output_modality && !m.output_modalities.includes(f.output_modality)) return false;
    if (f.tier && m.tier !== f.tier) return false;
    if (f.min_context && (m.context_length ?? 0) < f.min_context) return false;
    if (f.max_input_price != null && (m.pricing.input_per_mtok ?? Infinity) > f.max_input_price) return false;
    if (f.max_output_price != null && (m.pricing.output_per_mtok ?? Infinity) > f.max_output_price) return false;
    if (f.require_tools && !m.capabilities.tools) return false;
    return true;
  });
  if (f.sort === "price") out.sort((a, b) => blendedPrice(a) - blendedPrice(b));
  if (f.sort === "speed") out.sort((a, b) => (b.speed.throughput_tps_median ?? -1) - (a.speed.throughput_tps_median ?? -1));
  if (f.sort === "context") out.sort((a, b) => (b.context_length ?? 0) - (a.context_length ?? 0));
  if (f.limit) out = out.slice(0, f.limit);
  return out;
}

export function searchAll(all: CompactModel[], q: string, f: ModelFilter): CompactModel[] {
  const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
  let out = all.filter((m) => {
    const hay = `${m.id} ${m.name}`.toLowerCase();
    if (terms.some((t) => !hay.includes(t))) return false;
    if (f.input_modality && !m.input_modalities.includes(f.input_modality)) return false;
    if (f.output_modality && !m.output_modalities.includes(f.output_modality)) return false;
    if (f.min_context && (m.context_length ?? 0) < f.min_context) return false;
    if (f.max_input_price != null && (m.input_per_mtok ?? Infinity) > f.max_input_price) return false;
    if (f.max_output_price != null && (m.output_per_mtok ?? Infinity) > f.max_output_price) return false;
    if (f.require_tools && !m.tools) return false;
    return true;
  });
  if (f.sort === "price")
    out.sort((a, b) => (a.input_per_mtok ?? Infinity) + (a.output_per_mtok ?? Infinity) - ((b.input_per_mtok ?? Infinity) + (b.output_per_mtok ?? Infinity)));
  if (f.sort === "context") out.sort((a, b) => (b.context_length ?? 0) - (a.context_length ?? 0));
  if (f.sort === "newest") out.sort((a, b) => b.created - a.created);
  return out.slice(0, Math.min(f.limit ?? 25, 100));
}

export interface RecommendInput {
  input_modalities?: string[];
  output_modalities?: string[];
  min_context?: number;
  max_blended_price_per_mtok?: number;
  require_tools?: boolean;
  priority?: "cheapest" | "fastest" | "most_capable" | "balanced";
  limit?: number;
}

const TIER_RANK: Record<string, number> = { frontier: 4, balanced: 3, budget: 2, media: 2, free: 1, router: 0 };

export function recommend(models: ModelInfo[], r: RecommendInput) {
  const candidates = models.filter((m) => {
    if (m.tier === "router") return false;
    if (r.input_modalities?.some((x) => !m.input_modalities.includes(x))) return false;
    if (r.output_modalities?.some((x) => !m.output_modalities.includes(x))) return false;
    if (r.min_context && (m.context_length ?? 0) < r.min_context) return false;
    if (r.require_tools && !m.capabilities.tools) return false;
    if (r.max_blended_price_per_mtok != null && blendedPrice(m) > r.max_blended_price_per_mtok) return false;
    return true;
  });
  const prices = candidates.map(blendedPrice).filter(Number.isFinite);
  const maxP = Math.max(1e-9, ...prices);
  const maxS = Math.max(1, ...candidates.map((m) => m.speed.throughput_tps_median ?? 0));
  const score = (m: ModelInfo) => {
    const cheap = Number.isFinite(blendedPrice(m)) ? 1 - blendedPrice(m) / maxP : 0;
    const fast = (m.speed.throughput_tps_median ?? maxS / 2) / maxS; // unknown speed = neutral
    const cap = (TIER_RANK[m.tier] ?? 0) / 4;
    switch (r.priority ?? "balanced") {
      case "cheapest": return cheap * 0.8 + cap * 0.2;
      case "fastest": return fast * 0.8 + cap * 0.2;
      case "most_capable": return cap * 0.8 + fast * 0.1 + cheap * 0.1;
      default: return cap * 0.4 + cheap * 0.3 + fast * 0.3;
    }
  };
  return candidates
    .map((m) => ({ model: m, score: Math.round(score(m) * 1000) / 1000 }))
    .sort((a, b) => b.score - a.score)
    .slice(0, Math.min(r.limit ?? 5, 20))
    .map(({ model, score }) => ({
      id: model.id,
      name: model.name,
      score,
      role: model.role,
      tier: model.tier,
      input_per_mtok: model.pricing.input_per_mtok,
      output_per_mtok: model.pricing.output_per_mtok,
      throughput_tps_median: model.speed.throughput_tps_median,
      context_length: model.context_length,
      strengths: model.strengths,
      weaknesses: model.weaknesses,
    }));
}
