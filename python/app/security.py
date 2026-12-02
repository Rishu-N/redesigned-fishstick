"""Authentication, throttling, client-IP resolution, security headers and log redaction."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from . import budgets
from .config import Settings
from .crypto import Crypto
from .db import Database

log = logging.getLogger("router.security")

# --------------------------------------------------------------------------------------------------------------------
# Client IP
# --------------------------------------------------------------------------------------------------------------------
PROXY_HEADERS = ("cf-connecting-ip", "fly-client-ip", "x-forwarded-for", "x-real-ip", "forwarded")


def _in_networks(ip: str, networks: tuple[str, ...]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:  # ::ffff:127.0.0.1 from dual-stack sockets
        addr = addr.ipv4_mapped
    return any(addr in ipaddress.ip_network(n, strict=False) for n in networks)


def client_ip(scope_or_request: Request | Scope, settings: Settings) -> str:
    """Resolve the caller's IP.

    `trusted_proxy_header` is honoured only when the direct peer is in `trusted_proxy_cidrs` (a local reverse proxy by
    default; on Fly.io every peer is Fly's proxy because machines have no public interface). IPv6 addresses are
    bucketed by /64 so one host can't rotate through its prefix.
    """
    scope = scope_or_request.scope if isinstance(scope_or_request, Request) else scope_or_request
    peer = (scope.get("client") or ("unknown", 0))[0]
    ip = peer
    if settings.trusted_proxy_header and _in_networks(peer, settings.trusted_proxy_cidrs):
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        forwarded = headers.get(settings.trusted_proxy_header.lower(), "")
        # For X-Forwarded-For take the right-most entry (added by our proxy), never the client-controlled left side.
        ip = forwarded.split(",")[-1].strip() or peer
    try:
        addr = ipaddress.ip_address(ip)
        if addr.version == 6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return str(addr)
    except ValueError:
        return "unknown"


def is_admin_network(request: Request, settings: Settings) -> bool:
    """True only for requests from `admin_networks` (this machine by default; Fly's private WireGuard network on Fly)
    that did NOT come through a public proxy or tunnel (those always add a client-IP header)."""
    peer = request.client.host if request.client else ""
    proxied = any(h in request.headers for h in PROXY_HEADERS)
    return _in_networks(peer, settings.admin_networks) and not proxied


# --------------------------------------------------------------------------------------------------------------------
# Failed-auth throttle
# --------------------------------------------------------------------------------------------------------------------
@dataclass
class _Bucket:
    blocked_until: float = 0.0
    failures: deque[float] | None = None


class FailureThrottle:
    """Per-IP throttle for FAILED authentication.

    - After a failure the IP gets one more attempt per `cooldown` seconds (default 5s).
    - `lockout_after` failures within `window` seconds lock the IP out for `lockout` seconds.
    - Valid credentials are never blocked (256-bit keys can't be guessed; blocking them would let an attacker lock
      out legitimate users behind the same NAT).
    - check + record happen synchronously (no await in between), so parallel requests can't sneak extra guesses in.
    - Memory is bounded (LRU).
    """

    def __init__(self, *, cooldown: float, lockout_after: int, window: float, lockout: float, max_ips: int = 100_000):
        self.cooldown, self.lockout_after, self.window, self.lockout = cooldown, lockout_after, window, lockout
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._max = max_ips
        self._global: deque[float] = deque()  # global failure rate, for alerting on distributed guessing

    def retry_after(self, ip: str) -> float:
        b = self._buckets.get(ip)
        return max(0.0, b.blocked_until - time.monotonic()) if b else 0.0

    def record_failure(self, ip: str) -> float:
        now = time.monotonic()
        b = self._buckets.pop(ip, None) or _Bucket(failures=deque())
        self._buckets[ip] = b
        if len(self._buckets) > self._max:
            self._buckets.popitem(last=False)
        assert b.failures is not None
        while b.failures and now - b.failures[0] > self.window:
            b.failures.popleft()
        b.failures.append(now)
        penalty = self.lockout if len(b.failures) >= self.lockout_after else self.cooldown
        b.blocked_until = max(b.blocked_until, now + penalty)

        self._global.append(now)
        while self._global and now - self._global[0] > 60:
            self._global.popleft()
        if len(self._global) in (300, 1000, 5000):
            log.warning("High global auth-failure rate: %d failures in the last minute", len(self._global))
        return b.blocked_until - now


# --------------------------------------------------------------------------------------------------------------------
# API key auth + per-key limits
# --------------------------------------------------------------------------------------------------------------------
class AuthError(Exception):
    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status, self.message, self.retry_after = status, message, retry_after


class SlidingWindowLimiter:
    def __init__(self, limit: int, window: float = 60.0):
        self.limit, self.window = limit, window
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self._hits.setdefault(key, deque())
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


class Authenticator:
    def __init__(self, settings: Settings, db: Database, crypto: Crypto):
        self.settings, self.db, self.crypto = settings, db, crypto
        self.throttle = FailureThrottle(cooldown=5, lockout_after=20, window=600, lockout=900)
        self.rate = SlidingWindowLimiter(settings.per_key_rpm)
        self._concurrency: dict[str, asyncio.Semaphore] = {}
        self.global_concurrency = asyncio.Semaphore(16)

    def authenticate(self, authorization: str | None, ip: str) -> str:
        """Return the key id (kid) or raise AuthError. Synchronous by design (atomic check+record)."""
        token = authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else None
        parsed = self.crypto.parse_key(token)
        mac = self.db.get_key_mac(parsed[0]) if parsed else None
        if parsed and mac and self.crypto.verify(parsed[1], mac):
            kid = parsed[0]
            if not self.rate.allow(kid):
                raise AuthError(429, "Rate limit exceeded for this API key", 60)
            self.db.touch_key(kid)
            return kid

        wait = self.throttle.retry_after(ip)
        if wait > 0:
            raise AuthError(429, "Too many failed authentication attempts", wait)
        cooldown = self.throttle.record_failure(ip)
        raise AuthError(401, "Invalid or missing API key", cooldown)

    def check_budget(self, kid: str) -> None:
        try:
            budgets.enforce(self.db, self.settings, kid)
        except budgets.BudgetExceeded as e:
            raise AuthError(429, e.message) from None

    def concurrency(self, kid: str) -> asyncio.Semaphore:
        return self._concurrency.setdefault(kid, asyncio.Semaphore(self.settings.max_concurrent_per_key))


# --------------------------------------------------------------------------------------------------------------------
# Security headers (pure ASGI so it also covers the mounted MCP app and streaming responses)
# --------------------------------------------------------------------------------------------------------------------
API_CSP = "default-src 'none'; frame-ancestors 'none'"
ADMIN_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


class SecurityHeaders:
    def __init__(self, app: ASGIApp, *, https: bool):
        self.app, self.https = app, https

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        is_admin_page = scope["path"].startswith("/admin") and not scope["path"].startswith("/admin/api")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in (b"server", b"x-powered-by")]
                extra = {
                    b"x-content-type-options": b"nosniff",
                    b"x-frame-options": b"DENY",
                    b"referrer-policy": b"no-referrer",
                    b"cross-origin-resource-policy": b"same-origin",
                    b"cache-control": b"no-store",
                    b"content-security-policy": (ADMIN_CSP if is_admin_page else API_CSP).encode(),
                }
                if self.https:
                    extra[b"strict-transport-security"] = b"max-age=31536000; includeSubDomains"
                existing = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in extra.items() if k not in existing or k == b"content-security-policy"]
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# --------------------------------------------------------------------------------------------------------------------
# Log redaction: secrets must never reach logs, even via exceptions
# --------------------------------------------------------------------------------------------------------------------
_PATTERNS = [
    re.compile(r"ork_[A-Za-z0-9_-]{8,}"),
    re.compile(r"sk-or-[A-Za-z0-9_-]+"),
    re.compile(r"(?i)bearer\s+[^\s'\"]+"),
    re.compile(r"(?i)(authorization|cookie|set-cookie)(['\"]?\s*[:=]\s*)[^,}\n]+"),
]


class RedactingFilter(logging.Filter):
    def __init__(self, literals: list[str]):
        super().__init__()
        self._literals = [s for s in literals if len(s) >= 8]

    def redact(self, text: str) -> str:
        for lit in self._literals:
            text = text.replace(lit, "[REDACTED]")
        for p in _PATTERNS:
            text = p.sub(lambda m: (m.group(1) + m.group(2) + "[REDACTED]") if m.re.groups == 2 else "[REDACTED]", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.redact(record.getMessage())
        record.args = None
        if record.exc_info:
            # Render the traceback now, redacted, and drop the live exception (its locals/headers could leak).
            record.exc_text = self.redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def configure_logging(settings: Settings) -> None:
    secrets = [
        settings.openrouter_api_key.get_secret_value(),
        settings.admin_token.get_secret_value(),
        settings.master_secret.get_secret_value(),
    ]
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # Libraries that can log headers or prompt payloads at lower levels.
    for name in ("httpx", "httpcore", "mcp", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers[:] = []
        logging.getLogger(name).propagate = True
