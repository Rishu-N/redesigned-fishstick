"""Admin UI + API. Session cookie (HttpOnly, SameSite=Strict) obtained by exchanging ADMIN_TOKEN; local-only by default."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from . import budgets, describe, spending
from . import openrouter as orx
from .crypto import constant_time_equals
from .security import FailureThrottle, client_ip, is_admin_network
from .shortlist import MAX_SHORTLIST, ShortlistConfig

log = logging.getLogger("router.admin")
STATIC = Path(__file__).parent / "static"
COOKIE = "router_admin"
SESSION_TTL = 8 * 3600
CONFIG_KEY = "shortlist"

router = APIRouter(prefix="/admin")
_admin_throttle = FailureThrottle(cooldown=5, lockout_after=5, window=3600, lockout=3600)


def _state(request: Request):
    return request.app.state.app


def _sid_mac(request: Request, sid: str) -> str:
    key = _state(request).settings.master_secret.get_secret_value().encode()
    return hmac.new(key, b"admin-session/" + sid.encode(), hashlib.sha256).hexdigest()


def guard_access(request: Request) -> None:
    """Admin is reachable only from this machine directly (not via tunnel/proxy) unless ADMIN_LOCAL_ONLY=false."""
    state = _state(request)
    if state.admin_local_only and not is_admin_network(request, state.settings):
        raise HTTPException(404)


def require_admin(request: Request) -> None:
    guard_access(request)
    sid = request.cookies.get(COOKIE)
    if not sid or not _state(request).db.session_valid(_sid_mac(request, sid)):
        raise HTTPException(401, "Not signed in")
    if request.method not in ("GET", "HEAD"):  # CSRF: same-origin only for mutations
        origin = request.headers.get("origin")
        if origin is None or origin.rstrip("/") != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Bad origin")


Admin = Annotated[None, Depends(require_admin)]


def load_config(db) -> ShortlistConfig:
    from .shortlist import DEFAULT_CONFIG

    stored = db.get_config(CONFIG_KEY)
    return ShortlistConfig.model_validate(stored) if stored else DEFAULT_CONFIG.model_copy(deep=True)


# ---------------------------------------------------------------- pages
@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
async def page(_: Annotated[None, Depends(guard_access)]):
    return FileResponse(STATIC / "index.html")


@router.get("/app.js", include_in_schema=False)
async def js(_: Annotated[None, Depends(guard_access)]):
    return FileResponse(STATIC / "app.js", media_type="text/javascript")


@router.get("/app.css", include_in_schema=False)
async def css(_: Annotated[None, Depends(guard_access)]):
    return FileResponse(STATIC / "app.css", media_type="text/css")


# ---------------------------------------------------------------- session
class Login(BaseModel):
    token: str = Field(max_length=512)


@router.post("/api/login")
async def login(request: Request, body: Login, response: Response, _: Annotated[None, Depends(guard_access)]):
    state = _state(request)
    ip = client_ip(request, state.settings)
    if (wait := _admin_throttle.retry_after(ip)) > 0:
        raise HTTPException(429, "Too many attempts", headers={"Retry-After": str(int(wait) + 1)})
    if not constant_time_equals(body.token, state.settings.admin_token.get_secret_value()):
        _admin_throttle.record_failure(ip)
        state.db.audit("admin.login_failed", {"ip": ip})
        raise HTTPException(401, "Invalid admin token")
    sid = secrets.token_urlsafe(32)
    state.db.create_session(_sid_mac(request, sid), SESSION_TTL)
    state.db.audit("admin.login", {"ip": ip})
    response.set_cookie(COOKIE, sid, max_age=SESSION_TTL, httponly=True, samesite="strict", path="/admin",
                        secure=request.url.scheme == "https")
    return {"ok": True}


@router.post("/api/logout")
async def logout(request: Request, response: Response, _: Admin):
    _state(request).db.delete_session(_sid_mac(request, request.cookies.get(COOKIE, "")))
    response.delete_cookie(COOKIE, path="/admin")
    return {"ok": True}


# ---------------------------------------------------------------- models
@router.get("/api/config")
async def get_config(request: Request, _: Admin):
    state = _state(request)
    catalog = await state.catalog.get()
    return {
        "config": load_config(state.db).model_dump(),
        "live": {m.id: {"input_per_mtok": m.pricing.input_per_mtok, "output_per_mtok": m.pricing.output_per_mtok,
                        "usd_per_audio_hour": m.pricing.usd_per_audio_hour,
                        "tps": m.speed.throughput_tps_median, "context_length": m.context_length,
                        "kind": m.kind, "voices": m.voices,
                        "inputs": m.input_modalities, "outputs": m.output_modalities}
                 for m in catalog.shortlist},
        "updated_at": catalog.updated_at,
        "max": MAX_SHORTLIST,
        "public_url": state.settings.public_url,
        "budget": budgets.report(state.db, state.settings, None).model_dump(),
    }


@router.put("/api/config")
async def put_config(request: Request, body: ShortlistConfig, _: Admin):
    try:
        count = await save_config(_state(request), body, actor="admin_ui")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True, "count": count}


async def save_config(state, config: ShortlistConfig, actor: str) -> int:
    """Validate, persist and apply a shortlist config (used by the admin UI and the admin MCP tools)."""
    catalog = await state.catalog.get()
    before = {m.id for m in load_config(state.db).models}
    known = {m.id for m in catalog.all} | before  # a saved model that OpenRouter drops must not block saving the rest
    unknown = [m.id for m in config.models if m.id not in known]
    if unknown:
        raise ValueError(f"Unknown OpenRouter model(s): {', '.join(u[:128] for u in unknown[:5])}")
    models = list({m.id: m for m in config.models}.values())  # de-dupe, keep order
    default = config.default_model if any(m.id == config.default_model for m in models) else models[0].id
    state.db.set_config(CONFIG_KEY, ShortlistConfig(models=models, default_model=default).model_dump())
    state.db.audit("admin.models_updated", {"by": actor, "added": sorted({m.id for m in models} - before),
                                            "removed": sorted(before - {m.id for m in models}), "default": default})
    fresh = await state.catalog.refresh()
    start_describing(state)
    return len(fresh.shortlist)


def start_describing(state) -> None:
    """Write missing model details in the background: the free model that does it can take a minute."""
    if state.describer is None or state.describer.done():
        state.describer = asyncio.create_task(_describe_saved(state))


async def _describe_saved(state) -> None:
    try:
        while missing := [m for m in load_config(state.db).models if not m.about.strip()]:
            await describe.fill(state, missing)
            config, written = load_config(state.db), {m.id: m for m in missing}  # reload: it may have been edited meanwhile
            for m in config.models:
                if not m.about.strip() and m.id in written:
                    for f in describe.Details.model_fields:
                        setattr(m, f, getattr(written[m.id], f))
            state.db.set_config(CONFIG_KEY, config.model_dump())
            await state.catalog.refresh()
    except Exception as e:  # noqa: BLE001 - details are optional
        log.warning("Could not describe saved models: %s", type(e).__name__)


@router.get("/api/search")
async def search(request: Request, _: Admin, q: str = "", output_modality: str = ""):
    catalog = await _state(request).catalog.get()
    terms = q.lower()[:100].split()
    hits = [m for m in catalog.all
            if all(t in f"{m.id} {m.name}".lower() for t in terms)
            and (not output_modality or output_modality in m.output_modalities)]
    hits.sort(key=lambda m: -m.created)
    return {"total": len(hits), "results": [m.model_dump() for m in hits[:100]]}


@router.get("/api/spending")
async def spending_report(request: Request, _: Admin, by: spending.By = "day"):
    return spending.report(_state(request).db, by)


@router.get("/api/providers")
async def providers(request: Request, _: Admin, model: Annotated[str, Query(max_length=128)]):
    return {"providers": [p.model_dump() for p in await _state(request).catalog.providers(model)]}


# ---------------------------------------------------------------- playground
_jobs: dict[str, asyncio.Task] = {}
PLAYGROUND = "playground"  # usage is recorded (and budgeted) under this name, like an API key


class PlaygroundBody(BaseModel):
    model: str = Field(max_length=128)
    provider: str | None = Field(None, max_length=80)
    messages: list[dict] = Field(default_factory=list, max_length=200)  # chat models
    temperature: float | None = Field(None, ge=0, le=2)
    max_tokens: int | None = Field(None, gt=0)
    input: dict = Field(default_factory=dict)  # every other type


def _start(coro) -> dict:
    """Run in the background: browsers give up on requests that stay silent for a minute, and videos take several."""
    for old in [k for k, t in _jobs.items() if t.done()][:-3]:  # results nobody collected
        del _jobs[old]
    job = secrets.token_urlsafe(16)
    _jobs[job] = asyncio.create_task(coro)
    return {"job": job}


async def _run(state, body: PlaygroundBody) -> dict:
    started = time.monotonic()
    # You clicked Send yourself, so the per-request cap for unattended calls doesn't apply. Budgets still do.
    r = (await state.media.run(PLAYGROUND, body.model, body.input, body.provider, enforce_cap=False)).brief()
    text = orx.untrusted(json.dumps(r.data, indent=2, ensure_ascii=False)) if r.data is not None else ""
    return {"text": text, "urls": r.urls, "kind": r.kind, "seconds": round(time.monotonic() - started, 1),
            "cost_usd": r.cost_usd}


@router.post("/api/playground")
async def playground(request: Request, body: PlaygroundBody, _: Admin):
    state = _state(request)
    model = (await state.catalog.get()).get(body.model)
    if model is None or model.kind == "chat":  # streamed, so replies appear as they're written
        raw = body.model_dump(exclude={"input"}, exclude_none=True) | {"stream": True}
        return orx.StreamResponse(await state.chat.stream(PLAYGROUND, raw))
    return _start(_run(state, body))


@router.post("/api/playground/transcribe")
async def playground_transcribe(request: Request, _: Admin):
    state, started = _state(request), time.monotonic()
    form = await request.form(max_files=1, max_fields=3)
    file = form.get("file")
    if not isinstance(file, UploadFile):
        raise HTTPException(400, "Choose an audio file first")

    async def work() -> dict:
        try:
            r = await state.transcriber.run(PLAYGROUND, str(form.get("model") or ""), file, None, str(form.get("provider") or "") or None)
        finally:
            await form.close()
        return {"text": r.text, "urls": [], "kind": "transcription", "seconds": round(time.monotonic() - started, 1),
                "cost_usd": r.cost_usd}
    return _start(work())


@router.get("/api/playground/{job}")
async def playground_result(job: str, _: Admin):
    """Waits up to 20 s for the result; `pending` means ask again."""
    task = _jobs.get(job)
    if task is None:
        raise HTTPException(404, "That request is gone (the server may have restarted)")
    await asyncio.wait({task}, timeout=20)
    if not task.done():
        return {"pending": True}
    _jobs.pop(job, None)
    return task.result()


# ---------------------------------------------------------------- keys
class NewKeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[\w .-]+$")
    admin: bool = Field(False, description="Allow this key to manage models through the admin MCP tools")


@router.get("/api/keys")
async def list_keys(request: Request, _: Admin):
    state = _state(request)
    usage = state.db.usage_summary()
    return {"keys": [{**k.__dict__, "today": usage.get(k.kid)} for k in state.db.list_keys()],
            "daily_budget_usd": state.settings.per_key_daily_usd}


@router.post("/api/keys")
async def create_key(request: Request, body: NewKeyBody, _: Admin):
    state = _state(request)
    key = state.crypto.new_key()
    state.db.create_key(key.kid, state.crypto.mac(key.secret), body.name, body.admin)
    state.db.audit("admin.key_created", {"kid": key.kid, "admin": body.admin})
    return {"key": key.full, "kid": key.kid, "name": body.name}


@router.delete("/api/keys/{kid}")
async def revoke_key(request: Request, kid: str, _: Admin):
    state = _state(request)
    if not state.db.revoke_key(kid[:32]):
        raise HTTPException(404, "Key not found")
    state.db.audit("admin.key_revoked", {"kid": kid[:32]})
    return {"ok": True}


@router.get("/api/audit")
async def audit(request: Request, _: Admin):
    return {"events": _state(request).db.recent_audit()}
