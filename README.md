# OpenRouter Model Router

An MCP server (with a matching REST API) that lets **Claude hand light work to cheaper OpenRouter models**, cutting what you spend on tokens. It picks the cheapest model that is good enough for each task, enforces budgets, and reports how much you saved compared with Claude Sonnet.

- **For Claude (MCP):**
  - `delegate` (auto-routes to a cheap capable model), `chat`
  - `run_agents`: up to 3 sub-agents in parallel, each looping until its task is done. They can ask Claude for web searches
  - `run_model` (images, speech, decisions, reranking) and `transcribe_audio`
  - `route_request`, `estimate_cost`, `get_budget`
  - model catalog tools: `list_models`, `get_model`, `search_all_models`, `recommend_model`
  - admin-only model management
- **Admin site:** choose models and providers, manage API keys, see spend, and try any model in the playground.
- **Live model data** from OpenRouter: prices, modalities, context length, tokens/sec, strengths and weaknesses.
- **Spend control:**
  - daily, weekly and monthly budgets per key and globally
  - a per-request cost cap
  - savings tracking against a reference model
- **Small:** about 95 MB of memory, one machine, and a monthly data limit that keeps Fly inside its free $5.
- **Security:**
  - API keys stored as HMAC hashes, with sensitive fields encrypted (AES-GCM)
  - no secrets or prompts in logs
  - 1 failed auth attempt per 5 s per IP
  - only allowed request fields are forwarded to OpenRouter
  - the admin UI is reachable only from a private network
  - details in [python/README.md](python/README.md#security-design)

## Layout (this branch)

| Path | What |
|---|---|
| [`python/`](python/) | The server: FastAPI + MCP SDK + SQLite. [Setup, config, API](python/README.md) |
| [`skills/model-router/`](skills/model-router/) | Claude skill that teaches when and how to use the router. Share `skills/model-router.skill` |
| [`deploy/fly/`](deploy/fly/) | Hosting on Fly.io, about $3.85 a month, inside the $5 free monthly usage. [Guide](deploy/fly/README.md) |

## Quick start

```bash
cd python && ./run.sh                       # local: http://127.0.0.1:8000/admin
# or deploy 24/7:
deploy/fly/deploy.sh
```

Then create an API key in the admin UI and connect Claude Code:

```bash
claude mcp add --transport http --scope user openrouter <server-url>/mcp --header "Authorization: Bearer ork_..."
```

## Other branches

| Branch | What |
|---|---|
| `experiment/cost-prediction` | Research and tools for predicting output tokens and cost per request (dataset export, baseline P50/P90 tables) |
| `experiment/model-routing` | Research on choosing the best model per task, the routing roadmap, and an LLM-as-judge pipeline that generates evaluation data |
| `typescript-worker` | The first version as a Cloudflare Worker (TypeScript, KV and Durable Objects). Does not have the newer budget, routing and admin features |
| `oracle-deploy` | Setup for an Oracle Cloud Always Free VM with a Cloudflare Tunnel |
