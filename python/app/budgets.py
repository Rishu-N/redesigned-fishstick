"""Spend budgets over UTC calendar periods (day, ISO week starting Monday, month), per key and global."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from .config import Settings
from .db import Database

Period = Literal["day", "week", "month"]
Scope = Literal["key", "global"]
WARN_AT = 0.8


PERIOD_NAMES = {"day": "daily", "week": "weekly", "month": "monthly"}


class BudgetExceeded(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class PeriodSpend(BaseModel):
    scope: Scope
    period: Period
    spent_usd: float
    limit_usd: float | None = Field(description="None = no limit configured")
    percent_used: float | None
    remaining_usd: float | None
    requests: int
    tokens: int
    period_start: str
    resets_at: str = Field(description="UTC timestamp when this period resets")
    status: Literal["ok", "warning", "exhausted", "unlimited"]


class SavingsPeriod(BaseModel):
    scope: Scope
    period: Period
    requests: int
    actual_usd: float
    reference_usd: float = Field(description="What the same tokens would have cost on the reference model")
    saved_usd: float
    saved_pct: float | None


class BudgetReport(BaseModel):
    key_id: str | None
    generated_at: str
    periods: list[PeriodSpend]
    warnings: list[str]
    reference_model: str
    savings: list[SavingsPeriod]


def period_bounds(period: Period, today: date) -> tuple[date, date]:
    """Inclusive start day and exclusive end day of the period containing `today`."""
    if period == "day":
        return today, today + timedelta(days=1)
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=7)
    start = today.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start, nxt


def _limits(settings: Settings, scope: Scope) -> dict[Period, float]:
    if scope == "key":
        return {"day": settings.per_key_daily_usd, "week": settings.per_key_weekly_usd, "month": settings.per_key_monthly_usd}
    return {"day": settings.global_daily_usd, "week": settings.global_weekly_usd, "month": settings.global_monthly_usd}


def _period_spend(db: Database, settings: Settings, scope: Scope, kid: str | None, period: Period, today: date) -> PeriodSpend:
    start, end = period_bounds(period, today)
    totals = db.spend(kid if scope == "key" else None, start.isoformat(), (end - timedelta(days=1)).isoformat())
    limit = _limits(settings, scope)[period] or None
    spent = round(totals["usd"], 6)
    pct = round(100 * spent / limit, 1) if limit else None
    if limit is None:
        status = "unlimited"
    elif spent >= limit:
        status = "exhausted"
    elif spent >= WARN_AT * limit:
        status = "warning"
    else:
        status = "ok"
    return PeriodSpend(
        scope=scope, period=period, spent_usd=spent, limit_usd=limit, percent_used=pct,
        remaining_usd=round(max(0.0, limit - spent), 6) if limit else None,
        requests=totals["requests"], tokens=totals["tokens"], period_start=start.isoformat(),
        resets_at=datetime.combine(end, time(0), tzinfo=UTC).isoformat(), status=status,
    )


def _to_ms(d: date) -> int:
    return int(datetime.combine(d, time(0), tzinfo=UTC).timestamp() * 1000)


def report(db: Database, settings: Settings, kid: str | None, now: datetime | None = None) -> BudgetReport:
    now = now or datetime.now(UTC)
    scopes: list[Scope] = ["key", "global"] if kid else ["global"]
    periods = [_period_spend(db, settings, sc, kid, p, now.date()) for sc in scopes for p in ("day", "week", "month")]
    warnings = [
        f"{'This key' if p.scope == 'key' else 'Overall'}: {p.percent_used:.0f}% of the {PERIOD_NAMES[p.period]} budget "
        f"(${p.spent_usd:.4f} of ${p.limit_usd:.2f}) used; resets {p.resets_at}"
        for p in periods if p.status in ("warning", "exhausted")
    ]
    savings = []
    for sc in scopes:
        for period in ("day", "week", "month"):
            start, end = period_bounds(period, now.date())  # type: ignore[arg-type]
            s = db.savings(kid if sc == "key" else None, _to_ms(start), _to_ms(end))
            saved = s["reference_usd"] - s["actual_usd"]
            savings.append(SavingsPeriod(
                scope=sc, period=period, requests=s["requests"], actual_usd=round(s["actual_usd"], 6),
                reference_usd=round(s["reference_usd"], 6), saved_usd=round(saved, 6),
                saved_pct=round(100 * saved / s["reference_usd"], 1) if s["reference_usd"] else None))
    return BudgetReport(key_id=kid, generated_at=now.isoformat(), periods=periods, warnings=warnings,
                        reference_model=settings.reference_model, savings=savings)


def enforce(db: Database, settings: Settings, kid: str, estimate_usd: float = 0.0) -> None:
    """Raise BudgetExceeded if spending `estimate_usd` more would break any configured limit."""
    today = datetime.now(UTC).date()
    for scope in ("key", "global"):
        for period in ("day", "week", "month"):
            p = _period_spend(db, settings, scope, kid, period, today)  # type: ignore[arg-type]
            if p.limit_usd is not None and p.spent_usd + estimate_usd > p.limit_usd:
                who = "this API key" if scope == "key" else "the server"
                raise BudgetExceeded(
                    f"The {PERIOD_NAMES[period]} budget for {who} would be exceeded (${p.spent_usd:.4f} of ${p.limit_usd:.2f} used; "
                    f"resets {p.resets_at})"
                )


def remaining_usd(db: Database, settings: Settings, kid: str) -> float | None:
    """Smallest remaining amount across every configured limit (per key and global); None if no limits apply."""
    today = datetime.now(UTC).date()
    left = [p.remaining_usd for scope in ("key", "global") for period in ("day", "week", "month")
            if (p := _period_spend(db, settings, scope, kid, period, today)).remaining_usd is not None]  # type: ignore[arg-type]
    return min(left) if left else None


def warning_for(db: Database, settings: Settings, kid: str) -> str | None:
    """Short warning string when any budget is at or above 80%, else None."""
    w = report(db, settings, kid).warnings
    return "; ".join(w) if w else None
