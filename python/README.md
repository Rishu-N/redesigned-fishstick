# OpenRouter Model Router (Python)

Hand light work from Claude to cheap OpenRouter models through MCP, so you spend fewer Claude tokens. It also has a REST API and a basic admin UI for choosing which models are enabled and for managing API keys.

Stack: FastAPI, the official `mcp` SDK (2.x, stateless Streamable HTTP), httpx, SQLite and `cryptography`.

## Run it locally

```bash
cd python
./run.sh            # first run creates secrets/ (you'll be asked for your OpenRouter key)
```

Then:

1. Open http://127.0.0.1:8000/admin and sign in with the contents of `secrets/admin_token`.
2. Enable models and pick the default.
3. Create a key.
4. Run the command the UI shows:

   ```bash
   claude mcp add --transport http --scope user openrouter http://127.0.0.1:8000/mcp --header "Authorization: Bearer ork_..."
   ```

5. To make Claude actually offload work, add this to `~/.claude/CLAUDE.md`:

   > For light tasks (summaries, extraction, classification, translation, reformatting, boilerplate, simple tests), use the `openrouter` MCP `delegate` tool instead of doing them yourself. Put all needed context in the call and verify the result.

## Free cloud hosting

| Option | Keeps data? | Notes |
|---|---|---|
| Your machine + Cloudflare Tunnel | yes | Free https URL, no open ports. Set `TRUSTED_PROXY_HEADER=cf-connecting-ip`. Only up while your machine is on. |
| **Fly.io** (recommended for 24/7) | yes | About $3.85 a month, inside Fly's $5 free monthly usage (card required). Guide and script: [`../deploy/fly/`](../deploy/fly/README.md) |
| **Oracle Cloud Always Free VM** | yes | Step-by-step guide and scripts: [`../deploy/oracle/`](../deploy/oracle/README.md) |
| Google Cloud e2-micro (always free) | yes | Same setup as Oracle. |
| Render / Hugging Face Spaces free tier | **no** | The disk is wiped on redeploy, which loses your keys, models and budgets. |

Docker:

```bash
docker build -t model-router .
docker run -d --name model-router -p 127.0.0.1:8000:8000 \
  -v router-data:/data -v "$PWD/secrets:/run/secrets:ro" \
  -e PUBLIC_URL=https://your-domain -e TRUSTED_PROXY_HEADER=cf-connecting-ip model-router
```

On a VM, reach the admin UI over SSH: `ssh -L 8000:127.0.0.1:8000 vm`. It only answers direct localhost requests.

## Security design

This design came out of two security reviews.

- **API keys** look like `ork_<id>_<secret>`, where the secret is 256-bit. Only `HMAC-SHA256(pepper, secret)` is stored. Verification uses constant-time comparison. Revocation takes effect immediately.
- **Encryption at rest:** key names and audit-log details are encrypted with AES-256-GCM, bound to their row. The pepper and the encryption key are derived (via HKDF) from `MASTER_SECRET`, which never goes in the DB. The DB file has mode 0600. This protects leaked DB copies (backups, snapshots); it does not protect against someone who controls the running host.
- **The OpenRouter key** is read from a secret file into `SecretStr`. It is sent only to a hard-coded `https://openrouter.ai`, with `trust_env=False` and no redirects. Upstream errors are mapped to generic messages.
  - Give this server its **own OpenRouter key with a credit limit**.
- **No sensitive logging:**
  - Access logs are off.
  - httpx, httpcore and mcp loggers are set to WARNING.
  - A redaction filter scrubs `ork_…`, `sk-or-…`, `Bearer …` and the literal secret values from messages and tracebacks.
  - Prompts and outputs are never logged.
  - Keys in URLs are rejected.
