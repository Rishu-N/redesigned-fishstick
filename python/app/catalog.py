"""Live model catalog built from OpenRouter: pricing, modalities, context, capabilities and per-provider speed."""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from .shortlist import ShortlistConfig, ShortlistEntry

log = logging.getLogger("router.catalog")
OR_BASE = "https://openrouter.ai/api/v1"


#: APIs this server can call. Models offered only through others (e.g. batch) are left out of the catalog.
CALLABLE = {"/api/v1/chat/completions", "/api/v1/audio/transcriptions", "/api/v1/images", "/api/v1/audio/speech",
            "/api/v1/videos", "/api/alpha/decisions", "/api/v1/embeddings", "/api/v1/rerank"}


def model_kind(output_modalities: list[str]) -> str:
    """How a model is called: "chat" for anything that can write text, otherwise its output type."""
    if "text" in output_modalities or not output_modalities:
        return "chat"
    return output_modalities[0]


# ---------------------------------------------------------------- public models
class Pricing(BaseModel):
    input_per_mtok: float | None  # USD per 1M input tokens; None = dynamic (e.g. openrouter/auto)
    output_per_mtok: float | None
    cache_read_per_mtok: float | None
    other: dict[str, float]  # other per-unit prices, raw OpenRouter units (per image, per request, ...)
    usd_per_audio_hour: float | None = None  # transcription models billed by duration


class ProviderStat(BaseModel):
    provider: str
    slug: str  # use this to choose the provider
    context_length: int | None
    max_output_tokens: int | None
    usd_per_audio_hour: float | None
    throughput_tps: float | None
    latency: float | None  # milliseconds to first token (median)
    uptime_1d: float | None
    quantization: str | None
    input_per_mtok: float | None
    output_per_mtok: float | None


class Capabilities(BaseModel):
    tools: bool
    structured_outputs: bool
    reasoning: bool
    reasoning_mandatory: bool
    moderated: bool


class Speed(BaseModel):
    throughput_tps_median: float | None  # median tokens/sec across providers, last 30 min
    throughput_tps_best: float | None
    latency_median: float | None
    uptime_1d_best: float | None
    provider_count: int
    providers: list[ProviderStat]


class ModelInfo(BaseModel):
    id: str
    name: str
    role: str
    tier: str
    description: str
    input_modalities: list[str]
    output_modalities: list[str]
    context_length: int | None
    max_output_tokens: int | None
    knowledge_cutoff: str | None
    pricing: Pricing
    capabilities: Capabilities
    speed: Speed
    strengths: list[str]
    weaknesses: list[str]
    allowed_providers: list[str] = []  # empty = any provider
    voices: list[str] = []  # speech models
    about: str = ""
    size: str = ""

    @property
    def kind(self) -> str:
        return model_kind(self.output_modalities)

    @property
    def is_transcription(self) -> bool:
        return self.kind == "transcription"

    @property
    def blended_price(self) -> float:
        """USD per 1M tokens at a 3:1 input:output mix (inf when dynamic)."""
        p = self.pricing
        if p.input_per_mtok is None or p.output_per_mtok is None:
            return math.inf
        return (3 * p.input_per_mtok + p.output_per_mtok) / 4


class CompactModel(BaseModel):
    id: str
    name: str
    input_modalities: list[str]
    output_modalities: list[str]
    context_length: int | None
    input_per_mtok: float | None
    output_per_mtok: float | None
    tools: bool
    reasoning: bool
    created: int
    usd_per_audio_hour: float | None = None


class Catalog(BaseModel):
    updated_at: float
    default_model: str
    total_models: int
    shortlist: list[ModelInfo]
    all: list[CompactModel]

    def get(self, model_id: str) -> ModelInfo | None:
        return next((m for m in self.shortlist if m.id == model_id), None)


# ---------------------------------------------------------------- parsing helpers
def _num(v: Any) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def _per_mtok(v: Any) -> float | None:
    n = _num(v)
    return None if n is None else round(n * 1e6, 4)


def _stat(v: Any) -> float | None:
    """OpenRouter stats may be numbers or percentile objects ({"p50": ...})."""
    if isinstance(v, dict):
        v = next((v[k] for k in ("p50", "median", "avg", "mean") if k in v), None)
    n = _num(v)
    return None if n is None else round(n, 3)


