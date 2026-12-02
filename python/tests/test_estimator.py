import time
from dataclasses import replace

import httpx
import pytest

from app import openrouter as orx
from app import router
from app.estimator import MIN_SAMPLES, Estimator
from tests.test_router import catalog  # noqa: F401  (fixture)
from tests.test_telemetry import make_state

PROFILE = router.profile_request([{"role": "user", "content": "Summarize: the meeting moved to Friday."}])


def log_rows(db, model_id, task, tokens):
    base = {"kid": "k", "endpoint": "delegate", "input_chars": 10, "est_input_tokens": 3, "message_count": 1,
            "system_chars": 0, "last_user_chars": 10, "image_parts": 0, "file_parts": 0, "audio_parts": 0,
            "max_tokens_cap": 4096, "json_mode": 0, "tools_count": 0, "category_source": "caller",
            "heuristic_category": task, "cost_is_estimate": 0, "status": 200}
    for t in tokens:
        db.log_request({**base, "at_ms": int(time.time() * 1000), "model_id": model_id, "task_category": task,
                        "completion_tokens": t})


def test_rules_until_enough_history_then_history(tmp_path):
    state, _ = make_state(tmp_path, lambda r: httpx.Response(500))
    est = Estimator(state.db, max_tokens_cap=4096, ttl_seconds=0)
    first = est.estimate("cheap/model", PROFILE)
    assert first.source == "rules" and first.upper_output_tokens == 3 * first.typical_output_tokens

    log_rows(state.db, "cheap/model", "summarize", [100] * (MIN_SAMPLES - 4) + [400, 400, 400, 500])
    hist = est.estimate("cheap/model", PROFILE)
    assert hist.source == "history" and hist.samples == MIN_SAMPLES
    assert hist.typical_output_tokens == 100 and hist.upper_output_tokens == 480  # p90 (nearest rank) = 400, x1.2 margin
    assert est.estimate("cheap/model", PROFILE, max_tokens=300).upper_output_tokens == 300  # capped


def test_router_walks_down_list_to_fit_limit(catalog):  # noqa: F811
    profile = router.profile_request([{"role": "user", "content": "Write a function to dedupe a list"}],
                                     difficulty_hint="medium")
    unlimited = router.route(catalog, profile)
    assert unlimited.model == "mid/model"  # cheapest model clearing the medium bar

    tight = router.route(catalog, profile, max_cost_usd=unlimited.candidates[0].upper_cost_usd / 2)
    assert tight.model != "mid/model" and "exceeds limit" in tight.excluded["mid/model"]

    none_fit = router.route(catalog, profile, max_cost_usd=0.0)
    assert none_fit.model is None and "exceeds the limit" in none_fit.reason


async def test_per_request_cap_blocks_expensive_calls(tmp_path):
    state, svc = make_state(tmp_path, lambda r: httpx.Response(200, json={"choices": [], "usage": {}}))
    state.settings = replace(state.settings, per_request_max_usd=0.0000001)
    svc.state = state
    with pytest.raises(orx.ProxyError) as e:
        await svc.complete("k", {"model": "cheap/model", "messages": [{"role": "user", "content": "hi"}]}, "rest")
    assert e.value.status == 429 and "per-request cap" in e.value.message


def test_admin_flag_on_keys(tmp_path):
    state, _ = make_state(tmp_path, lambda r: httpx.Response(500))
    state.db.create_key("aaaaaaaaaaa", "mac1", "ops", is_admin=True)
    state.db.create_key("bbbbbbbbbbb", "mac2", "user")
    assert state.db.key_is_admin("aaaaaaaaaaa") and not state.db.key_is_admin("bbbbbbbbbbb")
    state.db.revoke_key("aaaaaaaaaaa")
    assert not state.db.key_is_admin("aaaaaaaaaaa")


def test_load_config_returns_a_copy_of_the_defaults(tmp_path):
    from app.admin import load_config
    from app.shortlist import DEFAULT_CONFIG, ShortlistEntry

    state, _ = make_state(tmp_path, lambda r: httpx.Response(500))
    cfg = load_config(state.db)
    cfg.models.append(ShortlistEntry(id="x/y", role="r"))
    assert all(m.id != "x/y" for m in DEFAULT_CONFIG.models)
