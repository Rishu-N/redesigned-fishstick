# OpenRouter Model Router

A Cloudflare Worker that puts a curated shortlist of OpenRouter models behind:

- a **REST API** (Bearer API keys), and
- an **MCP server** (Streamable HTTP at `/mcp`), which works with Cloudflare Code Mode.

Prices, modalities, context length and **tokens/sec** come live from OpenRouter. A cron job refreshes them every 15 minutes and caches the result in KV.

## Why Cloudflare Workers (free plan)

| Need | Free-plan feature |
|---|---|
| Hosting | Workers: 100k requests/day, no cold starts |
| API key store + catalog cache | KV: 100k reads and 1k writes per day (the cron uses about 96 writes/day) |
| Exact "1 failed attempt per 5s" | Durable Objects (SQLite-backed, included on the free plan) |
| Per-key rate limit | Rate Limiting binding |
| Catalog refresh | Cron Triggers |
| Code Mode | Native: Code Mode is Cloudflare's own feature |

Limits to watch on the free plan: 10 ms CPU per request (fine, because the work is mostly waiting on I/O) and 50 subrequests per invocation. The catalog build makes 1 + N calls, where N is the shortlist size (24 now), so keep the shortlist under about 45 models.

## Deploy

```bash
npm install
npx wrangler login
npx wrangler kv namespace create KV        # paste the id into wrangler.jsonc
npx wrangler secret put OPENROUTER_API_KEY
npm run deploy
npm run create-key -- alice --remote       # prints the key ONCE; only its hash is stored
```

Local dev: `cp .dev.vars.example .dev.vars`, set the key, run `npm run create-key -- me --local`, then `npm run dev`.

## REST API

All routes need `Authorization: Bearer ork_...` (or `X-API-Key`).

| Route | Purpose |
|---|---|
| `GET /v1/models?input_modality=image&sort=price` | Shortlist with full details. Filters: `output_modality`, `tier`, `min_context`, `max_input_price`, `max_output_price`, `require_tools`, `sort=price\|speed\|context`, `limit` |
| `GET /v1/models/{id}` | One model, including per-provider throughput, latency and uptime |
| `GET /v1/catalog?q=llama&sort=newest` | Search all ~470 OpenRouter models |
| `POST /v1/recommend` | `{input_modalities, output_modalities, min_context, max_blended_price_per_mtok, require_tools, priority: cheapest\|fastest\|most_capable\|balanced}` |
| `POST /v1/chat/completions` | OpenAI-compatible proxy (supports `stream: true`) |

## MCP / Code Mode

Endpoint: `https://<your-worker>.workers.dev/mcp`, with the header `Authorization: Bearer ork_...`.

Tools: `list_models`, `get_model`, `search_all_models`, `recommend_model`, `chat`.

Every tool declares an input schema and an output schema, and returns `structuredContent`. Code Mode uses these to generate a typed TS API that the model writes code against. The server is stateless (no sessions), so it scales on Workers without Durable Objects.

## Security

- API keys are 256-bit random (`ork_` prefix). Only their **SHA-256 hash** is stored in KV, and keys are never logged.
- **Brute-force protection:** each IP gets 1 failed auth attempt per 5 s, and 20 failures in 10 min locks it out for 15 min. The cooldown is checked *before* the key is validated, so a throttled caller learns nothing about whether a key is valid.
- Per-key limit: 60 requests/min (`ratelimits` in `wrangler.jsonc`).
- `max_tokens` is capped (`MAX_TOKENS_CAP`). Models are restricted to the shortlist unless `ALLOW_ALL_MODELS=true`. Billing and routing fields (`provider`, `user`, `plugins`, and so on) are stripped from caller requests.
- Body size limits are 4 MB for chat/MCP and 16 KB for recommend. Error messages are generic, upstream 401/403 responses are masked as 502, and the OpenRouter key never leaves the Worker.
- Headers: HSTS, `nosniff`, `X-Frame-Options: DENY`, `CSP default-src 'none'`, `no-referrer`, `no-store`. CORS is off unless `ALLOWED_ORIGINS` is set.

## Customising the shortlist

Edit [src/shortlist.ts](src/shortlist.ts) (`role`, `tier`, optional hand-written `notes.strengths/weaknesses`), or set the `SHORTLIST` var to a comma-separated list of ids. Data-derived strengths and weaknesses (cost, speed, context, tools, modalities, single provider, and so on) are computed relative to the shortlist.
