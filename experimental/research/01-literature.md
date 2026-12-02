# Predicting LLM Output Length and Request Cost: Literature Survey

*Scope: predicting output tokens and reasoning tokens before a request is sent, so that cost = in_tokens x in_price + (out + reasoning tokens) x out_price can be estimated across many OpenRouter models. Compiled Dec 2026. Figures marked "~" are recalled from the papers and not re-checked word for word.*

## 1. Key fact: output length is a distribution, not a number

Recent work agrees that **the same prompt sent to the same model produces a heavy-tailed spread of output lengths**, because the length depends on when the EOS token happens to be sampled. ProD (Wang et al., 2026) trains on several generations per prompt and predicts the median or the full distribution. TIE (Zheng et al., ICML 2026) fits a **log-t distribution** and schedules on a tail-inflated expectation. Both beat single-number predictors. This sets a ceiling on accuracy: some error cannot be removed, so a cost estimator should output **P50/P90**, not one figure.

## 2. Output-length predictors (mostly from serving and scheduling work)

| Work | Inputs / model | Target | Reported accuracy | Dataset | Cross-model? |
|---|---|---|---|---|---|
| **S3** (Jin et al., 2023) | Prompt text, DistilBERT classifier | 10 length buckets | ~98.6% bucket acc. (easy setting) | Alpaca | No, trained per target model |
| **Response Length Perception / Sequence Scheduling** (Zheng et al., NeurIPS 2023) | The LLM itself, instruction-tuned to state its own response length first | Self-predicted length | Tens of tokens MAE (~); used for batching, 86% throughput gain | Alpaca / Vicuna | No. Self-prediction fails without fine-tuning |
| **SSJF / proxy model** (Qiu et al., 2024) | Prompt, BERT-base proxy; regression (L1) and bucket classification | Length / bucket | Good enough for 30-40% JCT cuts (~) | LMSYS-Chat-1M, several models | Retrained per model |
| **μ-Serve** (Qiu et al., USENIX ATC 2024) | Same BERT proxy | Buckets | Used for power-aware GPU scaling | LMSYS | Per model |
| **TetriInfer** (Hu et al., 2024) | OPT-125M + classifier head | 200-token buckets | ~75% bucket acc. (~) | ShareGPT-style | Per model |
| **LTR scheduling** (Fu et al., NeurIPS 2024) | Prompt, OPT-125M + MLP, **listwise ranking loss** | Relative order | **Kendall tau 0.54** on ShareGPT (higher on LMSYS); 10K samples, trains in <5 min | ShareGPT, LMSYS, Llama-3 | Falls off when moved to another dataset |
| **TRAIL** (Shahout et al., 2024) | Linear/MLP probe on the **target LLM's own layer embeddings**, refined during decoding | Remaining length | ~2.7x lower MAE than BERT proxy (~) | Alpaca / LMSYS | Needs model internals |
| **EGTP / PLP** (Xie et al., 2026) | Main model hidden states, entropy-weighted token pooling | Length, updated each step | **29% lower MAE** than best baseline | New ForeLen benchmark (long, CoT, RL) | Needs model internals |
| **ProD-M / ProD-D** (Wang et al., 2026) | Hidden states; median or distribution target from repeated samples | Robust length | Steady gains over single-sample labels | Several | Needs model internals |
| **TIE** (Zheng et al., 2026) | Predictor + log-t fit | Distribution | 2.31x lower per-token latency | LMSYS, Alpaca, Qwen3 | Reports generalization across datasets and models |

Notes:
- **Andes** (Liu et al., 2024) schedules for QoE and is not a length predictor.
- **"Jumping the Line"** (2025-26) shows that users can game length predictors, for example cutting predicted lengths by up to 83%. This matters only if users have a reason to exploit the estimate.
- The **hidden-state methods are the most accurate** of these approaches. We cannot use them, because closed models behind OpenRouter expose no internals. The black-box options are a proxy encoder on the prompt (S3, SSJF, LTR) or features plus gradient boosting.

## 3. Cost-aware routing

- **FrugalGPT** (Chen et al., 2023): an LLM cascade with a learned scorer. Matches GPT-4 at up to 98% lower cost. Cost is computed from realized tokens, not predicted.
- **Hybrid LLM** (Ding et al., ICLR 2024): a DeBERTa router predicts the quality gap between a small and a large model and cuts calls to the large model by up to ~40% without quality loss.
- **RouteLLM** (Ong et al., 2024): routers learned from preference data (matrix factorization, BERT, causal LLM). Over 2x cost savings. Cost is treated as the share of calls sent to the strong model, so output length is not modeled.
- **RouterBench** (Hu et al., 2024): about 405K inference results across 11 models, with cost from actual token counts. Useful as **free training data for per-model output lengths**.
- **CARROT** (Somerstep et al., 2025): **predicts both accuracy and cost (output tokens) per model** from the prompt with a simple estimator, then routes on a chosen cost/quality trade-off. Comes with the SPROUT dataset. This is the closest match to our problem. Its finding: cost is easier to predict than quality, and a shared encoder with per-model heads works well.
- **ParetoBandit** (2026): a contextual-bandit router that enforces dollar budgets online over a ~530x price range. Useful if we later need hard budgets.
- **Cross-attention routing** ("One Head, Many Models", 2025): one network predicts quality and generation cost for many models.

## 4. Reasoning-token prediction

