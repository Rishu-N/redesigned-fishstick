# 04 — Per-request training data and weekly/monthly budgets

**Today the server logs only aggregates.** `db.usage` is keyed by `(kid, day)` with requests, tokens and USD. There is no per-call row. Failed upstream calls are never recorded, because `complete()` raises before `record_cost`. Streams keep only the final `usage` chunk, so `finish_reason` and latency are lost. The only budget is a daily per-key cap (`PER_KEY_DAILY_USD`). The design below adds one feature-only table, a budget layer and an export path, and stays within the no-prompt-logging policy by default.

## 1. Schema: `request_log` (one row per upstream call)

```sql
CREATE TABLE IF NOT EXISTS request_log (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  at_ms           INTEGER NOT NULL,          -- UTC epoch ms, request start
  kid             TEXT NOT NULL,             -- public key id (already non-secret)
  model_id        TEXT NOT NULL,             -- requested model
  served_model    TEXT,                      -- data["model"] (may differ for routers)
  endpoint        TEXT NOT NULL CHECK (endpoint IN ('delegate','chat','rest','rest_stream')),
  -- request features
  input_chars     INTEGER NOT NULL,          -- text chars only (not the +1000 media weight)
  est_input_tokens INTEGER NOT NULL,         -- chars/4 now; tokenizer-based later
  message_count   INTEGER NOT NULL,
  system_chars    INTEGER NOT NULL,
  last_user_chars INTEGER NOT NULL,
  image_parts     INTEGER NOT NULL DEFAULT 0,
  file_parts      INTEGER NOT NULL DEFAULT 0,
  audio_parts     INTEGER NOT NULL DEFAULT 0,
  max_tokens_req  INTEGER,                   -- NULL = caller omitted
  max_tokens_cap  INTEGER NOT NULL,          -- value actually sent
  temperature     REAL,
  reasoning_effort TEXT,                     -- low/medium/high/NULL
  json_mode       INTEGER NOT NULL DEFAULT 0,
  tools_count     INTEGER NOT NULL DEFAULT 0,
  task_category   TEXT NOT NULL,             -- see section 3
  category_source TEXT NOT NULL,             -- 'caller' | 'heuristic'
  -- outcome labels
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  reasoning_tokens  INTEGER,
  cached_tokens     INTEGER,
  cost_usd          REAL,
  cost_is_estimate  INTEGER NOT NULL DEFAULT 0,  -- 1 when fallback estimate was used
  finish_reason     TEXT,                        -- stop/length/tool_calls/content_filter/error
  latency_ms        INTEGER,                     -- total
  ttft_ms           INTEGER,                     -- streams only
  provider          TEXT,                        -- OpenRouter provider name if returned
  status            INTEGER NOT NULL,            -- 200 or the mapped ProxyError status
  error_code        TEXT,                        -- 'timeout','upstream_429',... (no upstream text)
  -- model metadata snapshot
  price_in_mtok     REAL,
  price_out_mtok    REAL,
  price_cache_mtok  REAL,
  model_tier        TEXT,
  catalog_version   TEXT,                        -- catalog.updated_at
  -- privacy extras (section 2)
  prompt_hmac       TEXT,
  raw_prompt_enc    TEXT                         -- NULL unless the key has opted in
);
CREATE INDEX IF NOT EXISTS rl_at        ON request_log(at_ms);
CREATE INDEX IF NOT EXISTS rl_kid_at    ON request_log(kid, at_ms);
CREATE INDEX IF NOT EXISTS rl_model_at  ON request_log(model_id, at_ms);
```

Why it looks like this:
- **Errors and truncations are rows too.** `status != 200`, or `finish_reason='length'`, means the label is right-censored. The trainer must handle those rows separately, either by dropping them or by fitting a censored model, so they cannot be thrown away at logging time.
- **Prices are snapshotted on each row.** OpenRouter prices change over time. Without the snapshot the trainer cannot separate token prediction from cost prediction, and cost should be computed as tokens × prices.
- **Writes and cost.** Insert in `record_cost` and in the error paths, through the existing `_exec` lock. Keep the existing `usage` table as the fast budget aggregate.
- **Retention.** Feature and label rows are kept for 13 months, which gives year-over-year monthly reports. A daily job deletes older rows, then runs `PRAGMA incremental_vacuum`. `raw_prompt_enc` is set to NULL after 30 days, and `prompt_hmac` after 90 days.

## 2. Privacy

| Data | Storage | Reason |
|---|---|---|
| Counts, lengths, params, token/cost labels, model, kid, timestamps | Plaintext | No content. Needed for SQL aggregation and indexing. |
| `task_category` | Plaintext | A coarse 10-value enum. |
| Duplicate-detection key | `HMAC-SHA256(k_dedup, normalize(prompt))`, with `k_dedup = HKDF(master, "prompt-dedup/v1")` | Stable, so equal prompts collide, but not reversible without the key. A stolen DB copy alone cannot be dictionary-attacked. Truncate to 16 bytes. |
| Raw prompt and output | Off by default. With a per-key opt-in (`api_keys.research_optin`, set by an admin action and audited), stored as AES-GCM via the existing `Crypto.encrypt(aad=f"{kid}:{id}")` | The AAD binds each ciphertext to its row, so it cannot be moved to another row. Retained for 30 days only. |
| Embeddings | Do not store | Embeddings are approximately invertible. Inversion attacks such as Vec2Text recover much of the original text from sentence embeddings. A plaintext embedding is effectively a plaintext prompt. If semantic features are ever needed, store a few low-dimensional derived numbers (e.g. 8 PCA components, rounded), or compute them at training time from opted-in encrypted prompts. |