def _kind(m: dict) -> str:
    return model_kind((m.get("architecture") or {}).get("output_modalities") or [])


def _audio_hour_price(p: dict) -> float | None:
    """USD per hour of audio, or None for token-priced models. OpenRouter lists duration prices under `prompt` without
    a unit: most are per second, but some providers (Azure) are per hour. Per second, those would be over $36/hour."""
    prompt, completion = _num(p.get("prompt")), _num(p.get("completion"))
    if prompt is None or completion:
        return None
    return round(prompt if prompt >= 0.01 else prompt * 3600, 4)


def _pricing(p: dict | None, kind: str = "chat") -> Pricing:
    p = p or {}
    if kind in ("image", "speech", "video"):  # priced per image, character or second: no comparable token price
        return Pricing(input_per_mtok=None, output_per_mtok=None, cache_read_per_mtok=None, other={})
    if kind == "transcription" and (hourly := _audio_hour_price(p)) is not None:
        return Pricing(input_per_mtok=None, output_per_mtok=None, cache_read_per_mtok=None, other={},
                       usd_per_audio_hour=hourly)
    other = {k: n for k, v in p.items() if k not in ("prompt", "completion", "input_cache_read", "discount")
             and (n := _num(v)) is not None and n > 0}
    return Pricing(
        input_per_mtok=_per_mtok(p.get("prompt")),
        output_per_mtok=_per_mtok(p.get("completion")),
        cache_read_per_mtok=_per_mtok(p.get("input_cache_read")),
        other=other,
    )


def provider_matches(endpoint: dict, slug: str) -> bool:
    """OpenRouter's rule: a slug also covers its variants and regions, but a service tier must be named exactly."""
    tag = endpoint.get("tag") or ""
    return tag == slug or (tag.startswith(slug + "/") and not endpoint.get("service_tier"))


def _provider_stat(ep: dict, kind: str) -> ProviderStat:
    price = _pricing(ep.get("pricing"), kind)
    return ProviderStat(
        provider=ep.get("provider_name", "?"),
        slug=ep.get("tag") or "",
        context_length=ep.get("context_length") or None,
        max_output_tokens=ep.get("max_completion_tokens") or None,
        throughput_tps=_stat(ep.get("throughput_last_30m")),
        latency=_stat(ep.get("latency_last_30m")),
        uptime_1d=_stat(ep.get("uptime_last_1d")),
        quantization=q if (q := ep.get("quantization")) and q != "unknown" else None,
        input_per_mtok=price.input_per_mtok,
        output_per_mtok=price.output_per_mtok,
        usd_per_audio_hour=price.usd_per_audio_hour,
    )


def _model_info(entry: ShortlistEntry, m: dict, endpoints: list[dict]) -> ModelInfo:
    params = set(m.get("supported_parameters") or [])
    arch = m.get("architecture") or {}
    reasoning = m.get("reasoning") or {}
    kind = _kind(m)
    chosen = [ep for ep in endpoints if any(provider_matches(ep, slug) for slug in entry.providers)]
    providers = [_provider_stat(ep, kind) for ep in chosen or endpoints]
    pricing, context = _pricing(m.get("pricing"), kind), m.get("context_length")
    if chosen:
        # Plan for the most expensive chosen provider and the smallest context, so limits are never underestimated.
        pricing = max((_pricing(ep.get("pricing"), kind) for ep in chosen),
                      key=lambda p: (p.usd_per_audio_hour or 0, 3 * (p.input_per_mtok or 0) + (p.output_per_mtok or 0)))
        context = min((p.context_length for p in providers if p.context_length), default=context)
    tps = [p.throughput_tps for p in providers if p.throughput_tps is not None]
    lat = [p.latency for p in providers if p.latency is not None]
    up = [p.uptime_1d for p in providers if p.uptime_1d is not None]
    return ModelInfo(
        id=m["id"],
        name=m.get("name", m["id"]),
        role=entry.role,
        tier=entry.tier,
        description=(m.get("description") or "")[:800],
        input_modalities=arch.get("input_modalities") or [],
        output_modalities=arch.get("output_modalities") or [],
        context_length=context,
        max_output_tokens=(m.get("top_provider") or {}).get("max_completion_tokens"),
        knowledge_cutoff=m.get("knowledge_cutoff"),
        pricing=pricing,
        capabilities=Capabilities(
            tools="tools" in params,
            structured_outputs=bool(params & {"structured_outputs", "response_format"}),
            reasoning="reasoning" in params or bool(reasoning),
            reasoning_mandatory=bool(reasoning.get("mandatory")),
            moderated=bool((m.get("top_provider") or {}).get("is_moderated")),
        ),
        speed=Speed(
            throughput_tps_median=round(statistics.median(tps), 1) if tps else None,
            throughput_tps_best=max(tps) if tps else None,
            latency_median=round(statistics.median(lat), 3) if lat else None,
            uptime_1d_best=max(up) if up else None,
            provider_count=len(providers),
            providers=providers,
        ),
        strengths=list(entry.strengths),
        weaknesses=[*entry.weaknesses, *(["Chosen providers are currently unavailable"] if entry.providers and endpoints
                                          and not chosen else [])],
        allowed_providers=list(entry.providers),
        about=entry.about,
        size=entry.size,
        voices=[str(v) for v in (m.get("supported_voices") or [])[:200]],
    )


