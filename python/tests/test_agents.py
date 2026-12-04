"""The agent loop, with a scripted model in place of OpenRouter."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import agents
from app.agents import AgentPool
from app.openrouter import ProxyError


def call(name, **args):
    return {"tool_calls": [{"id": f"c-{name}", "function": {"name": name, "arguments": json.dumps(args)}}]}


class FakeChat:
    """Replies with `script` in order (the last one repeats) and records how many calls overlap."""

    def __init__(self, *script, delay=0.0, cost=0.001):
        self.script, self.delay, self.cost = list(script), delay, cost
        self.bodies, self.active, self.peak = [], 0, 0

    async def complete(self, _kid, body, *_, **__):
        self.bodies.append(json.loads(json.dumps(body)))
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(self.delay)
        self.active -= 1
        reply = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(reply, Exception):
            raise reply
        return {"choices": [{"message": reply}], "usage": {"cost": self.cost}}


def pool(chat, limit=0):
    return AgentPool(SimpleNamespace(chat=chat, settings=SimpleNamespace(memory_limit_mb=limit)))


def start(p, **kw):
    return p.start("kid", "do it", None, **{"model": "m", "difficulty": None, "max_cost_usd": 0.1, "check": False, **kw})


async def test_loops_until_finished():
    chat = FakeChat({"content": "thinking"}, {"content": "more"}, call("finish", result="answer"))
    p = pool(chat)
    a = start(p)
    await p.wait([a], 2)
    assert (a.status, a.result, a.steps) == ("done", "answer", 3)
    assert a.messages == []  # history freed


async def test_self_check_keeps_or_replaces_the_draft():
    for verdict, expected in [("OK", "draft"), ("better", "better")]:
        p = pool(FakeChat(call("finish", result="draft"), call("finish", result=verdict)))
        a = start(p, check=True)
        await p.wait([a], 2)
        assert a.result == expected


async def test_web_search_pauses_for_claude():
    chat = FakeChat(call("web_search", queries=["q1", "q2"]), call("finish", result="done"))
    p = pool(chat)
    a = start(p)
    await p.wait([a], 2)
    assert a.status == "waiting" and [r.text for r in a.requests] == ["q1", "q2"]
    with pytest.raises(ProxyError):
        p.reply(a, ["only one"])
    p.reply(a, ["r1", "r2"])
    await p.wait([a], 2)
    assert a.status == "done"
    tool = chat.bodies[-1]["messages"][-1]
    assert tool["role"] == "tool" and "r1" in tool["content"] and "r2" in tool["content"]


async def test_three_run_at_once_and_waiting_frees_a_slot():
    chat = FakeChat(call("finish", result="x"), delay=0.02)
    p = pool(chat)
    many = [start(p) for _ in range(agents.MAX_OPEN)]
    with pytest.raises(ProxyError, match="can be open"):
        start(p)
    await asyncio.gather(*(a.task for a in many))
    assert chat.peak == 3 and all(a.status == "done" for a in many)

    p = pool(FakeChat(call("ask", question="?")))
    waiting = [start(p) for _ in range(3)]
    await asyncio.sleep(0.05)
    assert all(a.status == "waiting" for a in waiting) and p._slots._value == 3
    await p.close()
    assert all(a.status == "stopped" for a in waiting) and p._slots._value == 3


async def test_step_and_cost_limits_end_the_loop():
    p = pool(FakeChat({"content": "still going"}))
    a = start(p)
    await p.wait([a], 5)
    assert a.status == "done" and a.steps == agents.MAX_STEPS
    p = pool(FakeChat({"content": "pricey"}, cost=0.09))
    a = start(p)
    await p.wait([a], 5)
    assert a.steps == 2


async def test_retries_then_reports_errors(monkeypatch):
    monkeypatch.setattr(agents, "RETRY_DELAYS", (0, 0))
    p = pool(FakeChat(ProxyError(429, "busy", retryable=True), call("finish", result="ok")))
    a = start(p)
    await p.wait([a], 2)
    assert a.result == "ok"
    p = pool(FakeChat(ProxyError(400, "bad request")))
    a = start(p)
    await p.wait([a], 2)
    assert (a.status, a.error) == ("failed", "bad request")


async def test_agents_are_private_to_their_key(monkeypatch):
    p = pool(FakeChat(call("finish", result="x")), limit=100)
    a = start(p)
    with pytest.raises(ProxyError):
        p.get("someone-else", a.id)
    monkeypatch.setattr(agents, "used_mb", lambda: 200)
    with pytest.raises(ProxyError, match="memory"):
        start(p)
    await a.task


def test_history_is_trimmed():
    messages = [{"role": "tool", "content": "x" * 50_000} for _ in range(10)]
    AgentPool._trim(messages)
    assert len(messages[0]["content"]) < 600 and len(messages[-1]["content"]) == 50_000


async def test_draft_survives_a_failed_self_check():
    p = pool(FakeChat(call("finish", result="draft"), ProxyError(429, "over budget")))
    a = start(p, check=True)
    await p.wait([a], 2)
    assert (a.status, a.result) == ("done", "draft")


async def test_cut_off_tool_calls_are_repaired():
    broken = {"tool_calls": [{"id": "1", "function": {"name": "finish", "arguments": '{"result": "unfini'}}]}
    chat = FakeChat(broken, call("finish", result="ok"))
    p = pool(chat)
    a = start(p)
    await p.wait([a], 2)
    assert a.result == "ok"
    assert chat.bodies[-1]["messages"][-2]["tool_calls"][0]["function"]["arguments"] == "{}"


async def test_cost_limit_leaves_room_for_the_last_step():
    chat = FakeChat({"content": "pricey"}, cost=0.02)
    p = pool(chat)
    a = start(p, max_cost_usd=0.1)
    await p.wait([a], 5)
    assert a.cost <= 0.1
