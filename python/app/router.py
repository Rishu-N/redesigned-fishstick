"""v0 model router: cost first, then fit to the task.

1. Profile the request (modalities, task kind, programming/natural language, difficulty, size) with cheap rules.
2. Hard filters: input/output modalities, context window, tool/JSON support.
3. Quality bar: each model has a per-task score (0-1). Defaults come from its tier; the admin can override per task
   (`ShortlistEntry.scores`). The bar rises with difficulty.
4. Among models that clear the bar, pick the one with the lowest estimated cost. If none clear it, pick the best scorer.

Learned versions (kNN over judged examples, then a trained router) replace step 3's scores; see branch experiment/model-routing.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

from .catalog import Catalog, ModelInfo

TaskKind = Literal["code_gen", "code_review", "security", "math", "reasoning", "extract", "summarize", "translate",
                   "classify", "rewrite", "creative", "qa", "long_context", "agentic", "other"]
Difficulty = Literal["easy", "medium", "hard"]

TIER_QUALITY = {"frontier": 0.92, "balanced": 0.78, "budget": 0.62, "free": 0.5, "media": 0.5, "router": 0.0}
BAR = {"easy": 0.55, "medium": 0.7, "hard": 0.85}
# Tasks where mistakes are costly or subtle need a higher bar than their difficulty alone suggests.
TASK_BAR_BONUS = {"security": 0.07, "code_review": 0.03, "math": 0.03, "reasoning": 0.03, "agentic": 0.05}
# Typical output length per task (tokens) for cost estimates until the learned predictor exists.
TYPICAL_OUTPUT = {"code_gen": 600, "code_review": 450, "security": 500, "math": 500, "reasoning": 500, "extract": 200,
                  "summarize": 250, "translate": 0, "classify": 20, "rewrite": 0, "creative": 500, "qa": 300,
                  "long_context": 400, "agentic": 600, "other": 350}  # 0 = proportional to input

# ---------------------------------------------------------------------------------------------- request profiling
_TASK_RULES: list[tuple[TaskKind, re.Pattern[str]]] = [
    ("security", re.compile(r"\b(vulnerab|exploit|cve-|xss|sql injection|csrf|ssrf|pentest|malware|threat model|"
                            r"privilege escalation|security (review|audit)|owasp|reverse engineer)")),
    ("code_review", re.compile(r"\b(review|debug|fix (this|the) bug|why does (this|my) code|refactor|stack ?trace|"
                               r"traceback|error:)")),
    ("code_gen", re.compile(r"\b(write|implement|create|generate) (a |an |the )?(function|class|script|test|module|"
                            r"endpoint|query|regex|component|program)|unit tests?\b")),
    ("math", re.compile(r"\b(prove|proof|integral|derivative|equation|theorem|probability|solve for)\b")),
    ("translate", re.compile(r"\btranslat")),
    ("summarize", re.compile(r"\b(summari[sz]e|tl;?dr|key points|condense)")),
    ("extract", re.compile(r"\b(extract|parse|pull out|to json|fields? from)")),
    ("classify", re.compile(r"\b(classify|categori[sz]e|label|sentiment|which category)")),
    ("rewrite", re.compile(r"\b(rewrite|rephrase|reformat|proofread|fix (the )?grammar|make (it|this) (shorter|clearer))")),
    ("creative", re.compile(r"\b(story|poem|slogan|lyrics|tagline|brainstorm)")),
    ("reasoning", re.compile(r"\b(plan|design|architect|trade-?offs?|compare|evaluate|step by step|analy[sz]e)")),
]
_HARD_SIGNALS = re.compile(
    r"\b(complex|tricky|subtle|edge cases?|concurren|race condition|distributed|optimi[sz]e|performance|prove|"
    r"formal|architecture|security|exploit|scal(e|ability)|deadlock|memory leak|production|rigorous)")
_EASY_SIGNALS = re.compile(r"\b(simple|quick|short|brief|just|only|basic|one[- ]liner|small)")

_CODE_LANGS = {
    "python": r"\bdef \w+\(|\bimport \w+|\bself\.|\.py\b|```python",
    "typescript": r"\binterface \w+|: string\b|\bconst \w+: |\.tsx?\b|```(ts|typescript)",
    "javascript": r"\bfunction \w+\(|=> \{|console\.log|\.jsx?\b|```(js|javascript)",
    "rust": r"\bfn \w+\(|\blet mut\b|\bimpl\b|::new\(|```rust",
    "go": r"\bfunc \w+\(|\bpackage main\b|:= |```go",
    "java": r"\bpublic (static )?(class|void)\b|System\.out|```java",
    "c/c++": r"#include\s*<|\bstd::|\bprintf\(|```(c|cpp|c\+\+)",
    "sql": r"\bselect\b.{1,200}\bfrom\b|\binsert into\b|\bcreate table\b|```sql",
    "shell": r"^\s*\$ |\b(sudo|chmod|grep|curl) |```(bash|sh|zsh)",
}
_SCRIPTS = [("zh/ja", r"[一-鿿぀-ヿ]"), ("ko", r"[가-힯]"), ("hi/mr", r"[ऀ-ॿ]"),
            ("ar", r"[؀-ۿ]"), ("ru/uk", r"[Ѐ-ӿ]"), ("he", r"[֐-׿]"),
            ("th", r"[฀-๿]"), ("el", r"[Ͱ-Ͽ]")]


class RequestProfile(BaseModel):
    task: TaskKind
    difficulty: Difficulty
    programming_language: str | None
    natural_language: str = Field(description="'en', 'non-en-latin' or a script code like 'zh/ja'")
    input_modalities: list[str]
    output_modalities: list[str]
    est_input_tokens: int
    est_output_tokens: int
    needs_tools: bool
    needs_json: bool
    signals: list[str] = Field(description="Why the profile looks like this (for debugging/tuning)")


def _text_and_modalities(messages: list[dict]) -> tuple[str, set[str]]:
    texts, mods = [], {"text"}
    kinds = {"image_url": "image", "file": "file", "input_audio": "audio", "video_url": "video"}
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict):
                    if p.get("type") == "text":
                        texts.append(str(p.get("text", "")))
                    elif p.get("type") in kinds:
                        mods.add(kinds[p["type"]])
    return "\n".join(texts), mods


def profile_request(messages: list[dict], *, task_hint: TaskKind | None = None, difficulty_hint: Difficulty | None = None,
                    output_modalities: list[str] | None = None, needs_tools: bool = False, needs_json: bool = False,
                    max_tokens: int | None = None) -> RequestProfile:
    text, in_mods = _text_and_modalities(messages)
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), {})
    instruction, _ = _text_and_modalities([last_user])
    head = instruction[:1500].lower()
    signals: list[str] = []
    est_in = max(1, len(text) // 4)

    # task
    task: TaskKind = "other"
    if task_hint is not None:
        task = task_hint
        signals.append(f"task from caller: {task_hint}")
    else:
        for kind, pattern in _TASK_RULES:
            if pattern.search(head):
                if kind == "code_review" and "```" not in text and not re.search(r"\b(code|function|bug)\b", head):
                    continue
                task = kind
                signals.append(f"task keyword -> {kind}")
                break
        if task == "other" and head.rstrip().endswith("?"):
            task = "qa"
        if est_in > 30_000 and task in ("other", "qa", "summarize", "extract"):
            signals.append(f"large input ({est_in} tokens) -> long_context")
            task = "long_context"

    # programming language (code fences / syntax)
    prog = next((lang for lang, pat in _CODE_LANGS.items() if re.search(pat, text, re.IGNORECASE | re.MULTILINE)), None)
    if prog:
        signals.append(f"code looks like {prog}")
        if task in ("other", "qa"):
            task = "code_gen"

    # natural language by script; latin text checked for common English words
    natural = next((code for code, pat in _SCRIPTS if len(re.findall(pat, instruction)) > 5), None)
    if natural is None:
        words = re.findall(r"[a-z']+", head)
        english = sum(w in {"the", "and", "to", "of", "is", "a", "in", "this", "for", "that", "with", "it"} for w in words)
        natural = "en" if not words or english / len(words) > 0.08 else "non-en-latin"
    if natural != "en":
        signals.append(f"natural language: {natural}")

    # difficulty
    if difficulty_hint:
        difficulty: Difficulty = difficulty_hint
        signals.append(f"difficulty from caller: {difficulty_hint}")
    else:
        score = 0
        hard_hits = {m.group(0) for m in _HARD_SIGNALS.finditer(head)}
        score += min(2, len(hard_hits))
        score += 1 if task in ("security", "math", "agentic") else 0
        score += 1 if est_in > 8000 else 0
        score += 1 if len(re.findall(r"^\s*(?:[-*]|\d+[.)])\s", instruction, re.MULTILINE)) >= 5 else 0  # many requirements
        score -= 1 if _EASY_SIGNALS.search(head) else 0
        score -= 1 if task in ("classify", "extract", "translate", "rewrite", "summarize") else 0
        difficulty = "hard" if score >= 3 else "medium" if score >= 1 else "easy"
        signals.append(f"difficulty score {score} -> {difficulty}" + (f" ({', '.join(sorted(hard_hits))})" if hard_hits else ""))

    typical = TYPICAL_OUTPUT.get(task, 350) or int(est_in * 1.1)
    est_out = min(typical * (2 if difficulty == "hard" else 1), max_tokens or 10**9)
    return RequestProfile(
        task=task, difficulty=difficulty, programming_language=prog, natural_language=natural,
        input_modalities=sorted(in_mods), output_modalities=output_modalities or ["text"],
        est_input_tokens=est_in, est_output_tokens=max(1, est_out),
        needs_tools=needs_tools, needs_json=needs_json, signals=signals,
    )


# ---------------------------------------------------------------------------------------------- scoring + choice
class Candidate(BaseModel):
    id: str
    quality: float
    est_cost_usd: float = Field(description="Typical cost (median output estimate); models are ranked by this")
    upper_cost_usd: float = Field(description="Pessimistic cost (upper output estimate); checked against limits")
    typical_output_tokens: int
    upper_output_tokens: int
    estimate_source: str = Field(description="'history' (your logs) or 'rules'")
    clears_bar: bool
    tier: str


# (model, profile) -> (typical_output_tokens, upper_output_tokens, source)
EstimateFn = Callable[[ModelInfo, "RequestProfile"], tuple[int, int, str]]


def rule_estimate(model: ModelInfo, profile: RequestProfile) -> tuple[int, int, str]:
    return profile.est_output_tokens, profile.est_output_tokens * 3, "rules"


class RouteDecision(BaseModel):
    model: str | None
    clears_bar: bool = Field(description="False when no enabled model is good enough; the choice is a best effort")
    reason: str
    profile: RequestProfile
    quality_bar: float
    est_cost_usd: float | None
    upper_cost_usd: float | None
    max_cost_usd: float | None = Field(description="Limit the upper estimate had to fit (remaining budget / per-request cap)")
    reference_model: str | None
    reference_est_cost_usd: float | None
    est_savings_pct: float | None
    candidates: list[Candidate] = Field(description="Ranked list walked top-down: qualifying (cheapest first), then the rest")
    excluded: dict[str, str] = Field(description="model -> why it was filtered out or skipped")


def quality(model: ModelInfo, profile: RequestProfile, overrides: dict[str, float]) -> float:
    """Per-task quality estimate in [0, 1]. Admin overrides win; otherwise tier prior + capability adjustments."""
    if profile.task in overrides:
        q = overrides[profile.task]
    else:
        q = TIER_QUALITY.get(model.tier, 0.5)
        if profile.task in ("math", "reasoning", "security") and model.capabilities.reasoning:
            q += 0.04
        if profile.natural_language not in ("en", "non-en-latin") and model.tier == "budget":
            q -= 0.05  # small models are weaker on non-Latin languages
    return max(0.0, min(1.0, q))


def estimate_cost(model: ModelInfo, input_tokens: int, output_tokens: int) -> float:
    p = model.pricing
    if p.input_per_mtok is None or p.output_per_mtok is None:
        return math.inf
    return (input_tokens * p.input_per_mtok + output_tokens * p.output_per_mtok) / 1e6


def _price_of(catalog: Catalog, model_id: str) -> tuple[float, float] | None:
    m = catalog.get(model_id)
    if m and m.pricing.input_per_mtok is not None and m.pricing.output_per_mtok is not None:
        return m.pricing.input_per_mtok, m.pricing.output_per_mtok
    c = next((c for c in catalog.all if c.id == model_id), None)
    if c and c.input_per_mtok is not None and c.output_per_mtok is not None:
        return c.input_per_mtok, c.output_per_mtok
    return None


def reference_cost(catalog: Catalog, reference_model: str, prompt_tokens: float, output_tokens: float) -> float | None:
    """What the same tokens would cost on the reference model (the counterfactual for savings)."""
    price = _price_of(catalog, reference_model)
    return None if price is None else (prompt_tokens * price[0] + output_tokens * price[1]) / 1e6


def route(catalog: Catalog, profile: RequestProfile, *, score_overrides: dict[str, dict[str, float]] | None = None,
          reference_model: str | None = None, allow_free: bool = False, limit: int = 5,
          estimate: EstimateFn = rule_estimate, max_cost_usd: float | None = None) -> RouteDecision:
    """Rank capable models (those clearing the quality bar first, cheapest typical cost first), then walk the list and
    take the first whose UPPER cost estimate fits `max_cost_usd`. None fits -> model=None."""
    overrides = score_overrides or {}
    bar = min(0.97, BAR[profile.difficulty] + TASK_BAR_BONUS.get(profile.task, 0.0))
    needed_ctx = profile.est_input_tokens + profile.est_output_tokens
    excluded: dict[str, str] = {}
    pool: list[Candidate] = []
    for m in catalog.shortlist:
        why = None
        if m.tier == "router":
            why = "meta-router"
        elif m.tier == "free" and not allow_free:
            why = "free tier excluded (rate limits, prompt logging)"
        elif m.capabilities.reasoning_mandatory:
            why = "always thinks at length, so answers are slow, costly and sometimes cut off"
        elif missing := [x for x in profile.input_modalities if x not in m.input_modalities]:
            why = f"cannot read {', '.join(missing)}"
        elif missing := [x for x in profile.output_modalities if x not in m.output_modalities]:
            why = f"cannot produce {', '.join(missing)}"
        elif m.context_length and m.context_length < needed_ctx * 1.1:
            why = f"context {m.context_length} < needed ~{needed_ctx}"
        elif profile.needs_tools and not m.capabilities.tools:
            why = "no tool calling"
        elif profile.needs_json and not m.capabilities.structured_outputs:
            why = "no JSON mode"
        elif profile.output_modalities == ["text"] and any(x != "text" for x in m.output_modalities) and m.tier == "media":
            why = "media-generation model"
        else:
            typical, upper, source = estimate(m, profile)
            if not math.isfinite(cost := estimate_cost(m, profile.est_input_tokens, typical)):
                why = "unknown price"
        if why:
            excluded[m.id] = why
            continue
        q = quality(m, profile, overrides.get(m.id, {}))
        pool.append(Candidate(
            id=m.id, quality=round(q, 3), est_cost_usd=round(cost, 8),
            upper_cost_usd=round(estimate_cost(m, profile.est_input_tokens, upper), 8),
            typical_output_tokens=typical, upper_output_tokens=upper, estimate_source=source,
            clears_bar=q >= bar, tier=m.tier))

    qualifying = sorted((c for c in pool if c.clears_bar), key=lambda c: (c.est_cost_usd, -c.quality))
    fallback = sorted((c for c in pool if not c.clears_bar), key=lambda c: (-c.quality, c.est_cost_usd))
    ranked = qualifying + fallback
    chosen = None
    for c in ranked:  # go down the list until something fits the limit
        if max_cost_usd is not None and c.upper_cost_usd > max_cost_usd:
            excluded[c.id] = f"upper estimate ${c.upper_cost_usd:.4f} exceeds limit ${max_cost_usd:.4f}"
            continue
        chosen = c
        break
    if chosen is None:
        reason = ("every capable model's upper cost estimate exceeds the limit" if ranked
                  else "no enabled model satisfies the hard constraints")
    elif chosen.clears_bar:
        reason = (f"cheapest of {len(qualifying)} model(s) with quality >= {bar:.2f} for a {profile.difficulty} "
                  f"{profile.task} task")
    else:
        reason = f"no model reaches the {bar:.2f} quality bar; using the strongest available"

    ref_cost = savings = None
    if reference_model and chosen:
        ref_cost = reference_cost(catalog, reference_model, profile.est_input_tokens, chosen.typical_output_tokens)
        if ref_cost:
            savings = round(100 * (1 - chosen.est_cost_usd / ref_cost), 1)
    return RouteDecision(
        model=chosen.id if chosen else None, clears_bar=bool(chosen and chosen.clears_bar), reason=reason, profile=profile, quality_bar=round(bar, 3),
        est_cost_usd=chosen.est_cost_usd if chosen else None, upper_cost_usd=chosen.upper_cost_usd if chosen else None,
        max_cost_usd=max_cost_usd, reference_model=reference_model,
        reference_est_cost_usd=round(ref_cost, 8) if ref_cost is not None else None, est_savings_pct=savings,
        candidates=ranked[:limit], excluded=excluded,
    )


def messages_from(task: str, context: str | None) -> list[dict[str, Any]]:
    user = task if not context else f"{task}\n\n--- BEGIN CONTEXT ---\n{context}\n--- END CONTEXT ---"
    return [{"role": "user", "content": user}]