def _derive_strengths(models: list[ModelInfo]) -> None:
    """Add data-driven strengths/weaknesses, relative to the rest of the shortlist."""
    prices = sorted(p for m in models if math.isfinite(p := m.blended_price))
    speeds = sorted(s for m in models if (s := m.speed.throughput_tps_median) is not None)

    def q(xs: list[float], f: float) -> float:
        return xs[min(len(xs) - 1, int(len(xs) * f))]

    for m in models:
        s, w = m.strengths, m.weaknesses
        price = m.blended_price
        if price == 0:
            s.append("Free to use")
        elif math.isfinite(price) and len(prices) >= 3:
            if price <= q(prices, 0.33):
                s.append("Low cost")
            if price >= q(prices, 0.75):
                w.append("Expensive")
        if (tps := m.speed.throughput_tps_median) is not None and len(speeds) >= 3:
            if tps >= q(speeds, 0.67):
                s.append(f"Fast (~{round(tps)} tok/s)")
            if tps <= q(speeds, 0.25):
                w.append(f"Slower (~{round(tps)} tok/s)")
        ctx = m.context_length or 0
        if ctx >= 500_000:
            s.append(f"Very long context ({ctx // 1000}k)")
        elif 0 < ctx < 64_000:
            w.append(f"Short context ({ctx // 1000}k)")
        if m.capabilities.tools:
            s.append("Tool / function calling")
        elif "text" in m.output_modalities:
            w.append("No tool calling")
        if m.capabilities.structured_outputs:
            s.append("Structured JSON output")
        if m.capabilities.reasoning:
            s.append("Reasoning mode")
        if m.capabilities.reasoning_mandatory:
            w.append("Always reasons (adds latency and output tokens)")
        if rich := [x for x in m.input_modalities if x != "text"]:
            s.append(f"Accepts {', '.join(rich)} input")
        if outs := [x for x in m.output_modalities if x != "text"]:
            s.append(f"Generates {', '.join(outs)}")
        if m.tier == "free":
            w.append("Free tier: strict upstream rate limits, prompts may be logged")
        if m.capabilities.moderated:
            w.append("Provider-side moderation")
        if m.speed.provider_count == 1:
            w.append("Single provider (no failover)")
        if not math.isfinite(price) and m.kind == "chat":
            w.append("Dynamic pricing (depends on routed model)")


