# LLM Routing: State of the Art and Recommendation (Dec 2026)

**Goal:** cut total token spend by at least 10% compared with sending every `delegate` call to a strong default (Claude Sonnet), with no noticeable quality loss. Priority order: cost, then task fit (task type, language, difficulty). Non-text modalities are a hard filter.

## 1. The core formulation

Almost every router reduces to one of two forms:

- **Utility (lambda form):** pick `argmax_m  q̂(x,m) − λ·ĉ(x,m)`, where `q̂` is predicted quality and `ĉ` is predicted cost. Sweeping λ (the "willingness to pay") traces a cost/quality curve. RouteLLM, CARROT, MixLLM and RouterBench all use this form.
- **Constrained (our form):** pick `argmin_m ĉ(x,m)  s.t.  P(q(x,m) ≥ τ_task,difficulty) ≥ 1−δ`. In words: choose the cheapest model that clears a quality bar. When the constraint is binding, this is the dual of the λ form, so the same quality predictor serves both.

The hard part is the quality predictor `q̂(x,m)`. Routers differ mainly in three ways: how they get labels, which features they use, and whether `m` is a fixed ID (no transfer to new models) or a feature vector (can transfer to new models).

## 2. Survey

| System | Inputs / model | Quality labels | Cost trade-off | New models? | Reported result |
|---|---|---|---|---|---|
| **RouteLLM** (LMSYS, 2024) [1] | Query embedding; Elo, MF, BERT or Llama-3-8B classifier; strong vs weak model | Arena preferences + golden labels + GPT-4 judge | Win-prob. threshold α | Partial: survived a model-pair swap | MF: ~95% GPT-4 quality at ~85% lower cost (MT-Bench); 45% (MMLU), 35% (GSM8K) |
| **FrugalGPT** (2023) [2] | Cascade, cheapest first; DistilBERT scorer decides when to stop | Task correctness | Budget-constrained | No | Matches GPT-4 at up to 98% lower cost |
| **Hybrid LLM** (ICLR'24) [3] | BERT predicts the small-vs-large quality gap | BART-score gaps | Threshold | No | 40% fewer large-model calls, no quality drop |
| **AutoMix** (NeurIPS'24) [4] | Small model answers and self-verifies; POMDP decides escalation | Task accuracy | Escalation threshold | Model-agnostic | >50% cost cut at comparable quality |
| **RouterBench** (2024) [5] | Benchmark: 405k outcomes, 11 models, 8 tasks; AIQ metric | Ground truth | Convex hull | n/a | Simple kNN/MLP can beat the best single model |
| **RouterEval** (2025) [6] | Benchmark: 200M+ records, 8,500+ LLMs | Leaderboards | — | n/a | Routers can beat the best single model; still far from oracle |
| **RouterArena** (2025) [7] | Leaderboard: ~8.4k queries, domains × difficulty levels, cost metrics; includes commercial routers | Ground truth | Accuracy-per-cost | n/a | Neutral external yardstick |
| **CARROT + SPROUT** (IBM, 2025) [8] | Per-model quality and token-count predictors over embeddings | SPROUT: ~45k prompts × 13 models, LLM judge | Explicit λ; rate-optimal | New head per model (cheap) | Best-model quality at much lower cost |
| **GraphRouter** (ICLR'25) [9] | Task/query/LLM graph; LLM nodes built from text descriptions | Benchmarks | Perf − cost reward | **Yes, inductive** via description nodes | ~12% over prior routers |
| **EmbedLLM** (ICLR'25) [10] | Model vectors learned from model × question correctness matrix | Benchmark correctness | Add cost at decision | **Yes:** probe set → vector | Accurate correctness prediction |
| **MixLLM** (NAACL'25) [11] | Contextual bandit; tagged embeddings; quality + cost heads; latency constraint | Offline + online feedback | λ (cost, latency) | Yes, continual learning | **97.25% GPT-4 quality at 24.18% cost** |
| **Arch-Router** (Katanemo, 2025) [12] | 1.5B LM maps query → operator-written policy (domain × action); table maps policy → model | Curated/synthetic | Operator-set | **Yes:** edit the table | ~93% policy accuracy |
| **Router-R1** (NeurIPS'25) [13] | LLM interleaves think/route over rounds; models described by price, size, examples | RL: format + outcome + cost reward | Reward term | **Yes:** descriptor-conditioned | Beats baselines on 7 QA sets |
| **kNN study** (2025) [14] | kNN on query embeddings vs MLP, graph, attention routers | Benchmarks | λ sweep | Needs neighbors for new model | **kNN ≈ or > complex routers** on 10 benchmarks |
| **OpenRouter Auto / auto-code** [16] | Decision model rates 11 traits (task, difficulty, vision, thinking need); policy weighs live prices, cache, benchmarks; `allowed_models`, `cost_tier` | Benchmarks | `cost_tier` low/med/high | Yes (managed) | No fee; ready baseline |

**Commercial routers:** Not Diamond [15] trains a custom router on your own eval data and originally powered OpenRouter Auto. Azure Foundry's model router [17] is trained on "billions of interactions" over 40+ models and offers balanced, quality and cost modes. Martian [18] (authors of RouterBench) and Unify [19] offer λ-style sliders. LiteLLM [20] routes by load, cost and latency, plus an embedding-utterance "auto router", but has no quality model. Surveys [21] split routing into pre-generation (classifier, kNN or MF) and post-generation (cascades or verification). All vendor results are self-reported, so use RouterArena [7] as a neutral yardstick.

**Takeaways:**
1. Savings of 35–85% at about 95% quality are typical when many queries are easy.
2. Simple routers (kNN, MF, linear) are about as good as complex ones; data quality matters more than router architecture.
3. Generalizing to new models requires representing each model as a vector or descriptor (EmbedLLM, GraphRouter, Router-R1), not as a class ID.
4. Cascades (FrugalGPT, AutoMix) are reliable but add latency and double-pay on escalations, which is costly for agentic delegate calls.

## 3. Recommendation for our server

### Measuring the ≥10% target (do this first)

For every `delegate` call, log: task tags, chosen model, actual input and output tokens, actual cost (OpenRouter returns `usage.cost`), retries and escalations.

- **Counterfactual cost:** `cf = in_tok·p_in(Sonnet) + out_tok·p_out(Sonnet)`. Apply a per-task output-length ratio, because models differ in verbosity; calibrate it on a shadow sample.
- **Savings:** `1 − Σ actual_cost (including escalations and retries) / Σ cf`.
- **Quality:** on a 3–5% random sample, also run Sonnet as a shadow and do pairwise LLM-judge scoring (position-swapped). Also track implicit signals: Claude Code re-delegating the same task, error or empty output, and schema or test failure.
- **Bar:** judge non-inferiority (Sonnet wins ≤ about 5 points above ties/losses) per task bucket. Report savings with a bootstrap confidence interval.

### v0: rules (ships in days; should already clear 10%)

1. **Hard filters:** input modalities (image/audio/video/file), context length ≥ prompt + expected output, tool/JSON support, and provider and data policy.
2. **Classify the task:** regex/heuristics plus a cheap classifier call (for example a small model with an Arch-Router-style policy list) into `{coding, security, math, writing, translation, extraction, summarization, long-context, general}`. Also tag the programming language or natural language, and difficulty (easy/medium/hard from prompt length, keywords like "prove/design/debug", number of files, and the caller's hint).
3. **Lookup table** `(task, difficulty) → ordered candidate list` (cheapest first) that the operator curates from public leaderboards (LiveCodeBench, Aider, SWE-bench, LMArena categories, MMLU-ProX/WMT for translation). Pick the cheapest candidate.
4. **Defaults:** `hard` or unknown goes to Sonnet. Extraction, summarization, translation, formatting and easy coding go to cheap models (Flash/mini/open-weight). Most savings come from that easy majority: if even 30% of spend moves to a model 5–10× cheaper, savings reach about 25%.
5. **Optional single-step escalation** for verifiable tasks only (JSON schema, compiles, tests): retry once on Sonnet if the check fails. Count that cost.
6. **Benchmark** against `openrouter/auto` with `cost_tier=low` on the same sample as an external baseline.

### v1: kNN over labeled examples plus a capability matrix (weeks; little data)

- Embed each request with a cheap embedding model. Store 500–2,000 labeled examples from shadow logs: (request, model, judge score, cost).
- `q̂(x,m)` = similarity-weighted mean score of the k nearest neighbors for model m. Back off to the capability matrix `C[task, difficulty, m]` (an EmbedLLM-style low-rank fit of all observed scores) when m has fewer than n neighbors.
- **Decision rule:** cheapest m with lower confidence bound `LCB(q̂) ≥ τ[task,difficulty]`, where τ is the shadow-estimated Sonnet score minus a margin. Tune τ per bucket on held-out logs to hit the non-inferiority bar. The kNN study [14] suggests this is close to the ceiling of learned routers.

### v2: learned router (when there are more than about 10k labeled logs)

- A CARROT/MixLLM-style model with two heads per model, quality and output-length (cost), on top of query embeddings plus the v0 tags. **The model is an input vector, not a class**: `[EmbedLLM vector ‖ descriptor features: price, context, family, params, release date, public benchmark scores]`.
- Online learning as a contextual bandit (MixLLM) using implicit signals, with Thompson or UCB exploration capped at a small budget.

### New models (OpenRouter adds models weekly)

1. **Descriptor prior:** map the new model's metadata and public benchmark scores to a provisional row of `C` by regressing from known models with similar descriptors (the GraphRouter/Router-R1 idea). Inherit the scores of a predecessor in the same family (for example `x-v3.1` from `x-v3`) with a discount.
2. **Cold-start probe:** run a fixed probe set of about 100–200 prompts stratified by task and difficulty, judged against Sonnet. This costs a few dollars per model and yields an EmbedLLM vector [10]. Gate: the model cannot be chosen until it is probed or its prior is confident.
3. **Exploration:** route a small share (≤2%) of low-risk traffic to newly probed models; the bandit updates them.
4. **Re-probe** when prices change or a provider swaps out a model.

### What gets to ≥10% fastest

v0 rules plus counterfactual logging. The 10% bar is low compared with the 35–85% reductions in the literature [1][2][11]. Sending only the easy extraction, summarization and translation slice to cheap models should exceed it. v1 kNN then protects quality and extends savings into coding and writing. Do not build cascades for agentic tasks, except where a cheap automatic verifier exists.

## References
1. RouteLLM — https://arxiv.org/abs/2406.18665 · https://github.com/lm-sys/RouteLLM
2. FrugalGPT — https://arxiv.org/abs/2305.05176
3. Hybrid LLM — https://arxiv.org/abs/2404.14618
4. AutoMix — https://arxiv.org/abs/2310.12963
5. RouterBench — https://arxiv.org/abs/2403.12031
6. RouterEval — https://arxiv.org/abs/2503.10657
7. RouterArena — https://arxiv.org/abs/2510.00202 · https://github.com/RouteWorks/RouterArena
8. CARROT / SPROUT — https://arxiv.org/abs/2502.03261
9. GraphRouter — https://arxiv.org/abs/2410.03834
10. EmbedLLM — https://arxiv.org/abs/2410.02223
11. MixLLM — https://arxiv.org/abs/2502.18482
12. Arch-Router — https://arxiv.org/abs/2506.16655 · https://huggingface.co/katanemo/Arch-Router-1.5B
13. Router-R1 — https://arxiv.org/abs/2506.09033 · https://github.com/ulab-uiuc/Router-R1
14. kNN beats complex routers — https://arxiv.org/abs/2505.12601
15. Not Diamond — https://www.notdiamond.ai
16. OpenRouter Auto Router — https://openrouter.ai/docs/guides/routing/routers/auto-router
17. Azure Foundry model router — https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-router
18. Martian — https://withmartian.com
19. Unify — https://unify.ai
20. LiteLLM routing — https://docs.litellm.ai/docs/routing
21. Routing survey — https://arxiv.org/abs/2502.00409 ; IBM benchmark-based routing — https://arxiv.org/abs/2309.15789
