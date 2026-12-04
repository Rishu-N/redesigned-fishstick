"""One code path for every upstream call (MCP tools and REST): sanitise -> budget check -> call -> account -> log."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from . import budgets, router, telemetry
from . import openrouter as orx
from .admin import load_config
from .estimator import Estimator, TokenEstimate, cost_usd

if TYPE_CHECKING:
    from .main import AppState

log = logging.getLogger("router.service")


class ChatService:
    def __init__(self, state: AppState):
        self.state = state
        self._account: tuple[float, dict | None] = (0.0, None)
        self.estimator = Estimator(state.db, state.settings.max_tokens_cap)

    def cost_limit(self, kid: str | None) -> float | None:
        """The most a single request may be expected to cost: min(per-request cap, remaining budget)."""
        s = self.state.settings
        limits = [s.per_request_max_usd] if s.per_request_max_usd > 0 else []
        if kid and (left := budgets.remaining_usd(self.state.db, s, kid)) is not None:
            limits.append(left)
        return min(limits) if limits else None

    async def plan_route(self, messages: list[dict], kid: str | None = None, **hints: Any) -> router.RouteDecision:
        """Choose a model for these messages (cost first, then task fit, within the cost limit). Calls no model."""
        s = self.state
        catalog = await s.catalog.get()
        profile = router.profile_request(messages, **hints)
        overrides = {m.id: m.scores for m in load_config(s.db).models if m.scores}
        max_tokens = hints.get("max_tokens")

        def estimate(model, prof):
            e = self.estimator.estimate(model, prof, max_tokens)
            return e.typical_output_tokens, e.upper_output_tokens, e.source

        return router.route(catalog, profile, score_overrides=overrides, reference_model=s.settings.reference_model,
                            allow_free=s.settings.router_allow_free, estimate=estimate, max_cost_usd=self.cost_limit(kid))

    async def estimate(self, model_id: str, messages: list[dict], **hints: Any) -> tuple[TokenEstimate, float | None]:
        """Token estimate and upper cost for one specific model."""
        catalog = await self.state.catalog.get()
        profile = router.profile_request(messages, **hints)
        est = self.estimator.estimate(model_id, profile, hints.get("max_tokens"))
        model = catalog.get(model_id)
        upper = cost_usd(model, profile.est_input_tokens, est.upper_output_tokens) if model else None
        return est, upper

    async def _prepare(self, kid: str, raw: Any, endpoint: telemetry.Endpoint, task_type: telemetry.TaskType | None,
                       decision: router.RouteDecision | None = None, cap_usd: float | None = None):
        s = self.state
        catalog = await s.catalog.get()
        clean, model, chars = orx.sanitize(raw, s.settings, catalog)
        # Pessimistic (upper) cost for this call: estimator when the model is known, else worst case (max_tokens).
        estimate = orx.estimate_cost(model, chars, clean["max_tokens"])
        if model is not None:
            profile = decision.profile if decision else router.profile_request(
                clean["messages"], task_hint=task_type, max_tokens=clean["max_tokens"])
            est = self.estimator.estimate(model, profile, clean["max_tokens"])
            tokens_in = max(profile.est_input_tokens, chars // 4)  # `chars` also counts tools
            estimate = cost_usd(model, tokens_in, est.upper_output_tokens)
        cap = min((c for c in (s.settings.per_request_max_usd, cap_usd) if c is not None and c > 0), default=0)
        if cap > 0 and model is not None and (price := model.pricing.output_per_mtok):
            # Never let the reply run past what the cap can pay for, even if it's longer than estimated.
            affordable = int((cap - cost_usd(model, tokens_in, 0)) / price * 1e6)
            clean["max_tokens"] = max(1, min(clean["max_tokens"], affordable))
        if cap > 0 and estimate > cap:
            raise orx.ProxyError(429, f"This request could cost up to ${estimate:.4f}, above the per-request cap of "
                                      f"${cap:.2f}. Use a cheaper model or a lower max_tokens.")
        record = telemetry.build_record(
            kid=kid, endpoint=endpoint, raw=raw, clean=clean, model=model, catalog_version=catalog.updated_at,
            caller_task_type=task_type, prompt_hmac=s.crypto.prompt_hash(telemetry.normalized_prompt(clean)),
        )
        if decision is not None:
            record.routed, record.route_task, record.route_difficulty = 1, decision.profile.task, decision.profile.difficulty
        return clean, orx.Charge(s.db, s.settings, kid, estimate, clean["model"]), record

    async def _reference_cost(self, record: telemetry.RequestRecord) -> None:
        if record.status == 200 and record.prompt_tokens is not None and record.completion_tokens is not None:
            catalog = await self.state.catalog.get()
            record.reference_cost_usd = router.reference_cost(
                catalog, self.state.settings.reference_model, record.prompt_tokens, record.completion_tokens)

    def _save(self, record: telemetry.RequestRecord, usage: dict | None, charge: orx.Charge) -> None:
        if record.status == 200:
            charge.settle(usage)
        try:
            self.state.db.log_request(record.row())
        except Exception as e:  # noqa: BLE001 - training data must never break a request
            log.warning("Could not write request_log row: %s", type(e).__name__)

    async def complete(self, kid: str, raw: Any, endpoint: telemetry.Endpoint,
                       task_type: telemetry.TaskType | None = None,
                       decision: router.RouteDecision | None = None, cap_usd: float | None = None) -> dict:
        clean, charge, record = await self._prepare(kid, raw, endpoint, task_type, decision, cap_usd)
        auth = self.state.auth
        try:
            async with auth.global_concurrency, auth.concurrency(kid):
                data = await orx.complete(self.state.http, clean)
        except orx.ProxyError as e:
            record.finish(status=e.status, error_code=f"upstream_{e.status}")
            charge.failed(e)
            self._save(record, None, charge)
            raise
        usage = data.get("usage")
        choice = (data.get("choices") or [{}])[0]
        record.finish(status=200, usage=usage, served_model=data.get("model"), finish_reason=choice.get("finish_reason"),
                      provider=data.get("provider"), fallback_cost=charge.estimate)
        await self._reference_cost(record)
        self._save(record, usage, charge)
        return data

    async def stream(self, kid: str, raw: Any, decision: router.RouteDecision | None = None) -> orx.Stream:
        clean, charge, record = await self._prepare(kid, raw, "rest_stream", None, decision)
        catalog = await self.state.catalog.get()
        auth = self.state.auth
        await auth.global_concurrency.acquire()
        await auth.concurrency(kid).acquire()

        def release() -> None:
            auth.concurrency(kid).release()
            auth.global_concurrency.release()

        def done(outcome: dict) -> None:
            try:
                record.finish(status=200, usage=outcome["usage"], served_model=outcome["model"],
                              finish_reason=outcome["finish_reason"] or ("client_disconnect" if not outcome["usage"] else None),
                              provider=outcome["provider"], ttft_ms=outcome["ttft_ms"], fallback_cost=charge.estimate)
                if record.prompt_tokens is not None and record.completion_tokens is not None:
                    record.reference_cost_usd = router.reference_cost(
                        catalog, self.state.settings.reference_model, record.prompt_tokens, record.completion_tokens)
                self._save(record, outcome["usage"], charge)
            finally:
                release()

        try:
            return await orx.stream(self.state.http, clean, done)
        except BaseException as e:
            release()
            if isinstance(e, orx.ProxyError):
                record.finish(status=e.status, error_code=f"upstream_{e.status}")
                charge.failed(e)
                self._save(record, None, charge)
            raise

    async def openrouter_account(self) -> dict | None:
        """Live spend/limits of the operator's OpenRouter key (GET /key), cached for 60 s. Never includes the key."""
        at, cached = self._account
        if time.monotonic() - at < 60:
            return cached
        data = None
        try:
            r = await self.state.http.get("/key", timeout=10)
            if r.status_code == 200:
                d = r.json().get("data") or {}
                data = {k: d.get(k) for k in ("limit", "limit_remaining", "limit_reset", "usage", "usage_daily",
                                              "usage_weekly", "usage_monthly")}
        except Exception as e:  # noqa: BLE001
            log.warning("OpenRouter /key lookup failed: %s", type(e).__name__)
        self._account = (time.monotonic(), data)
        return data