# ---------------------------------------------------------------- service
class CatalogService:
    """Builds the catalog from OpenRouter and keeps it fresh in memory."""

    def __init__(self, http: httpx.AsyncClient, load_config, refresh_seconds: int):
        self._http = http
        self._load_config = load_config  # () -> ShortlistConfig
        self._refresh_seconds = refresh_seconds
        self._catalog: Catalog | None = None
        self._lock = asyncio.Lock()

    async def _get_json(self, path: str) -> dict | None:
        try:
            r = await self._http.get(path, timeout=10)
            return r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as e:
            log.warning("OpenRouter fetch failed for %s: %s", path, type(e).__name__)
            return None

    async def _endpoints(self, model_id: str) -> list[dict]:
        data = await self._get_json(f"/models/{model_id}/endpoints")
        return ((data or {}).get("data") or {}).get("endpoints") or []

    async def providers(self, model_id: str) -> list[ProviderStat]:
        """Live stats for every provider of any OpenRouter model, cheapest first."""
        model = next((m for m in (await self.get()).all if m.id == model_id), None)
        if model is None:
            return []
        stats = [_provider_stat(ep, model_kind(model.output_modalities)) for ep in await self._endpoints(model_id)]
        return sorted((p for p in stats if p.slug), key=lambda p: (
            p.usd_per_audio_hour or 0, 3 * (p.input_per_mtok or 0) + (p.output_per_mtok or 0)))

    async def build(self) -> Catalog:
        # The default listing has text models only, so ask for every type (and fall back to it if that fails).
        listing = await self._get_json("/models?output_modalities=all") or await self._get_json("/models")
        if not listing or not listing.get("data"):
            raise RuntimeError("OpenRouter model list unavailable")
        by_id = {m["id"]: m for m in listing["data"] if not m.get("endpoints") or CALLABLE & set(m["endpoints"])}
        config: ShortlistConfig = self._load_config()
        entries = [e for e in config.models if e.id in by_id]
        sem = asyncio.Semaphore(8)

        async def endpoints(model_id: str) -> list[dict]:
            async with sem:
                return await self._endpoints(model_id)

        eps = await asyncio.gather(*(endpoints(e.id) for e in entries))
        shortlist = [_model_info(e, by_id[e.id], ep) for e, ep in zip(entries, eps, strict=True)]
        _derive_strengths(shortlist)

        all_models = []
        for m in by_id.values():
            price = _pricing(m.get("pricing"), _kind(m))
            all_models.append(CompactModel(
                id=m["id"],
                name=m.get("name", m["id"]),
                input_modalities=(m.get("architecture") or {}).get("input_modalities") or [],
                output_modalities=(m.get("architecture") or {}).get("output_modalities") or [],
                context_length=m.get("context_length"),
                input_per_mtok=price.input_per_mtok,
                output_per_mtok=price.output_per_mtok,
                usd_per_audio_hour=price.usd_per_audio_hour,
                tools="tools" in (m.get("supported_parameters") or []),
                reasoning="reasoning" in (m.get("supported_parameters") or []) or bool(m.get("reasoning")),
                created=int(m.get("created") or 0),
            ))
        ids = {m.id for m in shortlist}
        default = config.default_model if config.default_model in ids else (shortlist[0].id if shortlist else "")
        return Catalog(updated_at=time.time(), default_model=default, total_models=len(all_models),
                       shortlist=shortlist, all=all_models)

    async def refresh(self) -> Catalog:
        async with self._lock:
            self._catalog = await self.build()
            log.info("Catalog refreshed: %d shortlisted of %d models", len(self._catalog.shortlist), self._catalog.total_models)
            return self._catalog

    async def get(self) -> Catalog:
        if self._catalog is None:
            return await self.refresh()
        return self._catalog

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self._refresh_seconds)
            try:
                await self.refresh()
            except Exception as e:  # noqa: BLE001 - keep serving the last good catalog
                log.warning("Catalog refresh failed: %s", type(e).__name__)


# ---------------------------------------------------------------- queries (shared by REST + MCP)
Sort = Literal["price", "speed", "context", "newest", "none"]


class ModelFilter(BaseModel):
    input_modality: str | None = None
    output_modality: str | None = None
    tier: str | None = None
    min_context: int | None = None
    max_input_price: float | None = None
    max_output_price: float | None = None
    require_tools: bool = False
    sort: Sort = "none"
    limit: int = 50


def filter_shortlist(models: list[ModelInfo], f: ModelFilter) -> list[ModelInfo]:
    inf = math.inf
    out = [
        m for m in models
        if (not f.input_modality or f.input_modality in m.input_modalities)
        and (not f.output_modality or f.output_modality in m.output_modalities)
        and (not f.tier or m.tier == f.tier)
        and (not f.min_context or (m.context_length or 0) >= f.min_context)
        and (f.max_input_price is None or (m.pricing.input_per_mtok if m.pricing.input_per_mtok is not None else inf) <= f.max_input_price)
        and (f.max_output_price is None or (m.pricing.output_per_mtok if m.pricing.output_per_mtok is not None else inf) <= f.max_output_price)
        and (not f.require_tools or m.capabilities.tools)
    ]
    if f.sort == "price":
        out.sort(key=lambda m: m.blended_price)
    elif f.sort == "speed":
        out.sort(key=lambda m: -(m.speed.throughput_tps_median or -1))
    elif f.sort == "context":
        out.sort(key=lambda m: -(m.context_length or 0))
    return out[: max(1, min(f.limit, 100))]


