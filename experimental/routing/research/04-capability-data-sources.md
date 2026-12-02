# 04 — Capability prior data sources (as of 2026-12-02)

Probed live, unauthenticated, no keys. "Verified" = fetched today; others from docs/knowledge and must be re-checked.

## 1. Source evaluation

| Source | Coverage | Freshness | Machine access (verified) | License / terms | Join to OpenRouter |
|---|---|---|---|---|---|
| **LMArena** | Proprietary + open, ~all frontier | Weekly (latest publish 2026-11-22) | HF dataset `lmarena-ai/leaderboard-dataset`, parquet per arena, `latest`/`full` splits: `https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset/resolve/main/text/latest-00000-of-00001.parquet`. Cols: `model_name, organization, rating, rating_lower/upper, vote_count, rank, category`. Text categories: overall, coding, hard_prompts, math, creative_writing, instruction_following, longer_query, multi_turn, expert, 9 languages, non_english, industry_*. Also `webdev`, `vision`, `document`, `search`, `agent*` configs. lmarena.ai HTML returns 403 to bots — use HF. | **CC-BY-4.0** | Name matching (`"Gemini 4 Carbon (High)"`) + org slug; no HF id. Effort suffixes need mapping to OR `reasoning` params. |
| **Artificial Analysis** | ~all API models, intelligence/coding/math indices + per-eval | Days after release | Legacy `/api/v2/data/llms/models` → **410 Gone** (retired 2026-11-04). Now `/api/v2/language/models/free` (fewer fields) vs Pro. **Requires free account + `x-api-key`** (https://artificialanalysis.ai/documentation). | Attribution required; Terms of Use + Data Platform Terms; redistribution needs permission. | AA model ids/slugs (stable ids recommended); creator slug ≈ OR author. Out of scope for us unless a key is approved. |
| **Epoch AI Benchmarking Hub** | Proprietary + open; own runs (GPQA-Diamond, MATH L5, OTIS-AIME, FrontierMath, SWE-bench Verified, SimpleQA) + ~70 mirrored external boards (Aider polyglot, Terminal-Bench, Cybench, HLE, LiveBench, Fiction.LiveBench, WebDev Arena, ARC-AGI, SciCode, OSWorld, GDPval…) + ECI composite | Rebuilt daily (zip dated 2026-12-02; GPQA rows from 2026-11-27) | **`https://epoch.ai/data/benchmark_data.zip`** — 92 CSVs + `model_metadata.csv`, `benchmark_metadata.csv`, `epoch_capabilities_index/eci_scores.csv`. Cols incl. `Model version, mean_score, stderr, Release date, Organization`. | **CC-BY-4.0** | `Model version` slugs (`gpt-6.2-sol_max`) → normalize + suffix = reasoning effort. Best single aggregator. |
| **OpenRouter models API** | 469 models today | Live | `https://openrouter.ai/api/v1/models` (no key): `id, canonical_slug, hugging_face_id` (179/469 set — open weights only), `name`, `description`, `context_length`, `architecture.input_modalities`, `pricing`, `supported_parameters` (`tools`, `structured_outputs`, `reasoning`). | OR ToS | Primary key. |
| **OpenRouter rankings** | Usage, not quality | Weekly | `https://openrouter.ai/rankings` HTML/RSC only; categories seen: programming, roleplay, translation, legal, finance, health, science, marketing, seo, technology, trivia, academia. No public JSON (`/api/frontend/rankings` 404). | Scraping not sanctioned | Use only as weak "popularity in category" tie-breaker. |
| **llm-stats.com (ZeroEval)** | 630 models, many benchmarks, open+closed | Same-day for releases | Undocumented JSON: `https://api.llm-stats.com/leaderboard/models`, `/leaderboard/benchmarks` (verified 200). Mostly **vendor self-reported** scores. | See https://llm-stats.com/terms; undocumented API may change | `model_id` slugs ≈ OR slug tail. Good for coverage of brand-new models (IFEval, MMMU, MGSM, BFCL, LongBench claims). |
| **SWE-bench** | Agent+model combos; Verified (180), Multilingual, Multimodal, Lite | On submission | `https://raw.githubusercontent.com/swe-bench/swe-bench.github.io/master/data/leaderboards.json` (`model_display`, `tags: Model: …`, `resolved`, `os_model`) | MIT repo | Parse `Model:` tag; scaffold confounds — take max per model or bash-only rows. Epoch's own SWE-bench Verified is cleaner (last rows 2026-06, lagging). |
| **Aider polyglot** | Broad | **Stale** (last entry 2025-10) | `.../Aider-AI/aider/main/aider/website/_data/polyglot_leaderboard.yml` | Apache-2.0 | `command` contains provider/model id. Legacy only. |
| **Terminal-Bench** | Agents+models | Active | https://www.tbench.ai/leaderboard (HTML); use Epoch `terminalbench_external.csv` | — | via Epoch |
| **LiveBench** | Was broad | Now "LiveBench 2.0" long-horizon SPA; HF `livebench/model_judgment` last modified 2025-04 | Use Epoch `live_bench_external.csv` | CC-BY-SA (historical) | via Epoch |
| **LiveCodeBench** | Mostly open + some API | Slowed | `https://livecodebench.github.io/performances_generation.json` (7 MB, per-problem) | MIT | `model_repr` names |
| **BFCL (tool calling)** | Broad | **Stale** (top = Claude Opus 4.5) | `https://gorilla.cs.berkeley.edu/data_overall.csv` (overall, live, multi-turn, irrelevance, `Organization, License`) | Apache-2.0 | Names like `Claude-Opus-4-5-20251101 (FC)` |
| **HLE** | Frontier | Active | scale.com/leaderboard/humanitys_last_exam (HTML); Epoch `hle_external.csv` | — | via Epoch |
| **Cybench / CyberSecEval** | Few models | Sporadic | Epoch `cybench_external.csv`, `exploitbench_external.csv`; CyberSecEval is a harness (PurpleLlama), no live board | — | Security prior will be sparse |
| **Fiction.LiveBench** (long ctx) | Broad | Monthly | Epoch `fictionlivebench_external.csv`; RULER/LongBench v2 = paper/self-reported (llm-stats) | — | via Epoch |
| **MMMU / vision** | Self-reported | — | llm-stats; LMArena `vision`; Epoch `video_mme_external.csv` | — | |
| **GPQA, MMLU-Pro, AIME, MGSM, Global-MMLU, IFEval** | GPQA/AIME via Epoch own runs; rest mostly self-reported | — | Epoch / llm-stats | — | |
| **HF Open LLM Leaderboard** | Open only | **Retired 2025** (space still up, frozen) | `open-llm-leaderboard/contents` dataset | — | Don't use. |

**Takeaway:** two free, CC-BY, bulk, daily-refreshable sources cover ~80% of needs: **LMArena HF parquet** (preference by category/language/vision/webdev) and **Epoch zip** (measured benchmarks + mirrored externals). llm-stats fills day-0 gaps with self-reported numbers (down-weighted).

## 2. Score schema (per OR model, 0–1)

```json
{"or_id":"z-ai/glm-5.4","as_of":"2026-12-02","family":"glm","tier":"frontier|mid|small",
 "tasks":{"coding":{"s":0.82,"conf":0.9,"src":["arena:coding","epoch:swe_bench_verified"]}, ...},
 "flags":{"tools":true,"structured_outputs":true,"vision":true,"ctx":1048576}}
```
`s` = percentile rank among **currently-listed OR models** (robust, scale-free; Elo and accuracy normalize identically). `conf` ∈ [0,1] from source count, vote_count/stderr, self-reported vs measured, and inheritance depth.

## 3. Source per task

| Task | Primary | Secondary |
|---|---|---|
| coding | LMArena `coding` + `webdev` | Epoch SWE-bench Verified / Terminal-Bench |
| security | Epoch Cybench/ExploitBench (sparse) | fallback = coding×0.7 + hard_prompts×0.3 |
| math/reasoning | Epoch OTIS-AIME, GPQA-Diamond, ECI | LMArena `math`, `hard_prompts` |
| writing | LMArena `creative_writing` | Epoch `lech_mazur_writing` |
| translation/multilingual | LMArena language cats (mean of non_english + 8 langs) | llm-stats MGSM/Global-MMLU |
| extraction/structured | OR `structured_outputs` flag (gate) + LMArena `instruction_following` | probe eval |
| long-context | Epoch Fiction.LiveBench | LMArena `longer_query`; gate on `context_length` |
| vision | LMArena `vision` (+`document`) | llm-stats MMMU |
| tool use | LMArena `agent*` configs + OR `tools` flag | BFCL (legacy), Epoch Terminal-Bench |
| instruction following | LMArena `instruction_following` | llm-stats IFEval |

## 4. Refresh job (daily cron, ~1 min)

1. Pull OR `/api/v1/models` → universe + prices + flags.
2. Pull LMArena `*/latest` parquets (HF ETag-conditional) and Epoch zip; weekly llm-stats JSON, SWE-bench JSON, BFCL CSV.
3. **Entity resolution** into `aliases.yaml` (checked in): normalize (lowercase, strip vendor prefix/date/`-preview`, `.`→`-`), match on (org↔OR author, normalized name) then `hugging_face_id`, then fuzzy (rapidfuzz ≥ 92) → unresolved go to a review queue, never auto-accepted below threshold. Map effort suffixes (`(High)`, `_xhigh`) to OR `reasoning.effort` variants; default to the highest-effort row the router will actually request.
4. Per source×metric: percentile within OR-listed models; per task: conf-weighted mean of sources; record provenance.
5. Write `capabilities.json` atomically with `as_of`; diff report (new models, >0.1 swings) to logs. Keep last N snapshots.

## 5. Fallback for unscored models (in order, each lowers `conf`)

1. **Variant inheritance:** `:free`, `:nitro`, dated snapshots, effort variants → same base (conf×0.95).
2. **Family/predecessor:** same author + family stem, newest scored ancestor; apply +0.03 per version bump capped (conf×0.6).
3. **Composite proxy:** if only 1–2 tasks scored (e.g. Arena overall, ECI), regress missing tasks from overall via cross-model correlation fitted on fully-scored models.
4. **Price/tier prior:** percentile of log(blended price) within author, mapped to s∈[0.3,0.7] (conf 0.2) — weak, since cheap open models often beat pricier ones.
5. **Probe eval:** queue 20–40 item per-task mini-suite (exec-checked code, exact-match math, JSON-schema extraction, tool-call schema validity) at ≤$0.50/model; result overrides priors at conf 0.5 until real traffic evals exist.

## 6. Routing rule

```
threshold(task, difficulty) = {easy:0.35, medium:0.60, hard:0.80}  # tune per task
eligible = [m for m in models
            if hard_gates(m, req)                       # ctx, vision, tools, structured_outputs
            and lcb(m,task) >= threshold]               # lcb = s - k*(1-conf), k≈0.15
cost(m) = in_tokens*p_in + est_out_tokens*p_out*reasoning_mult(m)
pick = argmin cost(m); ties (<5%) → higher s, then OR category popularity
none eligible → highest lcb under budget; log for eval
```
Using the lower confidence bound makes inherited/price-prior scores route conservatively. Blend in own eval data later as Bayesian update: `s_post = (conf*s_prior + n*s_obs)/(conf+n)`.

## Caveats
- Artificial Analysis needs a key (free tier, attribution, no redistribution) — excluded under no-key constraint; worth requesting later for its coding/math indices.
- BFCL, Aider, LiveBench v1, Open LLM LB are stale; Vellum is HTML-only. Self-reported scores: weight ≤0.3. Prefer Arena `*_style_control` configs.
