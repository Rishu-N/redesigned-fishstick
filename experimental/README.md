# Experimental: predicting tokens and cost per request

Goal: before sending a request, estimate how many output (and reasoning) tokens a given model will produce, and therefore what the request will cost. The estimate is used to:

1. Pick the cheapest suitable model for `delegate`.
2. Enforce budgets with a tight upper bound instead of assuming worst-case `max_tokens`.
3. Tell Claude "this will cost about $X" up front.

The detailed research is in [`research/`](research/):

| Report | Topic |
|---|---|
| [01-literature.md](research/01-literature.md) | Output-length prediction and cost-aware routing papers; realistic accuracy |
| [02-features-and-models.md](research/02-features-and-models.md) | Features, embeddings (and their privacy risk), model choices, evaluation |
| [03-openrouter-usage-apis.md](research/03-openrouter-usage-apis.md) | What OpenRouter reports: `usage`, `/generation`, `/key`, tokenizers, pricing |
| [04-data-and-budgets.md](research/04-data-and-budgets.md) | Logging schema, privacy, task labels, budget windows, when to train |

## What the research agrees on

- **Output length is a distribution, not a number.** The same prompt on the same model can vary by about 20% or more, with heavy tails. Reasoning tokens vary even more. So predict **P50 and P90**, not one figure. Cost is derived from predicted tokens × live price, never predicted directly.
- **The model and the task type carry most of the signal.** Model id/family, reasoning effort, `max_tokens`, task category and input size beat fancy text features at our scale. One model's output can be 10–100x longer than another's for the same prompt.
- **Only black-box approaches work behind OpenRouter.** We can't see model internals.
  - Prompt-only proxies (S3, SSJF/μ-Serve, learning-to-rank, CARROT) reach a Kendall τ of about 0.5–0.6 and 60–75% accuracy on coarse length buckets (more than 90% within one bucket).
  - Point estimates are typically 30–50% off.
- **With little data per model, one shared model beats separate per-model ones.** That means a single model with model/family/price features, plus per-model "verbosity" priors shrunk towards the family and global averages (empirical Bayes).
- **Embeddings are optional and risky.** vec2text-style attacks can turn embeddings back into text. If used, compute them on the fly from a small local model (bge-small / MiniLM, about 10 ms on CPU) and **don't store them**, or store only a 16–32-dimension projection with a secret seed. The server stores none today.
- **Upper bounds need calibration.** Use split-conformal calibration on the P90 per model family, adapted over time, and capped at `max_tokens`. That gives a cost bound with guaranteed coverage for budget checks.

## Roadmap

| Phase | When | What | Ship if |
|---|---|---|---|
| 0. Collect | **now (done)** | The server logs one `request_log` row per upstream call: features, labels, price snapshot, keyed prompt hash. No prompts or outputs. Claude can pass `task_type` to `delegate`/`chat` for free labels. | — |
| 1. Baseline | ~1–2k rows | P50/P90 lookup tables per (model, task category), falling back to model → family → global, with shrinkage. [`cost_model/baseline.py`](cost_model/baseline.py) | It beats the worst-case `max_tokens` estimate; then use it in `estimate_cost` |
| 2. GBM | 5–10k rows, ≥5 models, ≥4 weeks | LightGBM quantile regression on `log1p(completion_tokens)`, shared across all models. Two-stage for reasoning tokens (are there any, then how many). Conformal P90. | ≥15% lower MAE on log tokens than phase 1 on the latest week; P90 coverage ≥0.88 per family; over-reservation ≤3x |
| 3. Text features | ≥50k rows | Embedding computed at request time (not stored), or a fine-tuned small encoder | It clearly beats phase 2 |
| Bootstrap | any time | Pre-train priors on public routing data (RouterBench, about 405k results; SPROUT), or probe each new model with about 50 fixed prompts | — |

Metrics (time-based split, reported per model family):
- MAE on `log1p(tokens)`, also shown as its exp ("typically off by ×1.4")
- Pinball loss
- Cost MAPE and the ratio of total predicted to total actual cost
- P90 coverage
- Mean over-reservation
- Spearman ρ

## Tools

```bash
# 1. Export the training set: column allowlist, pseudonymous key ids, hour-rounded timestamps
python experimental/cost_model/export.py --db python/data/router.db --out experimental/data/requests.csv

# 2. Fit and evaluate the phase-1 baseline (stdlib only). It writes a JSON table the server could load.
python experimental/cost_model/baseline.py experimental/data/requests.csv --out experimental/data/baseline.json

# Try the pipeline before real data exists:
python experimental/cost_model/synthetic.py --rows 3000 --out experimental/data/synthetic.csv
python experimental/cost_model/baseline.py experimental/data/synthetic.csv
```

`experimental/data/` is git-ignored. Exported data stays on your machine.
