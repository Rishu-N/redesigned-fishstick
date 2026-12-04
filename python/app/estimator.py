"""Basic output-token estimator: typical (median) and upper (~P90) output tokens for a (model, request).

Uses your own request_log history when a (model, task) pair has enough samples, otherwise simple rules.
The upper estimate is what gets compared against limits (remaining budget, per-request cap); the typical estimate is
what models are ranked by. A learned predictor (branch experiment/cost-prediction) can replace `estimate` later.
"""

from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from typing import Literal

from pydantic import BaseModel

from .catalog import ModelInfo
from .db import Database
from .router import RequestProfile

MIN_SAMPLES = 20
HISTORY_DAYS = 30
RULE_UPPER_FACTOR = 3.0  # rules are rough, so the upper bound is generous
HISTORY_UPPER_MARGIN = 1.2  # small safety margin on the observed P90


class TokenEstimate(BaseModel):
    typical_output_tokens: int
    upper_output_tokens: int
    source: Literal["history", "rules"]
    samples: int


class Estimator:
    def __init__(self, db: Database, max_tokens_cap: int, ttl_seconds: int = 300):
        self._db, self._cap, self._ttl = db, max_tokens_cap, ttl_seconds
        self._loaded_at = 0.0
        self._stats: dict[tuple[str, str], tuple[int, float, float]] = {}

    def _history(self) -> dict[tuple[str, str], tuple[int, float, float]]:
        if time.monotonic() - self._loaded_at > self._ttl:
            groups: dict[tuple[str, str], list[int]] = defaultdict(list)
            for model_id, task, tokens in self._db.output_token_history(HISTORY_DAYS):
                groups[(model_id, task)].append(tokens)
            self._stats = {
                k: (len(v), statistics.median(v), sorted(v)[min(len(v) - 1, math.ceil(0.9 * len(v)) - 1)])
                for k, v in groups.items() if len(v) >= MIN_SAMPLES
            }
            self._loaded_at = time.monotonic()
        return self._stats

    def estimate(self, model: ModelInfo | str, profile: RequestProfile, max_tokens: int | None = None) -> TokenEstimate:
        cap = min(max_tokens or self._cap, self._cap)
        model_id = model if isinstance(model, str) else model.id
        hit = self._history().get((model_id, profile.task))
        if hit:
            n, p50, p90 = hit
            typical, upper, source = p50, p90 * HISTORY_UPPER_MARGIN, "history"
        else:
            n, typical, source = 0, profile.est_output_tokens, "rules"
            upper = typical * RULE_UPPER_FACTOR
        typical = max(1, min(int(typical), cap))
        return TokenEstimate(typical_output_tokens=typical, upper_output_tokens=max(typical, min(int(upper), cap)),
                             source=source, samples=n)


def cost_usd(model: ModelInfo, input_tokens: int, output_tokens: int) -> float:
    p = model.pricing
    if p.input_per_mtok is None or p.output_per_mtok is None:
        return math.inf
    return (input_tokens * p.input_per_mtok + output_tokens * p.output_per_mtok) / 1e6
