# Routing: pick the best model for each request

**Goal:** cut total token spend by **at least 10%** compared with sending everything to the reference model (Claude Sonnet), with no noticeable loss in quality.

**Ordering rule:** cost first, then fit to the task. Formally: *among the models that can handle the request and whose quality for this task and difficulty clears a bar, pick the cheapest.* (The research calls this the constrained form of the usual "quality − λ·cost" trade-off.)

## Research

| Report | Takeaways |
|---|---|
| [01-routing-frontier](research/01-routing-frontier.md) | See below |
| [02-request-understanding](research/02-request-understanding.md) | See below |
| [03-eval-data-and-judging](research/03-eval-data-and-judging.md) | See below |
| [04-capability-data-sources](research/04-capability-data-sources.md) | See below |

**01, routing frontier**
- Published routers claim 85–98% cost cuts at 95–97% of top-model quality. These are benchmark figures, not live traffic.
- A 2025 study found that simple kNN routers match complex learned ones.
- Only routers that describe each model as a vector or a text profile carry over to new models.
- Our v0 rules should reach 10% on their own, just by moving the easy extraction, summarization and translation traffic to cheap models.

**02, request understanding**
- A taxonomy of 13–15 task types that maps onto public leaderboards.
- Difficulty comes from LMArena's 7 "hard prompt" criteria.
- `fast-langdetect` detects natural languages; fence tags, regex and pygments detect code.
- Classifier ladder: rules now, then `model2vec` embeddings with logistic regression or kNN, then a small fine-tuned encoder. A ~$0.00004 LLM classifier is the fallback when the classifier isn't confident.

**03, eval data and judging**
- About 40–50% of prompts can be graded automatically (tests, exact match, chrF).
- The rest are judged pairwise against Sonnet, in both answer orders, by a jury of 3 cheap non-Anthropic judges. Split verdicts go to one stronger judge.
- The label is "win or tie vs Sonnet", with a Wilson lower bound.
- 500 prompts cost about $10–15. OpenRouter's Batch API halves that, but check each `:batch` price.

**04, capability data sources**
- LMArena's HF dataset and Epoch AI's benchmark zip are free (CC-BY), refreshed daily or weekly, and cover most tasks.
- Artificial Analysis now needs an API key.
- OpenRouter rankings measure usage, not quality.
- Only 179 of 469 OpenRouter models have a `hugging_face_id`, so we need an alias table.
- Models with no scores inherit from their family or predecessor, else run a quick probe eval.

## What's built (v0, live in the server)

`python/app/router.py`, exposed through:
- `delegate` (when `model` is omitted or `"auto"`)
- `chat(model="auto")`
- the dry-run MCP tool `route_request`
- `POST /v1/route`
- `POST /v1/chat/completions` with `"model": "auto"`

1. **Profile** (rules, under 1 ms):
   - Input modalities, read from the content parts.
   - Task, one of 15: code_gen, code_review, security, math, reasoning, extract, summarize, translate, classify, rewrite, creative, qa, long_context, agentic, other.
   - Programming language (regex on syntax and fences) and natural language (Unicode script, plus an English stop-word check).
   - Difficulty: easy, medium or hard, from keywords, size, number of requirements and task type.
   - Input and output size estimates.

   Claude can pass `task_type` and `difficulty` to skip the guessing, which gives better routing and free labels.
2. **Hard filters:**
   - modalities in and out
   - context window ≥ 1.1 × (input + output)
   - tools and JSON mode when needed
   - excludes the meta-router, free models (they have strict upstream rate limits and may log prompts; `ROUTER_ALLOW_FREE=true` to include them) and media generators for text tasks
3. **Quality bar:** easy 0.55, medium 0.70, hard 0.85. Security, agentic, math, reasoning and code-review tasks get a small bump.
   - Each model's score per task comes from its tier (frontier 0.92, balanced 0.78, budget 0.62), adjusted for reasoning ability and non-Latin languages.
   - Admin overrides in `ShortlistEntry.scores` replace those defaults. That is where eval results get plugged in.
