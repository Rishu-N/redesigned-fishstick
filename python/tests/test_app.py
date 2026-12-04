"""End-to-end through the real app, with OpenRouter replaced by a fake transport."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import describe, main, router, spending
from app.catalog import _audio_hour_price, provider_matches
from app.config import Settings
from app.crypto import Crypto
from app.db import Database
from app.openrouter import ProxyError
from app.traffic import TrafficGuard

STT = "microsoft/mai-transcribe-2.5"
CHAT = "deepseek/deepseek-v4.1-flash"
IMAGE, VIDEO = "x/image", "x/video"
ADMIN = "a" * 40


def listing(model_id, outputs, prompt, completion):
    return {"id": model_id, "name": model_id, "created": 1, "context_length": 0, "supported_parameters": [],
            "architecture": {"input_modalities": ["text"], "output_modalities": outputs},
            "pricing": {"prompt": prompt, "completion": completion}}


@pytest.fixture
def sent():
    return []


@pytest.fixture
def make(tmp_path, monkeypatch, sent):
    def fake(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/transcriptions"):
            sent.append(request.read())
            return httpx.Response(200, json={"text": "hello\x1b[31m world", "usage": {"seconds": 3, "cost": 0.002}})
        if request.url.path.endswith("/chat/completions"):
            sent.append(request.read())
            if b'"stream":false' in sent[-1].replace(b" ", b""):
                done = {"id": "1", "function": {"name": "finish", "arguments": '{"result": "all done"}'}}
                return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [done]}}], "usage": {"cost": 0.001}})
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"hi there"}}],"usage":{"cost":0.001}}\n\n')
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [
                listing(STT, ["transcription"], "0.1", "0"), listing(CHAT, ["text"], "0.0000001", "0.0000005"),
                listing(IMAGE, ["image"], "0", "0"), listing(VIDEO, ["video"], "0", "0"),
                listing("x/chat:batch", ["text"], "0", "0") | {"endpoints": ["/api/v1/batches"]}]})
        if request.url.path.endswith("/images"):
            sent.append(request.read())
            return httpx.Response(200, json={"data": [{"url": "https://files.example/a.png"}], "usage": {"cost": 0.04}})
        return httpx.Response(200, json={"data": {"endpoints": []}})

    async def no_describe(_state, model_id):
        return describe.Details(about=f"About {model_id}", size="1B parameters")

    monkeypatch.setattr(describe, "describe", no_describe)
    monkeypatch.setattr(main, "make_http_client", lambda _: httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(fake)))

    def build(**kw):
        settings = replace(Settings(
            openrouter_api_key=SecretStr("sk-or-x"), admin_token=SecretStr(ADMIN), master_secret=SecretStr("m" * 40),
            database_path=tmp_path / "t.db", public_url="https://router.example",
            trusted_proxy_header="fly-client-ip", trusted_proxy_cidrs=("0.0.0.0/0",)), **kw)
        return TestClient(main.create_app(settings), base_url="http://localhost:8000", client=("127.0.0.1", 5000))
    return build


def save_models(client, *ids):
    assert client.post("/admin/api/login", json={"token": ADMIN}).status_code == 200
    body = {"default_model": CHAT, "models": [{"id": i, "role": i, "tier": "budget"} for i in ids]}
    return client.put("/admin/api/config", json=body, headers={"origin": "http://localhost:8000"})


def new_key(client):
    return client.post("/admin/api/keys", json={"name": "t"}, headers={"origin": "http://localhost:8000"}).json()["key"]


def collect(client, r):
    return client.get(f"/admin/api/playground/{r.json()['job']}").json()


def mcp_result(r):
    return next(json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {"))["result"]


def kid_of(key):
    return key[4:15]  # ork_<11 characters>_<secret>; either part may contain "_"


def upload(client, token, name="private name.mp3", data=b"abc", **form):
    return client.post("/v1/audio/transcriptions", headers={"authorization": f"Bearer {token}"},
                       files={"file": (name, data)}, data=form)


def test_price_units():
    assert _audio_hour_price({"prompt": "0.1", "completion": "0"}) == 0.1            # already per hour
    assert _audio_hour_price({"prompt": "0.0001", "completion": "0"}) == 0.36        # per second
    assert _audio_hour_price({"prompt": "0.0000025", "completion": "0.00001"}) is None  # per token


def test_admin_search_save_and_transcribe(make, sent):
    with make() as client:
        assert save_models(client, CHAT, STT).json() == {"ok": True, "count": 2}
        hit = client.get("/admin/api/search?q=mai-transcribe").json()["results"][0]
        assert (hit["id"], hit["usd_per_audio_hour"], hit["input_per_mtok"]) == (STT, 0.1, None)
        r = upload(client, new_key(client))
        assert r.status_code == 200, r.text
        assert r.json()["text"] == "hello world"  # terminal escape codes stripped
        assert (r.json()["model"], r.json()["cost_usd"]) == (STT, 0.002)
        assert b"private name" not in sent[0]


def test_upload_rejections(make, sent):
    with make() as client:
        save_models(client, CHAT, STT)
        key = new_key(client)
        assert upload(client, key, name="x.exe").status_code == 415
        assert upload(client, key, data=b"").status_code == 400
        assert upload(client, key, model=CHAT).status_code == 403
        assert upload(client, key, data=b"0" * (26 * 2**20)).status_code == 413
        chat = client.post("/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                           json={"model": STT, "messages": [{"role": "user", "content": "hi"}]})
        assert chat.status_code == 400
        assert upload(client, "upl_wrong").status_code == 401
        assert not sent


def test_ticket_is_single_use_and_dies_with_its_key(make):
    with make() as client:
        save_models(client, CHAT, STT)
        kid = kid_of(new_key(client))
        tickets = client.app.state.app.tickets
        ticket = tickets.issue(kid, "audio", model=STT, language="en")
        assert upload(client, ticket).status_code == 200
        assert upload(client, ticket).status_code == 401
        assert tickets.redeem(f"Bearer {tickets.issue(kid, 'delegate')}", "audio") is None  # wrong purpose
        ticket = tickets.issue(kid, "audio", model=STT, language=None)
        client.app.state.app.db.revoke_key(kid)
        assert tickets.redeem(f"Bearer {ticket}", "audio") is None


def test_files_go_straight_to_the_cheap_model(make, sent):
    with make() as client:
        save_models(client, CHAT)
        kid = kid_of(new_key(client))

        def run(*files, **kw):
            data = {"task": "Summarise", "model": CHAT, "task_type": None, "difficulty": None} | kw
            token = client.app.state.app.tickets.issue(kid, "delegate", **data)
            return client.post("/v1/delegate", headers={"authorization": f"Bearer {token}"}, files=[("file", f) for f in files])

        assert run(("a.txt", b"hi"), ("b.txt", b"there")).status_code == 502  # the fake model only calls tools
        assert b"### a.txt" in sent[0] and b"there" in sent[0]
        assert run(("a.bin", b"\xff\xfe\x00")).status_code == 415
        assert run(("a.txt", b"x" * 500_000)).status_code == 413
        assert client.post("/v1/delegate", headers={"authorization": "Bearer upl_guess"}).status_code == 401


async def test_needs_an_enabled_model(make):
    with make() as client:
        save_models(client, CHAT)
        with pytest.raises(ProxyError, match="No transcription model"):
            await client.app.state.app.transcriber.pick(None)


def test_traffic_cut_off_spares_the_admin_tunnel(make):
    public = {"fly-client-ip": "203.0.113.5"}
    with make(monthly_traffic_gb=20_000 / 1e9) as client:
        assert [client.get("/health", headers=public).status_code for _ in range(5)] == [200, 200, 200, 503, 503]
        assert client.get("/health").status_code == 200
        assert client.get("/admin").status_code == 200


def test_traffic_survives_restart(make):
    with make(monthly_traffic_gb=1) as client:
        state = client.app.state.app
        guard = TrafficGuard(None, settings=state.settings, db=state.db)
        guard.add(2_000_000)
        assert TrafficGuard(None, settings=state.settings, db=state.db).used == 2_000_000


def test_saved_providers_are_enforced(make, sent):
    with make() as client:
        assert client.post("/admin/api/login", json={"token": ADMIN}).status_code == 200
        origin = {"origin": "http://localhost:8000"}
        models = [{"id": CHAT, "role": "", "providers": ["deepinfra/fp8", "azure"]}, {"id": STT, "role": "", "providers": ["azure"]}]
        assert client.put("/admin/api/config", json={"default_model": CHAT, "models": models}, headers=origin).status_code == 200
        body = {"model": CHAT, "messages": [{"role": "user", "content": "hi"}]}
        ask = lambda **kw: client.post("/admin/api/playground", json={**body, **kw}, headers=origin)  # noqa: E731
        assert "hi there" in ask().text
        assert ask(provider="azure").status_code == 200
        assert ask(provider="expensive").status_code == 403
        assert b'"only":["deepinfra/fp8","azure"]' in sent[0] and b'"only":["azure"]' in sent[1]
        # API callers can't route around the saved providers either
        client.post("/v1/chat/completions", headers={"authorization": f"Bearer {new_key(client)}"},
                    json={**body, "stream": True, "provider": {"only": ["expensive"]}})
        assert b"expensive" not in sent[2]
        r = client.post("/admin/api/playground/transcribe", files={"file": ("a.mp3", b"abc")}, data={"model": STT}, headers=origin)
        assert collect(client, r)["text"] == "hello world" and b'{"only": ["azure"]}' in sent[3]
        assert client.post("/admin/api/playground", json=body).status_code == 403  # no Origin: CSRF check


def test_provider_slug_rules():
    flex = {"tag": "deepinfra/fp8/flex", "service_tier": "flex"}
    assert provider_matches({"tag": "baseten/fp4/us"}, "baseten")
    assert not provider_matches({"tag": "basetenx"}, "baseten")
    assert not provider_matches(flex, "deepinfra/fp8")
    assert provider_matches(flex, "deepinfra/fp8/flex")


def test_every_model_type(make, sent):
    with make() as client:
        save_models(client, CHAT, IMAGE, VIDEO)
        origin = {"origin": "http://localhost:8000"}
        found = [m["id"] for m in client.get("/admin/api/search").json()["results"]]
        assert IMAGE in found and "x/chat:batch" not in found  # batch-only models can't be called here
        assert [m["id"] for m in client.get("/admin/api/search?output_modality=video").json()["results"]] == [VIDEO]
        r = client.post("/admin/api/playground", headers=origin,
                        json={"model": IMAGE, "input": {"prompt": "a cat", "n": 9, "provider": {"only": ["pricey"]}}})
        assert collect(client, r)["urls"] == ["https://files.example/a.png"]
        assert b"pricey" not in sent[0] and b'"n"' not in sent[0]
        auth = {"authorization": f"Bearer {new_key(client)}"}
        r = client.post("/v1/run", headers=auth, json={"model": VIDEO, "input": {"prompt": "x"}})
        assert r.status_code == 429  # unattended calls can't start videos
        assert client.post("/v1/run", headers=auth, json={"model": CHAT, "input": {}}).status_code == 400


def test_descriptions_are_written_once_and_editable(make):
    with make() as client:
        save_models(client, CHAT)
        for _ in range(50):  # written in the background
            config = client.get("/admin/api/config").json()["config"]
            if config["models"][0]["about"]:
                break
            time.sleep(0.02)
        assert config["models"][0]["about"] == f"About {CHAT}" and config["models"][0]["size"] == "1B parameters"
        config["models"][0]["about"] = "My own words"
        client.put("/admin/api/config", json=config, headers={"origin": "http://localhost:8000"})
        assert client.get("/admin/api/config").json()["config"]["models"][0]["about"] == "My own words"


def test_mcp_always_names_the_default_model_and_capabilities(make):
    with make() as client:
        save_models(client, CHAT, STT)
        headers = {"authorization": f"Bearer {new_key(client)}", "accept": "application/json, text/event-stream"}

        def rpc(method, **params):
            r = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert r.status_code == 200, r.text
            return mcp_result(r)

        hello = rpc("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "1"})
        assert f"Default model: {CHAT}" in hello["instructions"]
        assert f"- {STT}: text to transcription, $0.1/audio hour" in hello["instructions"]
        out = rpc("tools/call", name="run_agents", arguments={"tasks": [{"task": "a", "model": CHAT, "self_check": False}] * 3})
        assert [x["untrusted_result"] for x in out["structuredContent"]["agents"]] == ["all done"] * 3
        for tool, args in [("get_budget", {}), ("route_request", {"task": "Summarise this"}), ("recommend_model", {})]:
            out = rpc("tools/call", name=tool, arguments=args)["structuredContent"]
            assert out["default_model"] == CHAT
            assert out["available_models"][0] == f"{CHAT}: text to text, $0.1/$0.5"


def test_a_dropped_model_does_not_block_saving(make):
    with make() as client:
        save_models(client, CHAT)
        state = client.app.state.app
        stored = state.db.get_config("shortlist")
        stored["models"].append({"id": "gone/model:batch", "role": "", "about": "x"})
        state.db.set_config("shortlist", stored)
        assert save_models(client, CHAT, "gone/model:batch").json() == {"ok": True, "count": 1}
        assert save_models(client, CHAT, "never/existed").status_code == 400


# ---- regressions found in review
def test_oversized_bodies_are_refused_before_being_read(make):
    with make() as client:
        for headers in ({"content-length": "200000000"}, {"transfer-encoding": "chunked"}):
            r = client.post("/v1/run", headers=headers, content=b"" if "content-length" in headers else iter([b"x"]))
            assert r.status_code == 413
        assert client.post("/v1/run", json={"model": "x", "input": {}}).status_code == 401


def test_only_plain_function_tools_are_forwarded(make, sent):
    with make() as client:
        save_models(client, CHAT)
        tool = {"type": "function", "function": {"name": "f", "parameters": {}}}
        client.post("/v1/chat/completions", headers={"authorization": f"Bearer {new_key(client)}"}, json={
            "model": CHAT, "messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "openrouter:web_search"}, tool]})
        assert b"web_search" not in sent[0] and b'"function"' in sent[0]


def test_over_budget_keys_can_still_use_free_tools(make):
    with make() as client:
        save_models(client, CHAT)
        key = new_key(client)
        client.app.state.app.db.record_usage(kid_of(key), 0, 99)
        headers = {"authorization": f"Bearer {key}", "accept": "application/json, text/event-stream"}
        call = lambda name, args: mcp_result(client.post("/mcp", headers=headers, json={  # noqa: E731
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}))
        assert not call("get_budget", {}).get("isError")
        blocked = call("chat", {"model": CHAT, "messages": [{"role": "user", "content": "hi"}]})
        assert blocked["isError"] and "daily budget" in blocked["content"][0]["text"]


async def test_parallel_calls_cannot_overspend(make):
    with make(per_key_daily_usd=0.0015, per_request_max_usd=0) as client:
        save_models(client, CHAT)
        state = client.app.state.app
        body = {"model": CHAT, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4000}
        results = await asyncio.gather(*(state.chat.complete("k", dict(body), "chat") for _ in range(20)), return_exceptions=True)
        assert any(isinstance(r, ProxyError) and r.status == 429 for r in results)
        done = sum(not isinstance(r, Exception) for r in results)
        assert state.db.usage_today("k") == pytest.approx(done * 0.001)


async def test_stream_is_closed_even_if_never_read(make):
    with make() as client:
        save_models(client, CHAT)
        state = client.app.state.app
        for _ in range(10):  # more than the 4 slots a key has
            stream = await state.chat.stream("k", {"model": CHAT, "messages": [{"role": "user", "content": "hi"}]})
            await stream.aclose()
            await stream.aclose()
        assert state.auth.concurrency("k")._value == state.settings.max_concurrent_per_key


def test_profiling_huge_single_line_text_is_fast():
    text = '{"q": "select a"}, ' * 20_000
    started = time.perf_counter()
    router.profile_request([{"role": "user", "content": text}])
    assert time.perf_counter() - started < 1


def test_spending_per_model(make):
    with make() as client:
        save_models(client, CHAT, STT)
        assert upload(client, new_key(client)).status_code == 200
        db = client.app.state.app.db
        db._exec("INSERT INTO model_usage VALUES ('2025-11-30', ?, 2, 10, 1.5), ('2025-12-01', ?, 1, 5, 0.5)", (CHAT, CHAT))
        for by, expected in [("day", {}), ("week", {"2025-11-24": 1.5, "2025-12-01": 0.5}), ("month", {"2025-11-01": 1.5, "2025-12-01": 0.5}),
                             ("year", {"2025-01-01": 2.0})]:
            r = spending.report(db, by, date(2025, 12, 2) if by != "day" else None)
            got = {str(p): m.by_period[i] for m in r.models if m.model == CHAT for i, p in enumerate(r.periods) if m.by_period[i]}
            assert got == expected, by
        today = client.get("/admin/api/spending?by=day").json()
        assert [(m["model"], round(m["usd"], 6)) for m in today["models"]] == [(STT, 0.002)] and len(today["periods"]) == 30


def test_past_spending_is_filled_in(tmp_path):
    crypto = Crypto("m" * 40)
    db = Database(tmp_path / "x.db", crypto)
    db.record_usage("k", 0, 1.0)
    db._exec("DELETE FROM model_usage")  # as if upgrading from before it existed
    db.close()
    assert [(r["model"], r["usd"]) for r in Database(tmp_path / "x.db", crypto).model_usage()] == [("other", 1.0)]
