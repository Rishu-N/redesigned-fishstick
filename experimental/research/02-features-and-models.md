# 02 — Features and Models for Pre-Send Output-Token / Cost Prediction

Goal: before forwarding a `delegate` request through OpenRouter, predict `output_tokens`, `reasoning_tokens`, and USD cost for a `(request, model)` pair, with an upper bound usable for budget enforcement, without storing raw prompts.

## 1. What prior work says

- **Response length is mostly predictable from the prompt + model.** Proxy-model predictors (DistilBERT/BERT/OPT on prompt text) are the standard approach: S³ classifies into length buckets, SSJF regresses length ([Qiu et al., ASPLOS'24](https://arxiv.org/abs/2404.08509)), LTR ranks requests ([Fu et al., NeurIPS'24](https://dl.acm.org/doi/10.5555/3737916.3739798); [pairwise LTR, 2025](https://arxiv.org/html/2510.03243v3)). Asking the LLM itself works well but costs a call ([Zheng et al., NeurIPS'23](https://arxiv.org/abs/2305.13144)). Overview: [LLM Cost Prediction blog](https://aipractitioner.substack.com/p/llm-cost-prediction-from-single-prompts).
- **Irreducible noise is large.** Re-sampling the same prompt at T=0.7 varies length by ~20% ([2510.03243](https://arxiv.org/html/2510.03243v3)); reasoning models vary by orders of magnitude. So predict a *distribution* (quantiles), not a point. [TIE](https://openreview.net/forum?id=I5IMkvVKd7) explicitly models length as a log-t distribution.
- **Model identity dominates.** Same prompt yields very different lengths across models ([2510.03243, Table I](https://arxiv.org/html/2510.03243v3)), so model id/family and per-model priors are the strongest features after task type.

## 2. Hand-crafted features (ranked by expected importance)

| Rank | Feature | Notes |
|---|---|---|
| 1 | `model_id`, `model_family`, `is_reasoning_model`, `reasoning_effort` | Categorical; also the model's historical **median/p90 log output tokens** (shrunk, see §5). |
| 2 | Task type | Keyword/regex flags: summarize, extract, classify, translate, list, rewrite/reformat, write code, write tests, explain. Classification/extraction → short; code/tests/translate → scales with input. |
| 3 | `max_tokens` (and whether set) | Hard cap; use as a ceiling on predictions and a feature (`log(max_tokens)`). |
| 4 | Input size | `log(input_tokens)`, chars of last user message, system prompt length, message count. Critical for translate/reformat (output ≈ k·input). |
| 5 | Output-format constraints | `response_format=json`/schema present, "one word/one line/JSON only/≤N words" phrases, any explicit number ("5 bullet points", "200 words") extracted as a numeric feature. |
| 6 | Content markers | # code blocks, code-block tokens, # images, # tools defined, tool_choice. |
| 7 | Sampling | temperature, top_p (weak; mostly affects variance). |
| 8 | Context | caller (`delegate` sub-task tag), hour/day (drift), provider routed to. |

Compute all of these in-memory at request time; store only the feature vector.

## 3. Text embeddings

**Local (recommended, no extra API call, nothing leaves the box):**

| Model | Dim | Size | Notes |
|---|---|---|---|
| [all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) | 384 | 22M | Fastest; ~5–15 ms/short prompt on CPU; 256-token window. |
| [BAAI/bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5) | 384 | 33M | Better MTEB quality, 512 tokens. |
| [thenlper/gte-small](https://huggingface.co/thenlper/gte-small), [intfloat/e5-small-v2](https://huggingface.co/intfloat/e5-small-v2) | 384 | 33M | Comparable to bge-small. |
| [nomic-embed-text-v1.5](https://huggingface.co/nomic-ai/nomic-embed-text-v1.5) | 768→64 (Matryoshka) | 137M | 8k context; can truncate to 64–128 dims natively. |

Use ONNX/`optimum` int8 for ~2–3x CPU speedup. Embed only the **last user message + first ~256 tokens of system prompt** (instructions carry the length signal; long pasted documents mostly add input-size signal already captured by counts).

**API option:** OpenRouter now exposes `POST /api/v1/embeddings` (OpenAI-compatible; e.g. `openai/text-embedding-3-small`, Gemini embedding models) — [docs](https://openrouter.ai/docs/api_reference/embeddings). Works, but adds latency, cost, and sends the prompt to another provider; local is preferable here.

**Privacy of stored embeddings:** raw embeddings are *not* anonymous. [Vec2Text](https://aclanthology.org/2023.emnlp-main.765.pdf) recovers 92% of 32-token inputs exactly from GTR embeddings ([code](https://github.com/vec2text/vec2text); [reproduction](https://dl.acm.org/doi/full/10.1145/3705328.3748155)). Mitigations, in order:
1. **Don't store the embedding; store a learned low-dim projection.** Fit PCA (or a supervised projection, e.g. PLS toward log-length) to 16–32 dims, keep only those. Low-dim, task-specific projections discard most lexical content (inversion degrades sharply with dimension, though not a formal guarantee).
2. **Quantize** to int8/binary and add small Gaussian noise (Vec2Text paper: λ≈0.01 cut reconstruction BLEU to ~13% with ~2% retrieval loss).
3. **Keyed random projection** (secret seeded Gaussian matrix) — attacker without the key can't use an off-the-shelf inverter.
4. **Encrypt at rest** (e.g. Fernet/AES-GCM column encryption) and set a retention TTL; keep SHA-256(HMAC-keyed) prompt hashes only for dedup/caching.
Also keep the hand-crafted features alone as a fallback model that needs no embedding at all.

## 4. Model choices

Target: `y = log1p(output_tokens)` (and separately `log1p(reasoning_tokens)` for reasoning models; many zeros → hurdle: P(reasoning>0) × conditional regressor).

1. **Baseline (day 0):** per-model empirical quantiles of output tokens, conditioned on task-type bucket. Hard to beat with <1k rows.
2. **Main model: LightGBM quantile regression** (`objective="quantile"`, α ∈ {0.5, 0.9}) on hand-crafted features + 16–32 projected embedding dims, `model_id`/`family` as categorical. Alternatively one LightGBM on MAE for p50 plus residual quantile model. XGBoost ≥2.0 supports multi-quantile (`reg:quantileerror`) in one model. Monotone constraint on `log(max_tokens)` and `log(input_tokens)` where sensible.
3. **Embedding-only head:** Ridge on full 384-d embedding → out-of-fold prediction used as a single stacked feature in LightGBM (cheap, robust with small data).
4. **Bucket classifier alternative** (S³ style): classes like <64, 64–256, 256–1k, 1k–4k, >4k; gives a probability distribution you can map to expected cost and a p90 bucket. Useful when regression is unstable.
5. **Guaranteed bounds: split / conformalized quantile regression (CQR)** ([Romano et al. 2019](https://arxiv.org/abs/1905.03222); library [MAPIE](https://mapie.readthedocs.io/)). Calibrate the p90 model on a held-out recent window, per model family (Mondrian conformal) so coverage holds per group. Use **online/adaptive conformal** ([ACI, Gibbs & Candès](https://arxiv.org/abs/2106.00170)) since model behavior drifts. Final budget bound: `min(max_tokens, conformal_upper)`.
6. **Cost:** `cost = in_tok·p_in + (out_hat + reasoning_hat)·p_out` using live OpenRouter pricing (`/api/v1/models`), computed from token quantiles — never regress cost directly (prices change).

## 5. Many models, little data each

- **Pooled model** across all models with `model_id`, `family`, `tier`, `is_reasoning`, price per output token, context length, plus **shrunk per-model prior stats** as numeric features.
- **Empirical-Bayes shrinkage:** `prior_m = (n_m·mean_m + k·mean_family)/(n_m + k)` with k≈20–50, falling back family → global. Compute out-of-fold to avoid target leakage (same as target encoding; CatBoost's ordered target stats do this natively).
- **Per-model residual scale:** a single multiplicative "verbosity" factor per model (log-space offset) learned with shrinkage — a hierarchical model `log y = f(x) + b_model + b_family`, fit with `statsmodels` MixedLM or a simple ridge on one-hot ids. New models start at family offset, update online.
- Optionally seed priors with a small benchmark run: send ~50 fixed synthetic prompts to each new model to get its verbosity offset.

## 6. Evaluation

Time-based split (train on older, test on newest weeks); report per model family.
- **MAE on log1p(tokens)** (≈ median multiplicative error; report `exp(MAE)`).
- **Cost MAPE / sMAPE** and **total-cost ratio** (Σpred/Σactual) for budget accuracy.
- **Pinball loss** at α=0.5, 0.9.
- **p90 empirical coverage** (target 0.90±0.02) and **mean interval width / over-reservation ratio** (`Σupper/Σactual`) — a bound that's always 10x too high is useless.
- Spearman ρ (ranking quality) and bucket accuracy for the classifier variant.
- Compare against baselines: global median, per-model median, per-model×task median.

## Recommendation (concrete)

1. Log per request: hashed id, hand-crafted features, 32-d PCA-projected + int8 bge-small embedding (encrypted, TTL), model id, actual input/output/reasoning tokens, cost. Never the raw prompt.
2. v0: per-model×task quantile table. v1 (≥2–5k rows): LightGBM p50/p90 on log tokens with shrunk model priors + stacked ridge embedding feature. v2: Mondrian split-conformal on p90 by family, updated weekly or with ACI online.
3. Gate releases on: log-MAE better than per-model median, p90 coverage ≥0.88 per family, over-reservation ≤3x.