4. **Choice:** the cheapest model that clears the bar, using estimated tokens × live price. If no model clears it, the strongest one, flagged in the reason.

**Savings measurement** (the ≥10% target):
- Every logged call stores `reference_cost_usd`: the same prompt and completion tokens priced at `REFERENCE_MODEL`.
- `get_budget` and `GET /v1/usage` report saved USD and saved % per day, week and month.
- Caveat: this assumes the reference model would have used the same number of tokens. The quality side is checked with re-judging (phase 3).

## Roadmap

| Phase | Trigger | Work | Success check |
|---|---|---|---|
| **v0 rules** | done | As above | `saved_pct` ≥ 10% over a week of real `delegate` traffic |
| **v0.5 public priors** | next | A daily job builds `capabilities.json` from the LMArena HF dataset and the Epoch benchmark zip. It turns per-task percentiles among OpenRouter models into a 0–1 score with a confidence, joins via an alias table, and feeds `ShortlistEntry.scores` with `score − 0.15·(1 − confidence)`. | Router picks change sensibly; no quality complaints |
| **v1 own labels** | ~$5–15 of eval runs | Run [`datagen/eval_pipeline.py`](datagen/eval_pipeline.py) on stratified prompts: seed set, then about 500 from arena-hard-auto (Apache-2.0), MMLU-Pro, FLORES+ and anonymised delegate traffic. Scores are Wilson lower bounds of win/tie vs Sonnet, written to `router_scores.json`, blended with the public priors. | Each (task, difficulty) cell has ≥15 judged prompts; chosen models hold win/tie ≥ 0.85 |
| **v1.5 better understanding** | ≥1k logged requests | Swap the rule classifier for `model2vec` embeddings with logistic regression, trained on cheap-LLM labels. Add fast-langdetect. Add kNN over judged examples, using similar past prompts to decide which cheap model is good enough. | Task accuracy ≥ 85% on a labelled sample; routing savings up with no win-rate drop |
| **v2 learned router** | ≥10k judged/logged rows | Per-model quality heads (win probability vs reference) plus the cost predictor from `../cost_model`. Models are represented by descriptor vectors, so new models work. Online updates. | Beats v1 on savings at equal non-inferiority |
| **Always on** | — | Re-judge 2–3% of live calls against Sonnet to catch drift. New models start with family priors, then a 20–40 prompt probe (about $0.50), then ≤2% exploration traffic. | Alerts when a cell's win/tie drops below the bar |

## Making test data

```bash
cd experimental/routing/datagen
PY=../../../python/.venv/bin/python
$PY eval_pipeline.py plan                      # cost estimate, no calls (the 24 seed prompts come to about $4.40)
OPENROUTER_API_KEY_FILE=../../../python/secrets/openrouter_api_key \
  $PY eval_pipeline.py generate --max-usd 2    # answers from 6 candidates and Sonnet (cached; re-runs fill gaps)
OPENROUTER_API_KEY_FILE=../../../python/secrets/openrouter_api_key \
  $PY eval_pipeline.py judge --max-usd 5       # jury of 3 non-Anthropic judges, both orders; split votes escalate
$PY eval_pipeline.py score                     # writes experimental/data/router_scores.json
```

`router_scores.json` holds `{model: {task: score}}`. Put those values into each model's `scores` in the admin config (`PUT /admin/api/config`) and the router uses them straight away.

Bias controls built in:
- Judges never share a provider with the reference.
- Every pair is judged in both orders; a judge that flips with the order counts as a tie.
- The prompt tells judges not to reward length.
- Gold answers are given to the judge where they exist.

Still to do:
- Executable grading, such as unit tests for code and exact match for math.
- A length-controlled win rate.
- A Bradley–Terry fit across cells.
- Batch-API mode for about 50% cheaper runs.
