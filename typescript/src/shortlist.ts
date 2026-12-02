/**
 * Curated shortlist. `role` is our editorial positioning for routing;
 * everything numeric (price, context, modalities, speed) is pulled live
 * from OpenRouter. `notes` are optional hand-written strengths/weaknesses
 * you can extend — they're merged with the data-derived ones.
 */
export interface ShortlistEntry {
  id: string;
  role: string;
  tier: "frontier" | "balanced" | "budget" | "free" | "media" | "router";
  notes?: { strengths?: string[]; weaknesses?: string[] };
}

export const SHORTLIST: ShortlistEntry[] = [
  // Frontier
  { id: "anthropic/claude-opus-5.5", role: "Hardest reasoning, agentic coding, long tasks", tier: "frontier" },
  { id: "anthropic/claude-fable-5.2", role: "Top-end Anthropic model for the most demanding work", tier: "frontier" },
  { id: "openai/gpt-6.2-astra", role: "OpenAI flagship for complex reasoning", tier: "frontier" },
  { id: "google/gemini-4-carbon", role: "Google flagship, native audio/video/file input", tier: "frontier" },
  { id: "x-ai/grok-4.7", role: "xAI flagship", tier: "frontier" },
  // Balanced
  { id: "anthropic/claude-sonnet-5.5", role: "Default workhorse for coding and tool use", tier: "balanced" },
  { id: "openai/gpt-6.2-sol", role: "Balanced OpenAI model", tier: "balanced" },
  { id: "google/gemini-4-hydrogen", role: "Balanced multimodal, very long context", tier: "balanced" },
  { id: "qwen/qwen4-max", role: "Strong open-weight-family generalist", tier: "balanced" },
  { id: "moonshotai/kimi-k3.1-pro", role: "Long-context agentic work", tier: "balanced" },
  { id: "z-ai/glm-5.4", role: "1M context, vision + video input, reasoning", tier: "balanced" },
  { id: "deepseek/deepseek-v4-pro", role: "High capability at low cost", tier: "balanced" },
  { id: "mistralai/mistral-large-4-0", role: "EU provider, vision input", tier: "balanced" },
  // Budget / fast
  { id: "anthropic/claude-haiku-5.5", role: "Fast, cheap, good at tool calls", tier: "budget" },
  { id: "openai/gpt-6.1-terra", role: "Cheap OpenAI generalist", tier: "budget" },
  { id: "google/gemini-4-neon", role: "Fast Google multimodal", tier: "budget" },
  { id: "deepseek/deepseek-v4.1-flash", role: "Ultra-cheap bulk text", tier: "budget" },
  { id: "minimax/minimax-m3", role: "Cheap long-context model", tier: "budget" },
  // Free
  { id: "nvidia/nemotron-3.5-super-vl:free", role: "Free vision-language model (rate-limited upstream)", tier: "free" },
  // Media generation
  { id: "google/gemini-nano-banana-2.1", role: "Image generation and editing", tier: "media" },
  { id: "openai/gpt-5.4-image-2", role: "Image generation", tier: "media" },
  { id: "google/gemini-omni-1.2-flash", role: "Video generation", tier: "media" },
  { id: "openai/gpt-audio", role: "Speech in / speech out", tier: "media" },
  // Router
  { id: "openrouter/auto", role: "Let OpenRouter pick the model per request", tier: "router" },
];

export function resolveShortlist(override: string | undefined): ShortlistEntry[] {
  const ids = (override ?? "").split(",").map((s) => s.trim()).filter(Boolean);
  if (ids.length === 0) return SHORTLIST;
  const known = new Map(SHORTLIST.map((e) => [e.id, e]));
  return ids.map((id) => known.get(id) ?? { id, role: "Custom shortlist entry", tier: "balanced" as const });
}

// ---------- runtime config (editable from the admin UI, stored in KV) ----------
export const MAX_SHORTLIST = 40; // Workers free plan: 50 subrequests per invocation
const CONFIG_KEY = "shortlist-config:v1";

export interface ShortlistConfig {
  models: ShortlistEntry[];
  /** Model used by the `delegate` tool when the caller doesn't pick one. */
  default_model: string;
  updated_at?: string;
}

export const DEFAULT_CONFIG: ShortlistConfig = {
  models: SHORTLIST,
  default_model: "deepseek/deepseek-v4.1-flash",
};

export async function loadConfig(env: Env): Promise<ShortlistConfig> {
  const stored = await env.KV.get<ShortlistConfig>(CONFIG_KEY, "json");
  if (stored?.models?.length) return stored;
  const override = resolveShortlist(env.SHORTLIST);
  return { ...DEFAULT_CONFIG, models: override };
}

export async function saveConfig(env: Env, cfg: ShortlistConfig): Promise<void> {
  await env.KV.put(CONFIG_KEY, JSON.stringify({ ...cfg, updated_at: new Date().toISOString() }));
}
