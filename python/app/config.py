"""Settings. Secrets are read from files first (Docker/systemd secrets), then env vars, and held as SecretStr
so they never appear in repr(), tracebacks or logs."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr


def _secret(name: str, *, required: bool = True, min_len: int = 0) -> SecretStr:
    """Read NAME from $NAME_FILE / /run/secrets/name, falling back to $NAME."""
    candidates = [os.environ.get(f"{name}_FILE"), f"/run/secrets/{name.lower()}"]
    value = ""
    for path in candidates:
        if path and Path(path).is_file():
            value = Path(path).read_text().strip()
            break
    value = value or os.environ.get(name, "").strip()
    if required and len(value) < max(min_len, 1):
        raise RuntimeError(f"Missing or too-short secret {name} (set {name} or {name}_FILE, min {min_len} chars)")
    return SecretStr(value)


def _csv(name: str) -> list[str]:
    return [s.strip() for s in os.environ.get(name, "").split(",") if s.strip()]


@dataclass(frozen=True)
class Settings:
    openrouter_api_key: SecretStr
    admin_token: SecretStr
    #: HMAC pepper for client API keys AND the AES-GCM master key are derived from this one secret.
    master_secret: SecretStr
    database_path: Path = Path("data/router.db")
    public_url: str = "http://127.0.0.1:8000"
    allowed_origins: list[str] = field(default_factory=list)
    trusted_proxy_header: str | None = None  # e.g. "cf-connecting-ip" (Cloudflare Tunnel), "fly-client-ip" (Fly.io)
    #: Peers allowed to set `trusted_proxy_header` (default: this machine only).
    trusted_proxy_cidrs: tuple[str, ...] = ("127.0.0.0/8", "::1/128")
    #: Where the admin UI may be opened from, and only by requests that did not pass through a proxy.
    admin_networks: tuple[str, ...] = ("127.0.0.0/8", "::1/128")
    max_tokens_cap: int = 4096
    allow_all_models: bool = False
    per_key_rpm: int = 60
    # Spend limits in USD; 0 disables a limit. Periods are UTC calendar day / ISO week (Mon) / month.
    per_key_daily_usd: float = 2.0
    per_key_weekly_usd: float = 10.0
    per_key_monthly_usd: float = 30.0
    global_daily_usd: float = 0.0
    global_weekly_usd: float = 0.0
    global_monthly_usd: float = 0.0
    max_concurrent_per_key: int = 4
    catalog_refresh_seconds: int = 900
    #: Savings are measured against what the same tokens would have cost on this model.
    reference_model: str = "anthropic/claude-sonnet-5.5"
    #: No single request may be expected to cost more than this (upper estimate). 0 disables.
    per_request_max_usd: float = 0.10
    router_allow_free: bool = False
    #: Public data transfer allowed per month before the server refuses requests (protects the hosting bill). 0 = off.
    monthly_traffic_gb: float = 0.0
    #: New sub-agents are refused while the process uses more than this. 0 = off.
    memory_limit_mb: int = 0
    enable_docs: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings(
        openrouter_api_key=_secret("OPENROUTER_API_KEY"),
        admin_token=_secret("ADMIN_TOKEN", min_len=32),
        master_secret=_secret("MASTER_SECRET", min_len=32),
        database_path=Path(os.environ.get("DATABASE_PATH", "data/router.db")),
        public_url=os.environ.get("PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/"),
        allowed_origins=_csv("ALLOWED_ORIGINS"),
        trusted_proxy_header=os.environ.get("TRUSTED_PROXY_HEADER") or None,
        trusted_proxy_cidrs=tuple(_csv("TRUSTED_PROXY_CIDRS")) or ("127.0.0.0/8", "::1/128"),
        admin_networks=tuple(_csv("ADMIN_NETWORKS")) or ("127.0.0.0/8", "::1/128"),
        max_tokens_cap=int(os.environ.get("MAX_TOKENS_CAP", "4096")),
        allow_all_models=os.environ.get("ALLOW_ALL_MODELS", "false").lower() == "true",
        per_key_rpm=int(os.environ.get("PER_KEY_RPM", "60")),
        per_key_daily_usd=float(os.environ.get("PER_KEY_DAILY_USD", "2.0")),
        per_key_weekly_usd=float(os.environ.get("PER_KEY_WEEKLY_USD", "10.0")),
        per_key_monthly_usd=float(os.environ.get("PER_KEY_MONTHLY_USD", "30.0")),
        global_daily_usd=float(os.environ.get("GLOBAL_DAILY_USD", "0")),
        global_weekly_usd=float(os.environ.get("GLOBAL_WEEKLY_USD", "0")),
        global_monthly_usd=float(os.environ.get("GLOBAL_MONTHLY_USD", "0")),
        max_concurrent_per_key=int(os.environ.get("MAX_CONCURRENT_PER_KEY", "4")),
        catalog_refresh_seconds=int(os.environ.get("CATALOG_REFRESH_SECONDS", "900")),
        reference_model=os.environ.get("REFERENCE_MODEL", "anthropic/claude-sonnet-5.5"),
        per_request_max_usd=float(os.environ.get("PER_REQUEST_MAX_USD", "0.10")),
        router_allow_free=os.environ.get("ROUTER_ALLOW_FREE", "false").lower() == "true",
        memory_limit_mb=int(os.environ.get("MEMORY_LIMIT_MB", "0")),
        monthly_traffic_gb=float(os.environ.get("MONTHLY_TRAFFIC_GB", "0")),
        enable_docs=os.environ.get("ENABLE_DOCS", "false").lower() == "true",
    )
