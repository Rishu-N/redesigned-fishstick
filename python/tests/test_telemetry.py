import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app import openrouter as orx
from app.config import Settings
from app.crypto import Crypto
from app.db import Database
from app.security import Authenticator
from app.service import ChatService
from app.telemetry import heuristic_category
from tests.test_security import make_catalog

SECRET_PROMPT = "Summarize this confidential memo about project NIGHTJAR"


@pytest.mark.parametrize(("text", "label"), [
    ("Please summarize the following", "summarize"),
    ("Extract the fields as JSON", "extract"),
    ("Translate this into French", "translate"),
    ("Write a function that adds numbers", "code_gen"),
    ("Review this for bugs\n```py\nx=1\n```", "code_review"),
    ("Review my essay", "other"),  # no code fence -> not code_review
    ("What is the capital of France?", "qa"),
])
def test_heuristic_category(text, label):
    assert heuristic_category(text) == label


def make_state(tmp_path, handler):
    settings = Settings(openrouter_api_key=SecretStr("sk-or-v1-x"), admin_token=SecretStr("a" * 40),
                        master_secret=SecretStr("m" * 40), database_path=tmp_path / "t.db", max_tokens_cap=500)
    crypto = Crypto("m" * 40)
    db = Database(settings.database_path, crypto)
    catalog = make_catalog()
    state = SimpleNamespace(
        settings=settings, crypto=crypto, db=db,
        http=httpx.AsyncClient(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handler)),
        catalog=SimpleNamespace(get=lambda: _async(catalog)),
        auth=Authenticator(settings, db, crypto),
    )
    return state, ChatService(state)


async def _async(v):
    return v


def rows(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("SELECT * FROM request_log")]


async def test_successful_call_is_logged_without_prompt(tmp_path):
    def handler(req: httpx.Request):
        body = json.loads(req.content)
        assert body["max_tokens"] == 500 and "usage" not in body
        return httpx.Response(200, json={
            "model": "cheap/model", "provider": "Acme",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27, "cost": 0.00042,
                      "completion_tokens_details": {"reasoning_tokens": 3}},
        })

    state, svc = make_state(tmp_path, handler)
    await svc.complete("kid1", {"model": "cheap/model", "max_tokens": 9000,
                                "messages": [{"role": "user", "content": SECRET_PROMPT}]}, "delegate", "summarize")
    [r] = rows(state.settings.database_path)
    assert (r["completion_tokens"], r["reasoning_tokens"], r["cost_usd"], r["cost_is_estimate"]) == (7, 3, 0.00042, 0)
    assert (r["task_category"], r["category_source"], r["heuristic_category"]) == ("summarize", "caller", "summarize")
    assert (r["max_tokens_req"], r["max_tokens_cap"], r["provider"], r["status"]) == (9000, 500, "Acme", 200)
    assert r["price_in_mtok"] == 1.0 and len(r["prompt_hmac"]) == 32
    assert state.db.usage_today("kid1") == pytest.approx(0.00042)
    disk = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    assert b"NIGHTJAR" not in disk


async def test_upstream_error_is_logged_and_not_billed(tmp_path):
    state, svc = make_state(tmp_path, lambda req: httpx.Response(429, json={"error": {"message": "slow down"}}))
    with pytest.raises(orx.ProxyError):
        await svc.complete("kid1", {"model": "cheap/model", "messages": [{"role": "user", "content": "hi?"}]}, "rest")
    [r] = rows(state.settings.database_path)
    assert (r["status"], r["error_code"], r["cost_usd"], r["task_category"]) == (429, "upstream_429", None, "qa")
    assert state.db.usage_today("kid1") == 0
