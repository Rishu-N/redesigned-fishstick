"""Key hashing and field encryption.

- Client API keys are random 256-bit secrets, so a fast keyed hash (HMAC-SHA256 with a server pepper) is the right
  tool: slow hashes (argon2/bcrypt) add CPU cost without adding security for high-entropy keys, and the pepper means a
  leaked database alone cannot be used to confirm a key.
- Sensitive text fields in the DB (key names, audit details) are encrypted with AES-256-GCM. This protects copies of
  the database file (backups, snapshots, accidental commits), not a fully compromised host.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_PREFIX = "ork"
KEY_RE = re.compile(r"^ork_([A-Za-z0-9_-]{11})_([A-Za-z0-9_-]{43})$")
_ENC_VERSION = b"\x01"


def _derive(master: bytes, purpose: bytes) -> bytes:
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=b"openrouter-router/" + purpose).derive(master)


@dataclass(frozen=True)
class NewKey:
    kid: str
    secret: str
    full: str


class Crypto:
    def __init__(self, master_secret: str) -> None:
        master = master_secret.encode()
        self._pepper = _derive(master, b"api-key-pepper/v1")
        self._aead = AESGCM(_derive(master, b"field-encryption/v1"))
        self._prompt_key = _derive(master, b"prompt-hash/v1")

    # ---- API keys: ork_<kid>_<secret>; kid is a public lookup id, secret is 32 random bytes ----
    @staticmethod
    def new_key() -> NewKey:
        kid = secrets.token_urlsafe(8)  # 11 chars
        secret = secrets.token_urlsafe(32)  # 43 chars
        return NewKey(kid=kid, secret=secret, full=f"{KEY_PREFIX}_{kid}_{secret}")

    @staticmethod
    def parse_key(key: str | None) -> tuple[str, str] | None:
        m = KEY_RE.match(key or "")
        return (m.group(1), m.group(2)) if m else None

    def mac(self, secret: str) -> str:
        return hmac.new(self._pepper, secret.encode(), hashlib.sha256).hexdigest()

    def prompt_hash(self, normalized_prompt: str) -> str:
        """Keyed, truncated hash for duplicate detection; can't be reversed or checked without MASTER_SECRET."""
        return hmac.new(self._prompt_key, normalized_prompt.encode(), hashlib.sha256).hexdigest()[:32]

    def verify(self, secret: str, stored_mac: str) -> bool:
        return hmac.compare_digest(self.mac(secret), stored_mac)

    # ---- field encryption: version byte || 12-byte nonce || ciphertext+tag, base64 ----
    def encrypt(self, plaintext: str, aad: str = "") -> str:
        nonce = os.urandom(12)
        ct = self._aead.encrypt(nonce, plaintext.encode(), aad.encode())
        return base64.urlsafe_b64encode(_ENC_VERSION + nonce + ct).decode()

    def decrypt(self, token: str, aad: str = "") -> str:
        raw = base64.urlsafe_b64decode(token.encode())
        if raw[:1] != _ENC_VERSION:
            raise ValueError("Unsupported ciphertext version")
        return self._aead.decrypt(raw[1:13], raw[13:], aad.encode()).decode()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