- **TALE** (Han et al., ACL Findings 2025): an LLM estimates a token budget zero-shot and that budget goes into the prompt. Shows reasoning length depends strongly on question difficulty and can be compressed.
- **SelfBudgeter** (2025): the model is trained to state its own budget first and then stick to it. This works because the model is trained to follow the budget, not because it predicts well.
- **Budget Guidance** (2025): a light predictor reads hidden states and outputs a **Gamma distribution over remaining thinking length**. It predicts accurately and reflects difficulty and instruction type.
- **Real-time progress prediction** (Raaschou-Jensen et al., 2025): a progress fraction predicted during reasoning reaches 0.161 MAE on math. Progress labels are inherently ambiguous because remaining length varies from run to run.
- **L1 / LCPO** (Aggarwal & Welleck, 2025): trains the model to obey a length target. Controlling length is easier than predicting it.
- **Test-time compute survey** (2025): reports that Claude's observed thinking length differs from the requested budget. **The `reasoning.effort` or `max_tokens` setting is the strongest single feature, and it is also an upper bound.**

Practical point: OpenRouter returns `usage.completion_tokens` and `reasoning_tokens` for each request, so we can log labels at no cost. Reasoning tokens vary far more than visible output, often with a per-prompt CV above 0.5. For them, predict quantiles per model and effort level, not exact counts.

## 5. Generalization: per-model vs cross-model

- Every black-box proxy above (S3, SSJF, TetriInfer, LTR) is **trained per target model**. LTR notes a drop when moved to another dataset.
- Response length is mostly **prompt-driven**: task type, requested format, "be brief" instructions, code vs. prose. A smaller part is **model-driven**, a verbosity factor that can differ 3-5x between models on the same prompt. Separating these two parts is how CARROT and the multi-model routers generalize: one shared prompt encoder plus a model embedding or per-model head.
- **Recommendation: one pooled model** with features (model id, family, provider, model verbosity prior) beats separate per-model models when most models have few samples, which is the long tail on OpenRouter. Per-model models only win for the few heavily used models with several thousand samples each.

## 6. Realistic accuracy

From the literature, extrapolated to black-box, multi-model logs:
- **Ranking:** Kendall tau around **0.5-0.6**.
- **Coarse buckets** (e.g. <100, 100-300, 300-1K, 1K-4K, >4K): **60-75%** exact-bucket accuracy, over 90% within one bucket. The 98% from S3 comes from an easy setting and is unlikely to hold here.
- **Point estimate:** MAE around 30-50% of mean length, and the error is dominated by the tail.
- **Reasoning tokens:** worse. Aim for **calibrated P50/P90 intervals**, e.g. about 80% of true values under P90, not low MAE.
- **Cost:** errors scale with output price. For expensive models, predicting P90 and capping with `max_tokens` is the safest guarantee.

## 7. Recommended plan (thousands to tens of thousands of logged requests)

1. **Baseline (day 1):** look up empirical P50/P90 of output and reasoning tokens per (model, reasoning effort, coarse task type), falling back model → family → global. Use hierarchical shrinkage for models with little data. Add the hard upper bound from `max_tokens`.
2. **Main model:** **LightGBM quantile regression on log(output tokens)**, pooled across models. Features:
   - model id, family, model verbosity prior (its mean log length)
   - prompt and system tokens, turn count
   - max_tokens, reasoning effort, temperature, tools / JSON mode
   - keyword flags (e.g. "code", "list", "summarize", "brief", "explain in detail")
   - optional: a small sentence embedding (e.g. MiniLM / bge-small, PCA to about 32 dimensions)

   Train separate quantile models for visible and reasoning tokens.
3. **Evaluate:** MAE on log scale, bucket accuracy, Kendall tau, interval coverage, and **dollar error per request**. Use a time-based train/test split.
4. **Later, only if the gain justifies it:** fine-tune a DistilBERT/ModernBERT encoder with per-model heads (CARROT / LTR style) once there are over 50K rows. Consider extra training data from RouterBench / SPROUT.

## References

- S3: https://arxiv.org/abs/2306.06000
- Response Length Perception: https://arxiv.org/abs/2305.13144
- SSJF / proxy model: https://arxiv.org/abs/2404.08509
- μ-Serve: https://www.usenix.org/conference/atc24/presentation/qiu
- TetriInfer: https://arxiv.org/abs/2401.11181
- LTR scheduling: https://arxiv.org/abs/2408.15792 ; https://haoailab.com/blogs/vllm-ltr/
- TRAIL: https://arxiv.org/abs/2410.01035
- Andes: https://arxiv.org/abs/2404.16283
- EGTP / ForeLen: https://arxiv.org/abs/2602.11812
- ProD (heavy-tailed): https://arxiv.org/abs/2604.07931
- TIE (uncertainty-aware): https://arxiv.org/abs/2604.00499
- Entropy Is Not Enough: https://arxiv.org/html/2608.15592
- Jumping the Line: https://arxiv.org/html/2610.03430v1
- Prompt-Aware Scheduling: https://arxiv.org/html/2510.03243v2
- FrugalGPT: https://arxiv.org/abs/2305.05176
- Hybrid LLM: https://arxiv.org/abs/2404.14618
- RouteLLM: https://arxiv.org/abs/2406.18665
- RouterBench: https://arxiv.org/abs/2403.12031
- CARROT: https://arxiv.org/abs/2502.03261 ; https://openreview.net/forum?id=xEBOy2ze1U
- ParetoBandit: https://arxiv.org/abs/2604.00136
- TALE: https://arxiv.org/abs/2412.18547
- SelfBudgeter: https://arxiv.org/abs/2505.11274
- Budget Guidance: https://arxiv.org/abs/2506.13752
- Progress prediction in reasoning models: https://arxiv.org/abs/2506.23274
- L1 / LCPO: https://arxiv.org/abs/2503.04697
- Test-time compute survey: https://arxiv.org/abs/2507.02076
- LLM inference scheduling survey: https://www.techrxiv.org/doi/10.36227/techrxiv.176238087.79673350
