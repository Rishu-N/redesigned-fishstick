"""Per-request training data for the (experimental) token/cost predictor.

Privacy: only numeric features, a closed task-category label, outcome labels and a keyed hash of the prompt are
stored. Raw prompts, outputs and embeddings are never stored (embeddings can be inverted back to text).
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from .router import TaskKind as TaskType

Endpoint = Literal["delegate", "chat", "rest", "rest_stream"]

# Ordered: first match wins. Only the resulting label is stored, never the matched text.
_RULES: list[tuple[re.Pattern[str], TaskType]] = [
    (re.compile(r"summari[sz]e|tl;dr|key points"), "summarize"),
    (re.compile(r"extract|parse|fields|to json"), "extract"),
    (re.compile(r"classify|categori|label|sentiment"), "classify"),
    (re.compile(r"translat"), "translate"),
    (re.compile(r"rewrite|rephrase|reformat|proofread"), "rewrite"),
    (re.compile(r"review|bug|refactor"), "code_review"),  # only applied when a code fence is present (below)
    (re.compile(r"write (a|an|the) (function|test|script|class)|implement|```"), "code_gen"),
    (re.compile(r"story|poem|slogan"), "creative"),
]


def heuristic_category(text: str) -> TaskType:
    head = text[:500].lower()
    has_code = "```" in text
    for pattern, label in _RULES:
        if label == "code_review" and not has_code:
            continue
        if pattern.search(head):
            return label
    return "qa" if head.rstrip().endswith("?") else "other"


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _count_parts(messages: list[dict], kind: str) -> int:
    return sum(1 for m in messages if isinstance(m.get("content"), list)
               for p in m["content"] if isinstance(p, dict) and p.get("type") == kind)


@dataclass
class RequestRecord:
    """One row of `request_log`. Built before the call, completed with outcome labels afterwards."""

    kid: str
    model_id: str
    endpoint: Endpoint
    input_chars: int
    est_input_tokens: int
    message_count: int
    system_chars: int
    last_user_chars: int
    image_parts: int
    file_parts: int
    audio_parts: int
    max_tokens_req: int | None
    max_tokens_cap: int
    temperature: float | None
    reasoning_effort: str | None
    json_mode: int
    tools_count: int
    task_category: TaskType
    category_source: Literal["caller", "heuristic"]
    heuristic_category: TaskType
    price_in_mtok: float | None
    price_out_mtok: float | None
    price_cache_mtok: float | None
    model_tier: str | None
    catalog_version: str
    prompt_hmac: str | None
    at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    # outcome labels
    served_model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None
    cost_usd: float | None = None
    cost_is_estimate: int = 0
    finish_reason: str | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    provider: str | None = None
    status: int = 0
    error_code: str | None = None
    # savings + routing
    reference_cost_usd: float | None = None
    routed: int = 0
    route_task: str | None = None
    route_difficulty: str | None = None

    def finish(self, *, status: int, usage: dict | None = None, served_model: str | None = None,
               finish_reason: str | None = None, provider: str | None = None, ttft_ms: int | None = None,
               fallback_cost: float | None = None, error_code: str | None = None) -> None:
        usage = usage or {}
        self.status, self.error_code = status, error_code
        self.latency_ms = int(time.time() * 1000) - self.at_ms
        self.served_model, self.finish_reason, self.provider, self.ttft_ms = served_model, finish_reason, provider, ttft_ms
        self.prompt_tokens = usage.get("prompt_tokens")
        self.completion_tokens = usage.get("completion_tokens")
        self.reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        self.cached_tokens = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        cost = usage.get("cost")
        if isinstance(cost, int | float):
            self.cost_usd = float(cost)
        elif status == 200 and fallback_cost is not None:
            self.cost_usd, self.cost_is_estimate = fallback_cost, 1

    def row(self) -> dict[str, Any]:
        return asdict(self)


def build_record(*, kid: str, endpoint: Endpoint, raw: dict, clean: dict, model, catalog_version: float,
                 caller_task_type: TaskType | None, prompt_hmac: str | None) -> RequestRecord:
    messages = [m for m in clean.get("messages", []) if isinstance(m, dict)]
    texts = [_text_of(m.get("content")) for m in messages]
    system_chars = sum(len(t) for m, t in zip(messages, texts, strict=True) if m.get("role") == "system")
    last_user = next((t for m, t in zip(reversed(messages), reversed(texts), strict=True) if m.get("role") == "user"), "")
    input_chars = sum(len(t) for t in texts)
    heuristic = heuristic_category(last_user)
    reasoning = clean.get("reasoning") if isinstance(clean.get("reasoning"), dict) else {}
    pricing = getattr(model, "pricing", None)
    return RequestRecord(
        kid=kid, model_id=clean["model"], endpoint=endpoint,
        input_chars=input_chars, est_input_tokens=input_chars // 4, message_count=len(messages),
        system_chars=system_chars, last_user_chars=len(last_user),
        image_parts=_count_parts(messages, "image_url"), file_parts=_count_parts(messages, "file"),
        audio_parts=_count_parts(messages, "input_audio"),
        max_tokens_req=raw.get("max_tokens") if isinstance(raw.get("max_tokens"), int) else None,
        max_tokens_cap=clean["max_tokens"],
        temperature=clean.get("temperature") if isinstance(clean.get("temperature"), int | float) else None,
        reasoning_effort=reasoning.get("effort"),
        json_mode=int(isinstance(clean.get("response_format"), dict)),
        tools_count=len(clean["tools"]) if isinstance(clean.get("tools"), list) else 0,
        task_category=caller_task_type or heuristic,
        category_source="caller" if caller_task_type else "heuristic",
        heuristic_category=heuristic,
        price_in_mtok=pricing.input_per_mtok if pricing else None,
        price_out_mtok=pricing.output_per_mtok if pricing else None,
        price_cache_mtok=pricing.cache_read_per_mtok if pricing else None,
        model_tier=getattr(model, "tier", None),
        catalog_version=str(int(catalog_version)),
        prompt_hmac=prompt_hmac,
    )


def normalized_prompt(clean: dict) -> str:
    """Normalised text used only as input to a keyed hash (for duplicate detection); never stored."""
    msgs = [m for m in clean.get("messages", []) if isinstance(m, dict)]
    return re.sub(r"\s+", " ", "\n".join(_text_of(m.get("content")) for m in msgs)).strip().lower()
