"""Application entry point: `uvicorn app.main:app` (single worker)."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from . import admin, api
from .agents import AgentPool
from .catalog import CatalogService
from .config import Settings, get_settings
from .crypto import Crypto
from .db import Database
from .mcp_server import Overview, announce, build_mcp, current_kid, current_overview
from .media import MediaRunner
from .openrouter import ProxyError, make_http_client
from .security import (
    Authenticator,
    AuthError,
    SecurityHeaders,
    client_ip,
    configure_logging,
)
from .service import ChatService
from .tickets import Tickets
from .traffic import TrafficGuard
from .transcribe import Transcriber

log = logging.getLogger("router")


@dataclass
class AppState:
    settings: Settings
    crypto: Crypto
    db: Database
    http: httpx.AsyncClient
    catalog: CatalogService
    auth: Authenticator
    admin_local_only: bool
    chat: ChatService = field(init=False)
    transcriber: Transcriber = field(init=False)
    media: MediaRunner = field(init=False)
    agents: AgentPool = field(init=False)
    tickets: Tickets = field(init=False)
    describer: asyncio.Task | None = None

    def __post_init__(self) -> None:
        self.chat = ChatService(self)
        self.transcriber = Transcriber(self)
        self.media = MediaRunner(self)
        self.agents = AgentPool(self)
        self.tickets = Tickets(self.db)


def _error(status: int, message: str, retry_after: float | None = None) -> JSONResponse:
    headers = {"Retry-After": str(int(retry_after) + 1)} if retry_after else None
    if status == 401:
        headers = {**(headers or {}), "WWW-Authenticate": 'Bearer realm="openrouter-model-router"'}
    return JSONResponse({"error": {"message": message}}, status_code=status, headers=headers)


class McpGate:
    """Authenticates /mcp requests (Bearer key), rejects foreign browser Origins, and exposes the key id to tools."""

    def __init__(self, app: ASGIApp, get_state, allowed_origins: set[str], mcp: MCPServer):
        self.app, self.get_state, self.allowed_origins, self.mcp = app, get_state, allowed_origins, mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/mcp"):
            return await self.app(scope, receive, send)
        state: AppState = self.get_state()
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        origin = headers.get("origin")
        if origin and origin.rstrip("/") not in self.allowed_origins:
            return await _error(403, "Origin not allowed")(scope, receive, send)
        try:
            kid = state.auth.authenticate(headers.get("authorization"), client_ip(scope, state.settings))
        except AuthError as e:
            return await _error(e.status, e.message, e.retry_after)(scope, receive, send)
        overview = Overview.of(await state.catalog.get())
        announce(self.mcp, overview)
        token, overview_token = current_kid.set(kid), current_overview.set(overview)
        try:
            await self.app(scope, receive, send)
        finally:
            current_kid.reset(token)
            current_overview.reset(overview_token)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    crypto = Crypto(settings.master_secret.get_secret_value())
    db = Database(settings.database_path, crypto)
    http = make_http_client(settings)
    holder: dict[str, AppState] = {}
    catalog = CatalogService(http, lambda: admin.load_config(db), settings.catalog_refresh_seconds)
    state = AppState(settings, crypto, db, http, catalog, Authenticator(settings, db, crypto),
                     admin_local_only=os.environ.get("ADMIN_LOCAL_ONLY", "true").lower() != "false")
    holder["state"] = state

    public = urlparse(settings.public_url)
    public_origin = f"{public.scheme}://{public.netloc}"
    mcp = build_mcp(state)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        # Replies are event streams, not plain JSON: their keep-alive pings stop slow model calls from timing out.
        json_response=False,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public.netloc, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[public_origin, "http://127.0.0.1:*", "http://localhost:*", *settings.allowed_origins],
        ),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            await catalog.refresh()
        except Exception as e:  # noqa: BLE001 - startup must not fail on a network blip
            log.warning("Initial catalog build failed (%s); will retry on first request", type(e).__name__)
        db.purge_request_log()
        refresher = asyncio.create_task(catalog.run_forever())
        admin.start_describing(state)
        async with mcp.session_manager.run():
            yield
        refresher.cancel()
        state.describer.cancel()
        await state.agents.close()
        await http.aclose()
        db.close()

    app = FastAPI(
        title="OpenRouter Model Router",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
    )
    app.state.app = state

    @app.exception_handler(AuthError)
    async def _auth(_: Request, e: AuthError):
        return _error(e.status, e.message, e.retry_after)

    @app.exception_handler(ProxyError)
    async def _proxy(_: Request, e: ProxyError):
        return _error(e.status, e.message)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, e: StarletteHTTPException):
        return _error(e.status_code, str(e.detail) if e.status_code < 500 else "Server error")

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, e: RequestValidationError):
        # Report field locations only; never echo submitted values (could contain secrets/prompts).
        fields = sorted({".".join(str(p) for p in err["loc"]) for err in e.errors()})
        return _error(422, f"Invalid request: {', '.join(fields)[:300]}")

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, e: Exception):
        rid = uuid.uuid4().hex[:12]
        log.error("[%s] Unhandled %s", rid, type(e).__name__)
        return JSONResponse({"error": {"message": "Internal error", "request_id": rid}}, status_code=500)

    @app.middleware("http")
    async def reject_keys_in_url(request: Request, call_next):
        if any(k in request.query_params for k in ("key", "api_key", "token", "access_token")):
            return _error(400, "Credentials must be sent in the Authorization header, never in the URL")
        return await call_next(request)

    @app.get("/")
    async def root():
        return {"name": "openrouter-model-router", "mcp": f"{settings.public_url}/mcp",
                "rest": ["/v1/models", "/v1/models/{id}", "/v1/catalog", "/v1/recommend", "/v1/usage", "/v1/chat/completions",
                         "/v1/audio/transcriptions", "/v1/run"]}

    @app.get("/health")
    async def health():
        return {"ok": True}

    app.include_router(api.router_api)
    app.include_router(admin.router)
    app.mount("/", McpGate(mcp_app, lambda: holder["state"], {public_origin, *settings.allowed_origins}, mcp))
    app.add_middleware(TrafficGuard, settings=settings, db=db)
    app.add_middleware(SecurityHeaders, https=public.scheme == "https")
    return app


app = create_app() if os.environ.get("ROUTER_NO_AUTOCREATE") != "1" else None
