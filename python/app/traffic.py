"""Request size limit, and a monthly data-transfer cut-off so a busy (or abused) server can't push the hosting bill past a fixed budget.

Only public requests count: those that came through the hosting proxy. The private admin tunnel and the platform's own
health checks carry no proxy header, so they're free and keep working after the cut-off.
"""

from __future__ import annotations

from datetime import UTC, datetime

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings
from .db import Database

CONFIG_KEY = "traffic"
MAX_BODY = 4_000_000
MAX_UPLOAD = 26_300_000  # audio files, and images sent from the admin page
OVERHEAD = 6_000  # TLS handshake + headers, per request
FLUSH_EVERY = 1_000_000


def _month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


class TrafficGuard:
    def __init__(self, app: ASGIApp, *, settings: Settings, db: Database):
        self.app, self.db = app, db
        self.limit = int(settings.monthly_traffic_gb * 1e9)
        self.header = (settings.trusted_proxy_header or "").lower().encode()
        saved = db.get_config(CONFIG_KEY) or {}
        self.month = _month()
        self.used = int(saved.get("bytes", 0)) if saved.get("month") == self.month else 0
        self._unsaved = 0

    def add(self, n: int) -> None:
        if (month := _month()) != self.month:
            self.month, self.used, self._unsaved = month, 0, FLUSH_EVERY
        self.used += n
        self._unsaved += n
        if self._unsaved >= FLUSH_EVERY:
            self.db.set_config(CONFIG_KEY, {"month": self.month, "bytes": self.used})
            self._unsaved = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        # Checked on headers alone: FastAPI reads a whole JSON body into memory before it checks the API key.
        headers = {k.lower(): v for k, v in scope["headers"]}
        uploads = scope["path"] == "/v1/audio/transcriptions" or scope["path"].startswith("/admin/")
        length = headers.get(b"content-length", b"0")
        if b"transfer-encoding" in headers or not length.isdigit() or int(length) > (MAX_UPLOAD if uploads else MAX_BODY):
            return await JSONResponse({"error": {"message": "Request too large"}}, 413)(scope, receive, send)
        public = bool(self.header) and self.header in headers
        if not public or self.limit <= 0:
            return await self.app(scope, receive, send)
        self.add(OVERHEAD)
        if self.used > self.limit:
            error = {"error": {"message": "Monthly data limit reached. The server is back on the 1st."}}
            return await JSONResponse(error, 503)(scope, receive, send)

        async def counted_receive():
            message = await receive()
            # Uploads are counted twice: they're forwarded to OpenRouter as well.
            self.add(2 * len(message.get("body") or b""))
            return message

        async def counted_send(message):
            self.add(len(message.get("body") or b""))
            await send(message)

        await self.app(scope, counted_receive, counted_send)
