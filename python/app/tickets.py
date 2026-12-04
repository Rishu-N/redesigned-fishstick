"""One-time upload tickets: an MCP tool hands one out inside a curl command, so files reach the server without passing
through Claude (which would pay to retype them) and without exposing an API key."""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from .db import Database
from .openrouter import ProxyError

PREFIX = "upl_"
TTL = 600
MAX_OPEN = 200


@dataclass(frozen=True)
class Ticket:
    kid: str
    purpose: str
    data: dict[str, Any] = field(default_factory=dict)
    expires: float = 0.0


class Tickets:
    def __init__(self, db: Database):
        self._db = db
        self._open: dict[str, Ticket] = {}  # keyed by SHA-256, so a memory dump holds no usable ticket

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def issue(self, kid: str, purpose: str, **data: Any) -> str:
        now = time.monotonic()
        self._open = {k: t for k, t in self._open.items() if t.expires > now}
        if len(self._open) >= MAX_OPEN:
            raise ProxyError(429, "Too many pending uploads, try again later")
        token = PREFIX + secrets.token_urlsafe(32)
        self._open[self._digest(token)] = Ticket(kid, purpose, data, now + TTL)
        return token

    def redeem(self, authorization: str | None, purpose: str) -> Ticket | None:
        """Single use. None when unknown, expired, meant for something else, or its API key was revoked."""
        token = (authorization or "")[7:].strip()
        ticket = self._open.pop(self._digest(token), None) if token.startswith(PREFIX) else None
        if ticket is None or ticket.purpose != purpose or ticket.expires <= time.monotonic():
            return None
        return ticket if self._db.get_key_mac(ticket.kid) else None
