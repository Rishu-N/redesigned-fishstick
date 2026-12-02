from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from pydantic import SecretStr

from app import budgets
from app.config import Settings
from app.crypto import Crypto
from app.db import Database


@pytest.fixture
def settings(tmp_path):
    return Settings(
        openrouter_api_key=SecretStr("sk-or-v1-x"), admin_token=SecretStr("a" * 40), master_secret=SecretStr("m" * 40),
        database_path=tmp_path / "b.db", per_key_daily_usd=0, per_key_weekly_usd=1.0, per_key_monthly_usd=5.0,
    )


@pytest.fixture
def db(settings):
    return Database(settings.database_path, Crypto("m" * 40))


def test_period_bounds():
    wed = date(2026, 12, 2)
    assert budgets.period_bounds("day", wed) == (wed, date(2026, 12, 3))
    assert budgets.period_bounds("week", wed) == (date(2026, 11, 30), date(2026, 12, 7))  # ISO week, Monday start
    assert budgets.period_bounds("month", date(2026, 12, 31)) == (date(2026, 12, 1), date(2027, 1, 1))
    assert budgets.period_bounds("month", date(2027, 2, 15)) == (date(2027, 2, 1), date(2027, 3, 1))


def test_weekly_limit_enforced_and_reported(db, settings):
    db.record_usage("k1", 100, 0.85)
    r = budgets.report(db, settings, "k1")
    week = next(p for p in r.periods if p.scope == "key" and p.period == "week")
    day = next(p for p in r.periods if p.scope == "key" and p.period == "day")
    assert week.percent_used == 85.0 and week.status == "warning" and week.remaining_usd == pytest.approx(0.15)
    assert day.status == "unlimited"  # 0 disables a limit
    assert any("weekly" in w for w in r.warnings)
    budgets.enforce(db, settings, "k1", 0.1)
    with pytest.raises(budgets.BudgetExceeded, match="weekly"):
        budgets.enforce(db, settings, "k1", 0.2)


def test_keys_are_isolated_but_global_limit_counts_all(db, settings):
    db.record_usage("k1", 1, 0.9)
    budgets.enforce(db, settings, "k2", 0.5)  # k2's own budget is untouched
    strict = replace(settings, global_weekly_usd=1.2)
    with pytest.raises(budgets.BudgetExceeded, match="the server"):
        budgets.enforce(db, strict, "k2", 0.5)


def test_report_without_key_is_global_only(db, settings):
    r = budgets.report(db, settings, None, now=datetime(2026, 12, 2, tzinfo=UTC))
    assert {p.scope for p in r.periods} == {"global"} and r.warnings == []
