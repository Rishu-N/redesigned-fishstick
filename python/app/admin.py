"""Admin UI + API. Session cookie (HttpOnly, SameSite=Strict) obtained by exchanging ADMIN_TOKEN; local-only by default."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import budgets
from .crypto import constant_time_equals
from .security import FailureThrottle, client_ip, is_admin_network
from .shortlist import MAX_SHORTLIST, ShortlistConfig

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
                        "tps": m.speed.throughput_tps_median, "context_length": m.context_length}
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
    known = {m.id for m in catalog.all}
    unknown = [m.id for m in config.models if m.id not in known]
    if unknown:
        raise ValueError(f"Unknown OpenRouter model(s): {', '.join(u[:128] for u in unknown[:5])}")
    models = list({m.id: m for m in config.models}.values())  # de-dupe, keep order
    default = config.default_model if any(m.id == config.default_model for m in models) else models[0].id
    before = {m.id for m in load_config(state.db).models}
    state.db.set_config(CONFIG_KEY, ShortlistConfig(models=models, default_model=default).model_dump())
    state.db.audit("admin.models_updated", {"by": actor, "added": sorted({m.id for m in models} - before),
                                            "removed": sorted(before - {m.id for m in models}), "default": default})
    fresh = await state.catalog.refresh()
    return len(fresh.shortlist)


@router.get("/api/search")
async def search(request: Request, _: Admin, q: str = "", output_modality: str = ""):
    catalog = await _state(request).catalog.get()
    terms = q.lower()[:100].split()
    hits = [m for m in catalog.all
            if all(t in f"{m.id} {m.name}".lower() for t in terms)
            and (not output_modality or output_modality in m.output_modalities)]
    hits.sort(key=lambda m: -m.created)
    return {"results": [m.model_dump() for m in hits[:50]]}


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