def search_all(models: list[CompactModel], query: str, f: ModelFilter) -> list[CompactModel]:
    terms = query.lower().split()
    inf = math.inf
    out = [
        m for m in models
        if all(t in f"{m.id} {m.name}".lower() for t in terms)
        and (not f.input_modality or f.input_modality in m.input_modalities)
        and (not f.output_modality or f.output_modality in m.output_modalities)
        and (not f.min_context or (m.context_length or 0) >= f.min_context)
        and (f.max_input_price is None or (m.input_per_mtok if m.input_per_mtok is not None else inf) <= f.max_input_price)
        and (f.max_output_price is None or (m.output_per_mtok if m.output_per_mtok is not None else inf) <= f.max_output_price)
        and (not f.require_tools or m.tools)
    ]
    if f.sort == "price":
        out.sort(key=lambda m: (m.input_per_mtok if m.input_per_mtok is not None else inf)
                 + (m.output_per_mtok if m.output_per_mtok is not None else inf))
    elif f.sort == "context":
        out.sort(key=lambda m: -(m.context_length or 0))
    elif f.sort == "newest":
        out.sort(key=lambda m: -m.created)
    return out[: max(1, min(f.limit, 100))]


Priority = Literal["cheapest", "fastest", "most_capable", "balanced"]
_TIER_RANK = {"frontier": 4, "balanced": 3, "budget": 2, "media": 2, "free": 1, "router": 0}


class Recommendation(BaseModel):
    id: str
    name: str
    score: float
    role: str
    tier: str
    input_per_mtok: float | None
    output_per_mtok: float | None
    throughput_tps_median: float | None
    context_length: int | None
    strengths: list[str]
    weaknesses: list[str]


def recommend(
    models: list[ModelInfo],
    *,
    input_modalities: list[str] | None = None,
    output_modalities: list[str] | None = None,
    min_context: int | None = None,
    max_blended_price_per_mtok: float | None = None,
    require_tools: bool = False,
    priority: Priority = "balanced",
    limit: int = 5,
) -> list[Recommendation]:
    cands = [
        m for m in models
        if m.tier != "router"
        and all(x in m.input_modalities for x in input_modalities or [])
        and all(x in m.output_modalities for x in output_modalities or [])
        and (not min_context or (m.context_length or 0) >= min_context)
        and (not require_tools or m.capabilities.tools)
        and (max_blended_price_per_mtok is None or m.blended_price <= max_blended_price_per_mtok)
    ]
    max_p = max([m.blended_price for m in cands if math.isfinite(m.blended_price)] + [1e-9])
    max_s = max([m.speed.throughput_tps_median or 0 for m in cands] + [1.0])
    weights = {"cheapest": (0.8, 0.0, 0.2), "fastest": (0.0, 0.8, 0.2),
               "most_capable": (0.1, 0.1, 0.8), "balanced": (0.3, 0.3, 0.4)}[priority]

    def score(m: ModelInfo) -> float:
        cheap = 1 - m.blended_price / max_p if math.isfinite(m.blended_price) else 0
        fast = (m.speed.throughput_tps_median if m.speed.throughput_tps_median is not None else max_s / 2) / max_s
        cap = _TIER_RANK.get(m.tier, 0) / 4
        return round(weights[0] * cheap + weights[1] * fast + weights[2] * cap, 3)

    ranked = sorted(cands, key=score, reverse=True)[: max(1, min(limit, 20))]
    return [
        Recommendation(id=m.id, name=m.name, score=score(m), role=m.role, tier=m.tier,
                       input_per_mtok=m.pricing.input_per_mtok, output_per_mtok=m.pricing.output_per_mtok,
                       throughput_tps_median=m.speed.throughput_tps_median, context_length=m.context_length,
                       strengths=m.strengths, weaknesses=m.weaknesses)
        for m in ranked
    ]
