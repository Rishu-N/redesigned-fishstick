"""What was spent on each model, by day, week, month or year (UTC)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from .db import Database

By = Literal["day", "week", "month", "year"]
PERIODS: dict[By, int] = {"day": 30, "week": 12, "month": 12, "year": 5}
COLOURS = 6


class ModelSpending(BaseModel):
    model: str
    usd: float
    requests: int
    tokens: int
    by_period: list[float] = Field(description="USD per period, in the same order as `periods`")
    colour: int = Field(description="Chart colour, fixed per model. 0 = grouped as other")


class Spending(BaseModel):
    by: By
    periods: list[date] = Field(description="First day of each period, oldest first")
    total_usd: float
    models: list[ModelSpending] = Field(description="Most expensive first")


def period_start(day: date, by: By) -> date:
    if by == "week":
        return day - timedelta(days=day.weekday())  # Monday
    return {"day": day, "month": day.replace(day=1), "year": day.replace(month=1, day=1)}[by]


def report(db: Database, by: By, today: date | None = None) -> Spending:
    periods = [period_start(today or datetime.now(UTC).date(), by)]
    while len(periods) < PERIODS[by]:
        periods.insert(0, period_start(periods[0] - timedelta(days=1), by))
    rows = db.model_usage()
    # Colours come from all-time spend, in order of first use, so they don't change when you switch period.
    ever: dict[str, float] = {}
    for r in rows:
        ever[r["model"]] = ever.get(r["model"], 0) + r["usd"]
    top = set(sorted((m for m in ever if ever[m] > 0), key=lambda m: -ever[m])[:COLOURS])
    colours = {m: i for i, m in enumerate((m for m in ever if m in top), 1)}
    index, models = {p: i for i, p in enumerate(periods)}, {}
    for r in rows:
        i = index.get(period_start(date.fromisoformat(r["day"]), by))
        if i is None:
            continue
        m = models.setdefault(r["model"], ModelSpending(model=r["model"], usd=0, requests=0, tokens=0,
                                                        by_period=[0.0] * len(periods), colour=colours.get(r["model"], 0)))
        m.usd += r["usd"]
        m.requests += r["requests"]
        m.tokens += r["tokens"]
        m.by_period[i] += r["usd"]
    return Spending(by=by, periods=periods, total_usd=sum(m.usd for m in models.values()),
                    models=sorted(models.values(), key=lambda m: (-m.usd, -m.requests)))