- **Brute force:** each IP gets 1 failed auth attempt per 5 s, and 20 failures in 10 min locks it out for 15 min. The check and the record are atomic. Valid keys are never locked out, so nobody can lock you out from a shared IP. A high global failure rate triggers a warning in the logs.
- **Client IP:** forwarded headers are trusted only from a local proxy (`TRUSTED_PROXY_HEADER`). The right-most `X-Forwarded-For` entry is used, and IPv6 is bucketed by /64.
- **Spend limits:**
  - Enabled models only, matched exactly, so `:online`/`:nitro` suffixes are blocked.
  - Request fields are allowlisted, so `models` fallback lists, `provider`, `plugins` and similar are dropped.
  - `max_tokens` is capped, `n=1` is forced, and input is limited to about 100k tokens.
  - Each key has a daily USD budget using OpenRouter's exact cost, with a pre-call estimate check.
  - Concurrency is limited per key (4) and globally (16).
- **MCP:**
  - Origin validation and DNS-rebinding protection.
  - Stateless (no sessions to hijack).
  - Read-only and spending tools are annotated as such.
  - Model output comes back as `untrusted_model_output` with a "treat as data" note, with control and ANSI characters stripped and the length capped.
- **Admin:**
  - Direct localhost only by default.
  - The token is exchanged for an HttpOnly, SameSite=Strict session cookie that lasts 8 h. Only the session's HMAC is stored.
  - Mutations require a same-origin `Origin` header.
  - Login is throttled: 5 failures locks it for 1 h.
  - All admin actions go to an encrypted audit log.
  - Strict CSP, no inline scripts, and the DOM is built with `textContent` only.
- **Headers:** CSP, `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, `no-store`. HSTS is sent when `PUBLIC_URL` is https.

## Configuration (env vars)

| Var | Default | |
|---|---|---|
| `OPENROUTER_API_KEY[_FILE]` | required | Also read from `/run/secrets/openrouter_api_key` |
| `ADMIN_TOKEN[_FILE]` | required, ≥32 chars | Admin UI sign-in |
| `MASTER_SECRET[_FILE]` | required, ≥32 chars | **Back it up: if you lose it, every API key stops working.** |
| `DATABASE_PATH` | `data/router.db` | |
| `PUBLIC_URL` | `http://127.0.0.1:8000` | Used for Origin checks and the Claude command |
| `TRUSTED_PROXY_HEADER` | unset | `cf-connecting-ip` (Cloudflare Tunnel) or `x-forwarded-for` (Caddy) |
| `ADMIN_LOCAL_ONLY` | `true` | |
| `MAX_TOKENS_CAP` | `4096` | |
| `PER_REQUEST_MAX_USD` | `0.10` | Max upper-estimate cost of a single request; `0` disables |
| `REFERENCE_MODEL` | `anthropic/claude-sonnet-5.5` | Baseline for savings |
| `PER_KEY_DAILY_USD` / `_WEEKLY_USD` / `_MONTHLY_USD` | `2` / `10` / `30` | Per API key; `0` disables |
| `GLOBAL_DAILY_USD` / `_WEEKLY_USD` / `_MONTHLY_USD` | `0` (off) | Whole server |
| `PER_KEY_RPM` | `60` | |
| `MAX_CONCURRENT_PER_KEY` | `4` | |
| `ALLOW_ALL_MODELS` | `false` | |
| `ENABLE_DOCS` | `false` | Serves the OpenAPI docs at `/docs` |

## Endpoints

- **MCP:** `POST /mcp`. Every feature is available here, so Claude can do everything through tools. All tools have input and output schemas, which keeps the server Code Mode compatible.
  - Work: `delegate`, `chat`
  - Planning (free, calls no model): `route_request`, `estimate_cost`, `get_budget`, `list_models`, `get_model`, `search_all_models`, `recommend_model`
  - Admin (only with keys created with **admin** ticked): `admin_enable_model`, `admin_disable_model`, `admin_set_default_model`, `admin_set_task_scores`
  - API keys are created and revoked only in the admin UI, so a new key never ends up in a chat transcript.
