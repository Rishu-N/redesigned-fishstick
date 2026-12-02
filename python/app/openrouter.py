"""OpenRouter chat proxy: request allowlisting, spend controls, cost accounting and safe error mapping."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from . import budgets
from .catalog import Catalog, ModelInfo
from .config import Settings
from .db import Database

log = logging.getLogger("router.openrouter")

# Only these top-level fields are forwarded. Everything else (models fallback list, provider routing, plugins,
# web search, n, transforms, user, ...) is dropped so callers can't bypass the shortlist or change billing.
ALLOWED_FIELDS = {
    "model", "messages", "max_tokens", "temperature", "top_p", "stop", "seed", "stream",
    "response_format", "tools", "tool_choice", "reasoning",
}
MAX_INPUT_CHARS = 400_000  # ~100k tokens
MAX_PARTS_PER_MESSAGE = 20
MAX_MESSAGES = 500
_URL_OK = re.compile(r"^(https://|data:)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\x1b\[[0-9;?]*[A-Za-z]")


class ProxyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# Upstream statuses mapped to generic messages: never echo upstream text (it can reveal our account state).
_UPSTREAM_MESSAGES = {
    400: (400, "The model provider rejected the request (check parameters/content)"),
    401: (502, "Upstream configuration error"),
    403: (502, "Upstream configuration error"),
    402: (503, "Upstream capacity unavailable, try again later"),
    408: (504, "Upstream timeout"),
    413: (413, "Request too large for this model"),
    429: (429, "Upstream rate limit, try again shortly"),
}


def upstream_error(status: int) -> ProxyError:
    code, msg = _UPSTREAM_MESSAGES.get(status, (502, f"Upstream error ({status})"))
    return ProxyError(code, msg)


def make_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        headers={
            "Authorization": f"Bearer {settings.openrouter_api_key.get_secret_value()}",
            "X-Title": "openrouter-model-router",
        },
        timeout=httpx.Timeout(120, connect=10),
        follow_redirects=False,
        trust_env=False,  # ignore proxy env vars that could redirect our key elsewhere
    )


# ---------------------------------------------------------------- request validation
def _check_content(content: Any) -> int:
    """Validate one message's content; returns its character count."""
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list) or len(content) > MAX_PARTS_PER_MESSAGE:
        raise ProxyError(400, f"Message content must be a string or a list of at most {MAX_PARTS_PER_MESSAGE} parts")
    chars = 0
    for part in content:
        if not isinstance(part, dict):
            raise ProxyError(400, "Invalid content part")
        kind = part.get("type")
        if kind == "text":
            chars += len(str(part.get("text", "")))
        elif kind in ("image_url", "file", "input_audio"):
            url = (part.get("image_url") or {}).get("url") if kind == "image_url" else None
            if url is not None and not _URL_OK.match(str(url)):
                raise ProxyError(400, "Image URLs must be https:// or data: URLs")
            chars += 1000  # rough token weight for media parts
        else:
            raise ProxyError(400, f"Unsupported content part type: {str(kind)[:32]}")
    return chars


def sanitize(body: Any, settings: Settings, catalog: Catalog) -> tuple[dict, ModelInfo | None, int]:
    """Return (clean_body, model_info, input_chars). Raises ProxyError."""
    if not isinstance(body, dict):
        raise ProxyError(400, "Body must be a JSON object")
    clean = {k: v for k, v in body.items() if k in ALLOWED_FIELDS}

    model_id = clean.get("model")
    if not isinstance(model_id, str):
        raise ProxyError(400, "'model' is required")
    model = catalog.get(model_id)  # exact match: also rejects :online / :nitro style suffixes
    if model is None and not settings.allow_all_models:
        raise ProxyError(403, f"Model '{model_id[:128]}' is not enabled. Use list_models / GET /v1/models.")

    messages = clean.get("messages")
    if not isinstance(messages, list) or not 0 < len(messages) <= MAX_MESSAGES:
        raise ProxyError(400, f"'messages' must be a non-empty list (max {MAX_MESSAGES})")
    chars = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant", "tool"):
            raise ProxyError(400, "Each message needs a valid role")
        if msg.get("content") is not None:
            chars += _check_content(msg["content"])
    if chars > MAX_INPUT_CHARS:
        raise ProxyError(413, f"Input too large (max ~{MAX_INPUT_CHARS // 4} tokens)")

    requested = clean.get("max_tokens")
    cap = settings.max_tokens_cap
    clean["max_tokens"] = min(requested, cap) if isinstance(requested, int) and requested > 0 else cap
    if isinstance(clean.get("reasoning"), dict):  # only allow choosing effort, not unbounded reasoning budgets
        effort = clean["reasoning"].get("effort")
        clean["reasoning"] = {"effort": effort} if effort in ("low", "medium", "high") else {}
    clean["n"] = 1
    return clean, model, chars


