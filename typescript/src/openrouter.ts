import { getCatalog } from "./catalog";

export class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export interface ChatBody {
  model: string;
  messages: unknown[];
  max_tokens?: number;
  max_completion_tokens?: number;
  stream?: boolean;
  [k: string]: unknown;
}

// Fields callers may not set: they control billing/routing on our account.
const BLOCKED_FIELDS = ["user", "provider", "transforms", "usage", "plugins", "session_id"];

export async function assertModelAllowed(env: Env, model: string, ctx?: WaitUntil) {
  if (env.ALLOW_ALL_MODELS === "true") return;
  const catalog = await getCatalog(env, ctx);
  if (!catalog.shortlist.some((m) => m.id === model)) {
    throw new HttpError(403, `Model '${model}' is not in the shortlist. Call list_models / GET /v1/models.`);
  }
}

export function sanitizeChatBody(env: Env, raw: unknown, keyHash: string): ChatBody {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new HttpError(400, "Body must be a JSON object");
  const body = { ...(raw as Record<string, unknown>) };
  if (typeof body.model !== "string" || !/^[\w.~:\/-]{1,128}$/.test(body.model)) throw new HttpError(400, "Invalid 'model'");
  if (!Array.isArray(body.messages) || body.messages.length === 0 || body.messages.length > 500)
    throw new HttpError(400, "'messages' must be a non-empty array (max 500)");
  for (const f of BLOCKED_FIELDS) delete body[f];

  const cap = Math.max(1, parseInt(env.MAX_TOKENS_CAP || "4096", 10));
  const requested = Number(body.max_completion_tokens ?? body.max_tokens ?? cap);
  body.max_tokens = Math.min(Number.isFinite(requested) && requested > 0 ? requested : cap, cap);
  delete body.max_completion_tokens;
  // Lets OpenRouter attribute abuse to a key without exposing it.
  body.user = `key_${keyHash.slice(0, 16)}`;
  return body as ChatBody;
}

export async function callOpenRouter(env: Env, body: ChatBody, signal?: AbortSignal): Promise<Response> {
  if (!env.OPENROUTER_API_KEY) throw new HttpError(500, "Server is missing OPENROUTER_API_KEY");
  return fetch("https://openrouter.ai/api/v1/chat/completions", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.OPENROUTER_API_KEY}`,
      "Content-Type": "application/json",
      "X-Title": "openrouter-model-router",
    },
    body: JSON.stringify(body),
    signal: signal ?? AbortSignal.timeout(120_000),
  });
}

/** Map an upstream error to a safe client-facing error (never echo our credentials or internals). */
export async function upstreamError(res: Response): Promise<HttpError> {
  let msg = `Upstream error (${res.status})`;
  try {
    const j = (await res.json()) as { error?: { message?: string } };
    if (j?.error?.message) msg = j.error.message.slice(0, 500);
  } catch {}
  const status = res.status === 401 || res.status === 403 ? 502 : res.status; // our key problem != caller's
  return new HttpError(status, msg);
}
