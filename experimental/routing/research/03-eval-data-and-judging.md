# 03 — Building our own labeled routing data (eval + judging)

**Question the data must answer:** for each *(task type, difficulty, language)* cell, *which cheaper model is "good enough" compared with the reference model* (e.g. Claude Sonnet)? The router's goal is to cut total token spend by at least 10% with no noticeable quality loss, so the main label is **non-inferiority vs the reference**. That means the cheap model's win+tie rate against Sonnet, with a confidence bound. It does not mean a full leaderboard. Prices below come from the live OpenRouter `/api/v1/models` list (pulled 2026-12-02).

## 1. Prompt sources (target ~500 prompts, stratified)

Allocate prompts **by our traffic × cost share**, not uniformly. A 10% saving comes from the few cells that use the most Sonnet tokens.

| Bucket | Source | Labels / grading | License (verified on HF where noted) |
|---|---|---|---|
| Open chat, hard prompts | [arena-hard-auto](https://github.com/lmarena-ai/arena-hard-auto) (500 hard prompts + reference answers) | category; LLM judge | Apache-2.0 ([HF](https://huggingface.co/datasets/lmarena-ai/arena-hard-auto)) |
| Real user prompts with human votes | [arena-human-preference-140k](https://huggingface.co/datasets/lmarena-ai/arena-human-preference-140k) | language, category, human pairwise votes (useful for **judge calibration**) | CC-BY-4.0 |
| | [LMSYS-Chat-1M](https://huggingface.co/datasets/lmsys/lmsys-chat-1m) | raw, multilingual | gated, custom agreement (no redistribution) |
| Multi-turn | [MT-Bench](https://github.com/lm-sys/FastChat/tree/main/fastchat/llm_judge) (80 Qs, 8 categories, with reference answers) | judge; 3k expert human judgments for calibration | Apache-2.0 |
| Existing routing sets | [RouterBench](https://huggingface.co/datasets/withmartian/routerbench) ([paper](https://arxiv.org/abs/2403.12031)), [SPROUT](https://huggingface.co/datasets/CARROT-LLM-Routing/SPROUT) ([CARROT](https://arxiv.org/abs/2502.03261)) | per-model scores already computed, so they can **bootstrap at $0** | no license on HF cards; check before commercial use |
| Knowledge / reasoning | [MMLU-Pro](https://huggingface.co/datasets/TIGER-Lab/MMLU-Pro) (difficulty via subject) | exact match | MIT |
| Math | GSM8K (easy), [MATH](https://github.com/hendrycks/math) levels 1–5 (difficulty built in) | exact/numeric match | MIT |
| Code | HumanEval (MIT), MBPP (CC-BY-4.0), [LiveCodeBench](https://huggingface.co/datasets/livecodebench/code_generation_lite) (easy/med/hard, contamination-dated) | unit tests | LCB: "cc" |
| Security | [CyberSecEval / PurpleLlama](https://github.com/meta-llama/PurpleLlama) (MITRE, secure-code, CTF-style) | partly automatic | check per-benchmark license |
| Translation | [FLORES+](https://huggingface.co/datasets/openlanguagedata/flores_plus) (200+ languages, references) | chrF / COMET | CC-BY-SA-4.0, gated |
| Long context | [RULER](https://github.com/NVIDIA/RULER) (synthetic, set length), LongBench v2 | exact match | Apache-2.0 / check card |
| **Our traffic** | anonymized delegate prompts (PII scrub, hash IDs, opt-out) | judge with Sonnet as reference | ours; **most representative, so weight it highly** |
| Synthetic | have a cheap model write variants of under-filled cells (e.g. "hard SQL in Spanish") | judge | ours (check provider ToS) |

Each prompt gets features: `task_type`, `difficulty` (dataset label, or LLM-estimated 1–5), `language`, `input_tokens`, `needs_long_ctx`, `has_code`, `source`.

## 2. Grading: verifiable first, judge only when needed

1. **Verifiable (~40–50% of prompts, $0 judge cost).** Code: run unit tests in a sandbox and record pass@1. Math and MCQ: extract the answer, then exact or numeric match. Extraction: JSON schema plus field match. Translation: chrF via [sacrebleu](https://github.com/mjpost/sacrebleu) plus [COMET wmt22-comet-da](https://huggingface.co/Unbabel/wmt22-comet-da), which runs locally (the reference-free CometKiwi is non-commercial). Long context: exact match. Here the label is simply `candidate_correct ≥ reference_correct`.
2. **Pairwise vs reference (main judge mode).** The judge sees the prompt, the Sonnet answer (A) and the candidate answer (B), and returns `A>>B / A>B / A=B / B>A / B>>A` plus a short rationale. This is the Arena-Hard format, and it maps directly onto "good enough". Pairwise judging is more sensitive than pointwise scores ([Zheng et al., MT-Bench judge paper](https://arxiv.org/abs/2306.05685)).
3. **Reference-guided** for math, factual and MT-Bench items that have gold answers. Give the judge the gold answer, which sharply reduces judge errors on reasoning.
4. **Pointwise 1–10 rubric** only as a cheap pre-screen (see §4). Pointwise scores drift and compress.
5. **Aggregation.** Per cell, report the **non-inferiority rate** `p = (wins + ties) / n` against Sonnet, with a Wilson 95% lower bound. For cross-cell sharing and the router model, fit **Bradley–Terry with Sonnet anchored at 0** and covariates for task, difficulty, language and length. This is the [Arena-Hard / Chatbot Arena BT method with style control](https://lmsys.org/blog/2024-08-28-style-control/), and it stays stable when cells are small.

## 3. Judge reliability and bias controls

- **Position bias:** judge both orders (A,B) and (B,A). If the two verdicts disagree, record a tie ([Zheng et al.](https://arxiv.org/abs/2306.05685)). This doubles judge calls, so apply it only in the strong-judge stage.
- **Verbosity bias:** store token lengths and use a length-controlled win rate ([LC AlpacaEval, Dubois et al.](https://arxiv.org/abs/2404.04475)), a GLM regression on the length difference. Also tell the judge "do not reward length". Cheaper models are often terser, and that is a feature here.
- **Self-preference:** LLMs recognize and favor their own outputs ([Panickssery et al.](https://arxiv.org/abs/2404.13076)). **The judge must not come from the Anthropic family when Sonnet is the reference**, and must not share a family with the candidate being graded. Rotate judges per candidate family.
- **Panels:** [PoLL "Replacing Judges with Juries"](https://arxiv.org/abs/2404.18796) found that 3 smaller judges from different families beat one GPT-4 judge on human agreement, at about 7× lower cost. Use a cheap 3-model jury and escalate only on split votes.
- **Calibration:** before scaling up, run the judge setup on ~200 human-voted pairs from arena-human-preference-140k and the MT-Bench human judgments. Report the agreement rate (target ≥ 75–80%, about human–human level) and Cohen's κ. Then spot-check ~50 of our own traffic pairs by hand. Repeat this whenever the judge changes.

## 4. Cost control

- **Batch API is real** ([docs](https://openrouter.ai/docs/guides/features/batch-api)). It is "typically 50%" of the sync price, with results within 24 h (Vertex up to 96 h). Requests are sent inline to `POST /api/beta/batches` with no JSONL upload. Streaming and ZDR are not supported, cached-token rates are **not** discounted, and you should check `request_counts.failed`. `:batch` ids are live, for example `anthropic/claude-sonnet-5.5:batch` ($1/$5 per M tokens vs $2/$10 sync), `openai/gpt-5-mini:batch` ($0.125/$1) and `google/gemini-3.1-pro-preview:batch` ($1/$6). **Check the price on each model:** some `:batch` ids cost *more* than sync (`moonshotai/kimi-k3:batch` lists $2.28 input vs $0.19 sync).
- **Cascade:**
  - (a) Verifiable tasks skip the judge.
  - (b) A cheap jury judges everything in one order, for example `openai/gpt-5-mini:batch` + `google/gemini-3.1-flash-lite:batch` + `deepseek/deepseek-v3.2`.
  - (c) The strong judge (`gemini-3.1-pro-preview:batch` or `openai/gpt-5.4:batch`, never Claude) re-judges with both orders only when the jury splits, or when the cell's confidence interval still straddles the threshold. This is typically ~25% of pairs.
- **Active / sequential sampling:** stop sampling a (model, cell) once the Wilson bound clearly passes or fails the threshold. Drop candidates early that fail easy verifiable items. Spend extra prompts only on cells near the threshold and with high traffic.
- **Caching:** key on `hash(model, prompt, params)` so nothing is regenerated. Put the static judge rubric first so the provider prompt cache can hit (sync only). Cap `max_tokens` and set low reasoning effort on reasoning models, because hidden reasoning tokens are billed as output.
- **Reuse free labels:** RouterBench and SPROUT already contain outputs and scores for many models. Use them to pre-rank candidates and to pre-train the router.

**Rough cost: 500 prompts × 6 cheap candidates + Sonnet reference.** Assumes ~400 input and ~600 output tokens per answer, and ~2.1k input / 300 output per judge call. Batch prices throughout.

| Item | Calls | Est. $ |
|---|---|---|
| Sonnet 5.5 reference answers | 500 | ~$1.7 |
| 6 candidates (e.g. haiku-5.5, gpt-5-mini, gemini-3.1-flash-lite, deepseek-v3.2, qwen3-235b, gpt-oss-120b) | 3,000 | ~$0.5–2 |
| Cheap 3-judge jury, single order, ~55% non-verifiable pairs | ~5,000 | ~$2–4 |
| Strong judge, both orders, on ~25% of judged pairs | ~800 | ~$3–5 |
| Calibration (200 human pairs × jury + strong judge) | ~1,000 | ~$2 |
| **Total** | | **~$10–15** (about 2× without batch). Long-context items cost about 50–100× more per call, so cap them at ~20. |

That is proportionate to the goal. For comparison, saving 10% of a $500/month Sonnet bill pays for this in about a week.

## 5. Storage schema (Parquet/SQLite) and router hookup

```
prompts(prompt_id, source, license, text_hash, task_type, difficulty, language,
        input_tokens, has_code, needs_long_ctx, gold_answer?, tests_ref?, embedding)
responses(response_id, prompt_id, model_id, provider, is_batch, params_json,
          output_text, prompt_tokens, completion_tokens, reasoning_tokens,
          cost_usd (from OpenRouter usage/generation stats), latency_ms, ttft_ms,
          finish_reason, error)
auto_grades(response_id, metric, value, passed)          -- tests, EM, chrF, COMET
judgments(judgment_id, prompt_id, ref_response_id, cand_response_id, judge_model,
          order {ref_first|cand_first}, verdict {-2..2}, rationale, judge_cost_usd,
          stage {jury|strong|human})
cell_stats(model_id, task_type, difficulty, language, n, win, tie, loss,
           noninf_rate, wilson_lb, lc_winrate, bt_score, mean_cost_usd, mean_latency)
```

**Router rule:** for an incoming prompt, predict its cell (or embedding neighbours) and take the candidates whose `wilson_lb(noninf_rate) ≥ τ`, starting with τ ≈ 0.85–0.90 against Sonnet and calibrated to "no noticeable loss". Among those, pick the one with the **lowest expected cost**. If none qualifies, fall back to the reference. Validate offline on a held-out split, then check that total spend falls by at least 10% while the aggregate non-inferiority rate stays ≥ τ. In production, re-judge a 1–2% sample of routed traffic to catch drift.