# ---------------------------------------------------------------- spend controls
def estimate_cost(model: ModelInfo | None, input_chars: int, max_tokens: int) -> float:
    if model is None:
        return 0.05  # unknown model (ALLOW_ALL_MODELS): conservative flat estimate
    p = model.pricing
    if p.input_per_mtok is None or p.output_per_mtok is None:
        return 0.05
    return (input_chars / 4) * p.input_per_mtok / 1e6 + max_tokens * p.output_per_mtok / 1e6


def check_budget(db: Database, settings: Settings, kid: str, estimate: float) -> None:
    """Enforce per-key and global day/week/month budgets against the estimated cost of this call."""
    try:
        budgets.enforce(db, settings, kid, estimate)
    except budgets.BudgetExceeded as e:
        raise ProxyError(429, e.message) from None


def record_cost(db: Database, kid: str, usage: dict | None, fallback: float) -> None:
    usage = usage or {}
    cost = usage.get("cost")
    cost = float(cost) if isinstance(cost, int | float) and math.isfinite(cost) else fallback
    db.record_usage(kid, int(usage.get("total_tokens") or 0), cost)


# ---------------------------------------------------------------- calls
async def complete(http: httpx.AsyncClient, body: dict) -> dict:
    body = {**body, "stream": False}
    try:
        r = await http.post("/chat/completions", json=body)
    except httpx.TimeoutException:
        raise ProxyError(504, "Upstream timeout") from None
    except httpx.HTTPError as e:
        log.warning("Upstream connection error: %s", type(e).__name__)
        raise ProxyError(502, "Upstream connection error") from None
    if r.status_code != 200:
        log.info("Upstream returned %d for model %s", r.status_code, body.get("model"))
        raise upstream_error(r.status_code)
    return r.json()


async def stream(http: httpx.AsyncClient, body: dict, on_done) -> AsyncIterator[bytes]:
    """Stream SSE bytes through unchanged. When the stream ends (or the client disconnects), `on_done(outcome)` gets
    {usage, finish_reason, model, provider, ttft_ms} for cost accounting and training data."""
    body = {**body, "stream": True}  # OpenRouter always sends a final usage chunk
    req = http.build_request("POST", "/chat/completions", json=body, timeout=httpx.Timeout(300, connect=10, read=60))
    started = time.monotonic()
    resp = await http.send(req, stream=True)
    if resp.status_code != 200:
        await resp.aclose()
        raise upstream_error(resp.status_code)

    async def gen() -> AsyncIterator[bytes]:
        outcome: dict[str, Any] = {"usage": None, "finish_reason": None, "model": None, "provider": None, "ttft_ms": None}
        try:
            async for line in resp.aiter_lines():
                if line.startswith("data: {"):
                    if outcome["ttft_ms"] is None:
                        outcome["ttft_ms"] = int((time.monotonic() - started) * 1000)
                    try:
                        chunk = json.loads(line[6:])
                    except ValueError:
                        chunk = {}
                    outcome["usage"] = chunk.get("usage") or outcome["usage"]
                    outcome["model"] = chunk.get("model") or outcome["model"]
                    outcome["provider"] = chunk.get("provider") or outcome["provider"]
                    for choice in chunk.get("choices") or []:
                        outcome["finish_reason"] = choice.get("finish_reason") or outcome["finish_reason"]
                yield (line + "\n").encode()
        finally:
            await resp.aclose()
            on_done(outcome)

    return gen()


def untrusted(text: str, limit: int = 200_000) -> str:
    """Strip control/ANSI sequences and cap length of third-party model output."""
    return _CONTROL.sub("", text)[:limit]