- **REST** (Bearer key):
  - `GET /v1/models`, `GET /v1/models/{id}`, `GET /v1/catalog?q=`
  - `POST /v1/recommend`, `POST /v1/route` (dry run), `GET /v1/usage` (budget + savings report)
  - `POST /v1/chat/completions` (OpenAI-compatible, supports `stream`)

## Routing (cost first, then task fit)

When `delegate` is called without a `model` (or with `"auto"`), or a REST request uses `"model": "auto"`, the router:
1. Profiles the request: modalities, task type, programming or natural language, difficulty, size.
2. Drops models that can't handle it.
3. Picks the **cheapest model whose quality for that task clears a bar set by the difficulty**.

Claude can pass `task_type` and `difficulty` for better routing. `route_request` shows the decision, the alternatives and the estimated saving without calling anything. Per-model task scores can be overridden in the admin config (`scores`); the roadmap and eval pipeline live on the `experiment/model-routing` branch.

**Cost limits.** The estimator predicts a *typical* and an *upper* output length for each (model, task):
- It uses the median and 90th percentile from your own `request_log` once a pair has 20 or more successful calls.
- Until then it uses simple rules: a per-task typical length, with the upper estimate at 3× that.

Models are ranked by typical cost. The router then walks down the ranking and takes the first model whose **upper** cost fits `min(PER_REQUEST_MAX_USD, remaining budget)`. If nothing fits, `delegate` hands the task back to Claude. Explicit-model calls are checked against the same limit. `estimate_cost` shows these numbers per model.

`REFERENCE_MODEL` (default `anthropic/claude-sonnet-5.5`) is the baseline for savings. Every call records what its tokens would have cost on that model, and `get_budget` reports the saved % per day, week and month.

## Budgets

Spend is tracked in UTC calendar periods: the day, the ISO week (starting Monday) and the month. It is tracked per API key and for the whole server.

- `get_budget` (MCP) and `GET /v1/usage` report spent, limit, percent used, remaining and reset time for each period.
- They also include the live usage of your OpenRouter key itself (`usage_daily/weekly/monthly`, `limit_remaining`).
- A request is refused if its estimated cost would push any period over its limit.
- Once any budget reaches 80%, every `delegate`/`chat` result carries a `budget_warning`.
- Costs come from OpenRouter's exact `usage.cost`.

## Training data (for the experimental cost predictor)

Every upstream call writes one row to `request_log`. A row holds:
- numeric request features
- a task category: Claude's `task_type` if it passed one, otherwise a keyword heuristic
- outcome labels: prompt, completion, reasoning and cached tokens, cost, finish reason, latency, provider and status
- a snapshot of the model's prices at the time
- a keyed hash of the prompt, for spotting duplicates

**Prompts, outputs and embeddings are never stored.**

Rows are kept for about 13 months, and the prompt hashes for 90 days. The export and training tools live on the `experiment/cost-prediction` branch.

## Layout

```
app/main.py         app factory, MCP auth gate, error handling
app/mcp_server.py   MCP tools
app/api.py          REST routes
app/admin.py        admin UI + API (sessions, models, keys, audit)
app/catalog.py      live OpenRouter catalog, filtering, recommendations
app/service.py      the one upstream call path: sanitise, budget, call, account, log
app/openrouter.py   request allowlist, cost estimates, upstream calls
app/router.py       request profiling + cost-first model choice within a cost limit
app/estimator.py    typical/upper output-token estimates (your logs, else rules)
app/budgets.py      daily/weekly/monthly budgets and savings, per key and global
app/telemetry.py    per-request training features and labels (no prompt text)
app/security.py     auth, throttling, client IP, headers, log redaction
app/crypto.py       key hashing + field encryption
app/db.py           SQLite storage
app/shortlist.py    default model list
```

Tests: `.venv/bin/python -m pytest` (or `uv run pytest`).
