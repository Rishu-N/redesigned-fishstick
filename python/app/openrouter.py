"""OpenRouter chat proxy: request allowlisting, spend controls, cost accounting and safe error mapping."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import httpx
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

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
_CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # whole ANSI sequences first


class ProxyError(Exception):
    def __init__(self, status: int, message: str, retryable: bool = False):
        super().__init__(message)
        self.status, self.message, self.retryable = status, message, retryable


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
    return ProxyError(code, msg, retryable=status in (429, 500, 502, 503, 529))


def make_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        headers={
            "Authorization": f"Bearer {settings.openrouter_api_key.get_secret_value()}",
            "X-Title": "openrouter-model-router",
        },
        timeout=httpx.Timeout(300, connect=10),  # long answers take minutes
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


def allowed_providers(model: ModelInfo | None, wanted: Any = None) -> list[str]:
    """Providers to restrict a call to. Callers may narrow to one of the model's saved providers, never widen."""
    saved = model.allowed_providers if model else []
    if not isinstance(wanted, str) or not wanted:
        return saved
    if wanted not in saved:
        raise ProxyError(403, f"Provider '{wanted[:80]}' is not saved for this model")
    return [wanted]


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

    if model is not None and model.kind != "chat":
        tool = "transcribe_audio" if model.is_transcription else "run_model"
        raise ProxyError(400, f"'{model.id}' is a {model.kind} model, not a chat model. Use {tool}.")

    messages = clean.get("messages")
    if not isinstance(messages, list) or not 0 < len(messages) <= MAX_MESSAGES:
        raise ProxyError(400, f"'messages' must be a non-empty list (max {MAX_MESSAGES})")
    chars = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant", "tool"):
            raise ProxyError(400, "Each message needs a valid role")
        if msg.get("content") is not None:
            chars += _check_content(msg["content"])

    # Only plain functions: OpenRouter's own server tools (web search, ...) are billed separately.
    if "tools" in clean:
        tools = clean["tools"] if isinstance(clean["tools"], list) else []
        clean["tools"] = [t for t in tools if isinstance(t, dict) and t.get("type") == "function"]
        chars += len(json.dumps(clean["tools"]))
        if not clean["tools"]:
            clean.pop("tools"), clean.pop("tool_choice", None)
    chars += sum(len(json.dumps(m["tool_calls"])) for m in messages if m.get("tool_calls"))
    if chars > MAX_INPUT_CHARS:
        raise ProxyError(413, f"Input too large (max ~{MAX_INPUT_CHARS // 4} tokens)")

    requested = clean.get("max_tokens")
    cap = settings.max_tokens_cap
    clean["max_tokens"] = min(requested, cap) if isinstance(requested, int) and requested > 0 else cap
    if isinstance(clean.get("reasoning"), dict):  # only an effort level or "off", not unbounded reasoning budgets
        effort = clean["reasoning"].get("effort")
        off = clean["reasoning"].get("enabled") is False
        clean["reasoning"] = {"enabled": False} if off else {"effort": effort} if effort in ("low", "medium", "high") else {}
    clean["n"] = 1
    if only := allowed_providers(model, body.get("provider")):
        clean["provider"] = {"only": only}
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


class Charge:
    """Takes the estimated cost out of the budget before a call, then corrects it. Checking first and recording afterwards
    would let parallel calls overspend, and would miss calls that are cancelled or time out but still get billed."""

    def __init__(self, db: Database, settings: Settings, kid: str, estimate: float, model: str):
        check_budget(db, settings, kid, estimate)
        db.record_usage(kid, 0, estimate, model=model)
        self._db, self._kid, self._model, self.estimate = db, kid, model, estimate

    def settle(self, usage: dict | None) -> None:
        usage = usage or {}
        cost = usage.get("cost")
        cost = float(cost) if isinstance(cost, int | float) and math.isfinite(cost) else self.estimate
        self._db.record_usage(self._kid, int(usage.get("total_tokens") or 0), cost - self.estimate, requests=0,
                              model=self._model)

    def failed(self, error: ProxyError) -> None:
        if error.status != 504:  # a call that timed out may still be billed
            self._db.record_usage(self._kid, 0, -self.estimate, requests=0, model=self._model)


# ---------------------------------------------------------------- calls
async def request(http: httpx.AsyncClient, method: str, path: str, **kw: Any) -> httpx.Response:
    """Call OpenRouter, turning every failure into a ProxyError that's safe to show to callers."""
    try:
        r = await http.request(method, path, **kw)
    except httpx.TimeoutException:
        raise ProxyError(504, "Upstream timeout") from None
    except httpx.HTTPError as e:
        log.warning("Upstream connection error: %s", type(e).__name__)
        raise ProxyError(502, "Upstream connection error", retryable=True) from None
    if r.status_code not in (200, 202):
        log.info("Upstream returned %d for %s", r.status_code, path)
        raise upstream_error(r.status_code)
    return r


async def complete(http: httpx.AsyncClient, body: dict) -> dict:
    return (await request(http, "POST", "/chat/completions", json={**body, "stream": False})).json()


class Stream:
    """Server-sent events passed through unchanged. `on_done(outcome)` runs exactly once, when the stream is closed, with
    {usage, finish_reason, model, provider, ttft_ms} for cost accounting and training data."""

    def __init__(self, response: httpx.Response, on_done: Callable[[dict], None], started: float):
        self._response, self._on_done, self._started, self._closed = response, on_done, started, False
        self.outcome: dict[str, Any] = dict.fromkeys(("usage", "finish_reason", "model", "provider", "ttft_ms"))

    async def __aiter__(self) -> AsyncIterator[bytes]:
        out = self.outcome
        async for line in self._response.aiter_lines():
            if line.startswith("data: {"):
                if out["ttft_ms"] is None:
                    out["ttft_ms"] = int((time.monotonic() - self._started) * 1000)
                try:
                    chunk = json.loads(line[6:])
                except ValueError:
                    chunk = {}
                for key in ("usage", "model", "provider"):
                    out[key] = chunk.get(key) or out[key]
                for choice in chunk.get("choices") or []:
                    out["finish_reason"] = choice.get("finish_reason") or out["finish_reason"]
            yield (line + "\n").encode()

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                await self._response.aclose()
            finally:
                self._on_done(self.outcome)


class StreamResponse(StreamingResponse):
    """Always closes its Stream, even if the client left before the first byte. Otherwise its slots stay taken."""

    def __init__(self, stream: Stream):
        super().__init__(stream, media_type="text/event-stream")
        self._stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._stream.aclose()


async def stream(http: httpx.AsyncClient, body: dict, on_done: Callable[[dict], None]) -> Stream:
    body = {**body, "stream": True}  # OpenRouter always sends a final usage chunk
    req = http.build_request("POST", "/chat/completions", json=body, timeout=httpx.Timeout(300, connect=10, read=60))
    started = time.monotonic()
    try:
        resp = await http.send(req, stream=True)
    except httpx.TimeoutException:
        raise ProxyError(504, "Upstream timeout") from None
    except httpx.HTTPError as e:
        log.warning("Upstream connection error: %s", type(e).__name__)
        raise ProxyError(502, "Upstream connection error") from None
    if resp.status_code != 200:
        await resp.aclose()
        raise upstream_error(resp.status_code)
    return Stream(resp, on_done, started)


def untrusted(text: str, limit: int = 200_000) -> str:
    """Strip control/ANSI sequences and cap length of third-party model output."""
    return _CONTROL.sub("", text)[:limit]