`normalize()`: apply NFKC, lowercase, collapse whitespace, then hash the system prompt and the user content together. Use the HMAC only for de-duplication and to stop near-identical repeated requests from leaking across the train/test split. Never expose it through the API.

**Export** (an admin-only CLI, `python -m app.export --format parquet --since ...`):
- Uses an explicit column allowlist. `prompt_hmac` and `raw_prompt_enc` are never exported. The `research` profile decrypts opted-in prompts into a separate file that must be requested deliberately.
- Replaces `kid` with `HMAC(k_export_salt, kid)`, using a fresh salt per export, so exported files cannot be joined back to key ids.
- Rounds `at_ms` to the hour.
- Writes Parquet via pyarrow (CSV as a fallback) with mode 0600, and records an `audit` row with the row count and column list.
- Never includes `name_enc`, MACs, or any setting values.

## 3. Cheap task-category labels

Use these categories: `summarize, extract, classify, translate, rewrite, code_gen, code_review, qa, creative, other`.

- **Heuristic labelling (no LLM call).** Lowercase the first 500 characters of the task or last user message and apply an ordered regex list:
  - `summari[sz]e|tl;dr|key points` → summarize
  - `extract|parse|fields|to json` → extract
  - `classify|categori|label|sentiment` → classify
  - `translat|into (french|spanish|...)` → translate
  - `rewrite|rephrase|reformat|proofread` → rewrite
  - `write (a|the) (function|test|script)|implement|```` → code_gen
  - `review|bug|refactor` with a code fence present → code_review
  - `story|poem|slogan` → creative
  - a trailing `?` with no other match → qa
  - otherwise → other

  Only the label is stored, never the matched text.
- **Caller-supplied labels.** Add an optional `task_type: Literal[...] | None` parameter to `delegate`, and to `chat` as well. Claude already knows the task type, so these labels are free and usually more accurate. Store them with `category_source='caller'`. Always compute the heuristic label too: rows where both labels exist measure heuristic accuracy, and the heuristic remains the only label source for REST traffic. Keep the enum small and closed, because free text would become a channel for leaking content.

## 4. Weekly and monthly budgets

- **Window type: calendar windows in UTC.** Weeks run from ISO Monday 00:00 UTC; months run from the 1st at 00:00 UTC. They match how reports and invoices are read, and they let `SUM(usd) FROM usage WHERE day BETWEEN ...` be served by the primary key. Keep the existing daily cap as the rolling-burst guard. Rolling 7-day figures suit display, not hard limits.
- **Config.** Store budgets in `app_config['budgets']` as `{global: {weekly, monthly}, keys: {kid: {weekly, monthly}}}`. Add env defaults `PER_KEY_WEEKLY_USD`, `PER_KEY_MONTHLY_USD` and `GLOBAL_MONTHLY_USD`. A null value means unlimited.
- **Enforcement.** Extend `check_budget` to check `spent + estimate` against the day, week and month windows, for both the key and the global total. Return 429 naming the window that would be exceeded. Hard-blocking applies only at 100%.
- **Warnings.** Thresholds are 50%, 80% and 100%. The first crossing of each threshold in each window writes one `audit` row (`budget_threshold`, `{scope, window, pct}`). Deduplicate with an `app_config['budget_alerts']` entry keyed by `scope:window_start:pct`.
- **MCP tool.** Add a `get_budget` tool (READ_ONLY) returning a `BudgetStatus` model like `{key: {daily|weekly|monthly: {spent_usd, limit_usd, pct, window_start, window_end, level: ok|notice|warn|exceeded}}, global: {...pct only}}`. Also attach a short `budget_note` field to `ModelOutput` whenever any level is ≥ warn, so Claude sees text like "82% of weekly budget spent" without making an extra call.
- **REST.** Extend `GET /v1/usage` with the same structure, and add an `X-Budget-Remaining-Month` response header on completions. Admins get `GET /admin/budgets` with per-key rows.
- Keys never see other keys' spend. They see the global budget as a percentage only.

## 5. When training is worthwhile

**Baseline to beat.** Predict output tokens with the per-`(model_id, task_category)` historical median, falling back to the per-model median. Predict cost as `prompt_tokens × price_in + predicted_out × price_out`. Measure error as MAE on log(completion_tokens) and as relative cost error, using a time-based split (train on earlier weeks, test on the latest week).

**Minimum data before trying a model:**
- At least 200 successful rows per (model, category) cell, so the medians are stable.
- At least 5–10k rows overall, covering at least 5 models and at least 4 weeks (to capture drift and weekly usage patterns), before fitting a gradient-boosted model (LightGBM, quantile objective at p50/p90) on the features above.
- The model is worth shipping only if it cuts log-MAE by at least 15% against the median baseline on the held-out latest week.

Until then, use the medians to replace `estimate_cost`'s worst-case `max_tokens` assumption. Keep the worst-case estimate as a fallback for cells with fewer than 30 rows.
