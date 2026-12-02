# 02 — Request Understanding (task, language, difficulty, needs)

Researched 2026-12-02. Goal: characterize each request in <20 ms on CPU, with no paid call by default, so the router can pick the cheapest suitable OpenRouter model.

## 1. Taxonomies in the field

| Source | Labels | Notes |
|---|---|---|
| Arch-Router ([arXiv 2506.16655](https://arxiv.org/html/2506.16655v1)) | Two levels: **Domain** (legal, finance, healthcare…) × **Action** (summarization, code generation…) | Qwen2.5-1.5B, ~93% accuracy; falls back to the domain when no action matches. Good pattern, too heavy for 20 ms. |
| RouterBench ([arXiv 2403.12031](https://arxiv.org/html/2403.12031v2), [HF dataset](https://huggingface.co/datasets/withmartian/routerbench)) | knowledge (MMLU), commonsense (HellaSwag, Winogrande, ARC), math (GSM8K), code (MBPP), conversation (MT-Bench), RAG | Offline eval only (dated models). |
| LMArena ([categories](https://arena.ai/blog/arena-category)) | Hard Prompts, Coding, Math, Creative Writing, Instruction Following, Longer Query, Multi-turn, per-language, Expert, occupational | Public per-model Elo per category. |
| Artificial Analysis ([index](https://artificialanalysis.ai/evaluations/artificial-analysis-intelligence-index)) | Intelligence Index v5 = 9 evals across knowledge work, coding (Terminal-Bench, FrontierCode), science, general knowledge. Plus tags: Coding, Math, Agentic, Tool Use, Long Context, Instruction Following, Multimodal… | Best per-model coding/agentic/long-context scores. |
| OpenRouter ([models API `category`](https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties)) | programming, roleplay, marketing, marketing/seo, technology, science, translation, legal, finance, health, trivia, academia | Usage ranking, not quality; a useful prior. |
| NVIDIA classifier (below) | Open QA, Closed QA, Summarization, Text Gen, Code Gen, Chatbot, Classification, Rewrite, Brainstorming, Extraction, Other | Has a ready-made model. |

### Proposed taxonomy (13 task types)

The table maps each task type to the public scores it can use.

| # | task_type | Score sources |
|---|---|---|
| 1 | `code_gen` | AA Coding Index, LMArena Coding, OR `programming` |
| 2 | `code_review_debug` | AA Coding (Terminal-Bench), LMArena Coding |
| 3 | `security` | AA Coding plus a manual allow-list (refusal behaviour matters) |
| 4 | `math_reasoning` | AA Math/Science, LMArena Math |
| 5 | `extraction_json` | AA Instruction Following, plus supported `structured_outputs` |
| 6 | `summarization` | AA Long Context, LMArena Longer Query |
| 7 | `translation` | LMArena per-language, OR `translation` |
| 8 | `classification` | cheapest model with Instruction Following ≥ threshold |
| 9 | `creative_writing` | LMArena Creative Writing, OR `roleplay`/`marketing` |
| 10 | `qa_knowledge` | AA Omniscience/knowledge, OR `trivia`/`science`/`academia` |
| 11 | `agentic_tool_use` | AA Agentic/Tool Use, plus supported `tools` |
| 12 | `long_doc_analysis` | AA Long Context, plus context_length |
| 13 | `chat_other` | LMArena overall |

Add an optional **domain** tag (legal, finance, health, science, general), following Arch-Router, so the router can use OR's domain categories.

## 2. Difficulty estimation

- **LMArena Hard Prompts** ([lmsys blog](https://www.lmsys.org/blog/2024-05-17-category-hard/), [Arena-Hard](https://www.lmsys.org/blog/2024-04-19-arena-hard/)) uses 7 binary criteria: specificity, domain knowledge, complexity, problem-solving, creativity, technical accuracy, real-world application. An LLM judge counts how many apply (0–7); a prompt is "hard" at ≥6, which covers about 20% of prompts. The newer [Arena Expert](https://arena.ai/blog/arena-expert) tag flags expert-level prompts: about 3.8% of prompts are both expert and hard. **We should reuse these 7 criteria as the JSON fields of the LLM-classifier option.**
- **NVIDIA prompt-task-and-complexity-classifier** ([HF](https://huggingface.co/nvidia/prompt-task-and-complexity-classifier)):
  - Model: DeBERTa-v3-base, ~0.2B params (~700 MB fp32, ~180 MB int8 ONNX). Trained on 4,024 English prompts.
  - Outputs: the 11 task types plus 6 dimensions (creativity, reasoning, contextual knowledge, domain knowledge, constraints, number of few-shots).
  - Overall score = `0.35·creativity + 0.25·reasoning + 0.15·constraints + 0.15·domain + 0.05·context + 0.05·few-shots`.
  - Caveats: English only; NVIDIA Open Model License; ~40–100 ms on CPU at 512 tokens (estimate). Best as a **teacher that labels data** for a smaller model.
- **Papers.**
  - [RouteLLM](https://arxiv.org/html/2406.18665v3): matrix factorization and BERT routers trained on preference data. BERT needs augmented data to beat random routing.
  - [Routing survey, TMLR 2026](https://arxiv.org/html/2603.04445v3) ([list](https://github.com/ymoslem/awesome-llm-routing-cascading)): covers BEST-Route (DeBERTa-v3-small multi-head), the vLLM Semantic Router (ModernBERT reason / no-reason), EmbedLLM and kNN correctness predictors.
  - Takeaway: difficulty works better as "P(cheap model succeeds)" than as an abstract score.
- **Heuristic signals for v0** (each <1 ms):
  - size: token count (tiktoken `o200k_base`), number of code blocks, lines of code, number of files/paths;
  - task words: imperative verbs, words like "prove/optimize/refactor/architecture/concurrency/race", numbered constraint lists ("must", "exactly", "without"), few-shot examples;
  - the system prompt and the `tools` array;
  - for Claude Code sub-tasks: tool count, prior-turn length, stack traces.
- Map these to `difficulty ∈ {trivial, easy, medium, hard, expert}`.

## 3. Language identification

**Natural language**

| Lib | Size | Speed | Accuracy | Pick |
|---|---|---|---|---|
| fastText `lid.176.bin` / `.ftz` ([survey](https://modelpredict.com/language-identification-survey)) | 126 MB / 0.9 MB | ~110k sentences/s; ~0.01 ms | best: 98.3% Tatoeba, 80% subtitles (ftz: 96.8%) | **Yes**, via `fast-langdetect==1.2.0` (bundles the lite model, numpy2-safe) |
| lingua-py `lingua-language-detector==2.2.0` ([repo](https://github.com/pemistahl/lingua-py)) | ~100 MB high / ~1 GB loaded in high-accuracy mode for all languages; low mode much less | Rust core, roughly CLD3-class when multi-threaded | best on single words and word pairs | Fallback for <20 chars; restrict to ~15 languages to cut memory |
| gcld3 3.0.13 | 1.5 MB | fast | 87% | No (unmaintained since 2020, build pain) |
| langdetect 1.0.9 | 69 MB | ~1000× slower | 92% | No (non-deterministic, slow) |

Strategy:
- Strip code blocks and paths before running lang-ID.
- If fewer than ~4 words are left, default to `en`.
- Use the Unicode-script check (Devanagari → hi, Han → zh, etc.) as a free first pass.

**Programming language** (layered, cheapest first)
1. Code-fence tags (`` ```rust ``) and file extensions in paths (`.py`, `.tsx`, `.sql`) — highest precision, and very common in Claude Code prompts.
2. Shebangs/keywords via ~25 regex signatures (`fn main`/`impl` → Rust, `SELECT … FROM` → SQL, `interface X {`/`: string` → TS, `def`/`import x as` → Python), in the style of [GitHub Linguist heuristics](https://github.com/github-linguist/linguist/blob/main/lib/linguist/heuristics.yml).
3. Fallback: `pygments==2.21.0` `guess_lexer` (pure Python, a few ms, mediocre).
4. Skip `guesslang` 2.2.1 ([docs](https://guesslang.readthedocs.io/en/stable/)). It is 93.45% accurate over 54 languages, but it depends on TensorFlow (~500 MB), has been unmaintained since 2021, and runs ~50 ms+.

## 4. Classifier ladder

| Ver | Method | Latency (CPU) | Expected accuracy | Notes |
|---|---|---|---|---|
| v0 | Regex/keyword rules + heuristics + request metadata (`tools`, `response_format`, image/audio parts, `max_tokens`) | <1 ms | ~70–80% on task type (estimate); capabilities are ~100% because they come from the request body | Ship first. Capabilities and context size need **no ML**. |
| v1 | **Static embeddings + logistic regression / kNN**: `model2vec==0.11.0` (e.g. `minishlab/potion-base-8M`, ~30 MB, multilingual `potion-multilingual-128M`) or `sentence-transformers/static-retrieval-mrl-en-v1` (~107k sentences/s on CPU, [HF blog](https://huggingface.co/blog/static-embeddings)) + `scikit-learn==1.9.1` | ~0.1–1 ms | ~85–90% on intent tasks (estimate) | **Recommended default.** Label ~5–20k logged prompts with the NVIDIA model or an LLM. kNN also yields "which model succeeded on similar prompts". |
| v1b | MiniLM-L6 (`all-MiniLM-L6-v2`, 22M params, ONNX int8 via `onnxruntime==1.32.0`) + LR | ~3–8 ms @128 tokens | +2–4 points over static | Use if v1 plateaus. |
| v2 | Fine-tuned ModernBERT-base or DeBERTa-v3-small, multi-head (task, difficulty, domain), ONNX int8, truncated to 256 tokens | ~10–25 ms | ~90–95% | Same design as vLLM Semantic Router / BEST-Route; `setfit==1.2.0` or HF Trainer. |
| opt | LLM-as-classifier (~$0.05/M model) with a strict JSON schema: `{task_type, domain, prog_lang, nat_lang, difficulty_1_5, hard_criteria:[7 bools], needs_reasoning, est_output_tokens}` | 200–800 ms network | highest on ambiguous prompts | Cost ≈ 600 in + 80 out tokens ≈ $0.00004/request. Only call when the v1 confidence is below 0.6, or run it async to build labels. |

**Rule-based fields (no classifier needed)**
- `required_context` = `tiktoken` count of all messages + tools JSON + requested `max_tokens`, times a 1.1 safety margin.
- `vision` = any `image_url` part; `audio` = `input_audio` part.
- `tools` = non-empty `tools`.
- `json_mode` = `response_format` set, or the prompt contains "return JSON" / a schema.
- Output-length estimate: `max_tokens` if set. Otherwise a per-task prior (classification ~20, extraction ~300, code_gen ~1.5k, long_doc ~1k), tuned from logs.
- Filter candidates with OpenRouter `supported_parameters` (`tools`, `response_format`, `structured_outputs`) and `architecture.input_modalities`.

## Recommendation

1. **v0 now:** metadata capabilities, tiktoken context, regex/fence programming-language detection, `fast-langdetect` with a script pre-check, keyword task rules, and heuristic difficulty.
2. **v1:** `model2vec` potion + logistic regression on 13 task types and 5 difficulty buckets, trained on logged Claude Code sub-tasks. Labels come from the NVIDIA classifier plus a cheap LLM scoring the 7 Arena criteria. The whole stack stays well under 5 ms on CPU.
3. Gate the cheap LLM classifier on low confidence. Later, upgrade to a ModernBERT/DeBERTa-small multi-head (v2) that predicts **P(success | cheap tier)** rather than abstract difficulty.
