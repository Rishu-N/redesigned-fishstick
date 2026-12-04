"""SQLite storage. Queries are tiny and local, so they run synchronously behind a lock (single-process server)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from .crypto import Crypto

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    kid          TEXT PRIMARY KEY,
    mac          TEXT NOT NULL,
    name_enc     TEXT NOT NULL,
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at   INTEGER
);
CREATE TABLE IF NOT EXISTS app_config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    kid      TEXT NOT NULL,
    day      TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    tokens   INTEGER NOT NULL DEFAULT 0,
    usd      REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (kid, day)
);
CREATE TABLE IF NOT EXISTS model_usage (
    day      TEXT NOT NULL,
    model    TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    tokens   INTEGER NOT NULL DEFAULT 0,
    usd      REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, model)
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    sid_mac    TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms INTEGER NOT NULL, kid TEXT NOT NULL, model_id TEXT NOT NULL, served_model TEXT,
    endpoint TEXT NOT NULL CHECK (endpoint IN ('delegate','chat','rest','rest_stream')),
    input_chars INTEGER NOT NULL, est_input_tokens INTEGER NOT NULL, message_count INTEGER NOT NULL,
    system_chars INTEGER NOT NULL, last_user_chars INTEGER NOT NULL,
    image_parts INTEGER NOT NULL, file_parts INTEGER NOT NULL, audio_parts INTEGER NOT NULL,
    max_tokens_req INTEGER, max_tokens_cap INTEGER NOT NULL, temperature REAL, reasoning_effort TEXT,
    json_mode INTEGER NOT NULL, tools_count INTEGER NOT NULL,
    task_category TEXT NOT NULL, category_source TEXT NOT NULL, heuristic_category TEXT NOT NULL,
    prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER, cached_tokens INTEGER,
    cost_usd REAL, cost_is_estimate INTEGER NOT NULL, finish_reason TEXT, latency_ms INTEGER, ttft_ms INTEGER,
    provider TEXT, status INTEGER NOT NULL, error_code TEXT,
    price_in_mtok REAL, price_out_mtok REAL, price_cache_mtok REAL, model_tier TEXT, catalog_version TEXT,
    prompt_hmac TEXT,
    reference_cost_usd REAL, routed INTEGER NOT NULL DEFAULT 0, route_task TEXT, route_difficulty TEXT
);
CREATE INDEX IF NOT EXISTS rl_at ON request_log(at_ms);
CREATE INDEX IF NOT EXISTS rl_kid_at ON request_log(kid, at_ms);
CREATE INDEX IF NOT EXISTS rl_model_at ON request_log(model_id, at_ms);
CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         INTEGER NOT NULL,
    action     TEXT NOT NULL,
    detail_enc TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class ApiKey:
    kid: str
    name: str
    created_at: int
    last_used_at: int | None
    revoked_at: int | None
    is_admin: bool = False


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: Path, crypto: Crypto) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._crypto = crypto
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA)
        self._migrate()
        os.chmod(path, 0o600)

    # Columns added after the first release: (table, column, definition)
    _MIGRATIONS: ClassVar[list[tuple[str, str, str]]] = [
        ("request_log", "reference_cost_usd", "REAL"),
        ("request_log", "routed", "INTEGER NOT NULL DEFAULT 0"),
        ("request_log", "route_task", "TEXT"),
        ("request_log", "route_difficulty", "TEXT"),
        ("api_keys", "is_admin", "INTEGER NOT NULL DEFAULT 0"),
    ]

    def _migrate(self) -> None:
        for table, column, definition in self._MIGRATIONS:
            existing = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        # Spend per model was added later: take it from the request log, and put what the log doesn't cover under "other".
        if not self._conn.execute("SELECT 1 FROM model_usage LIMIT 1").fetchone():
            self._conn.executescript("""
                INSERT INTO model_usage SELECT date(at_ms / 1000, 'unixepoch') AS day, model_id, COUNT(*),
                    COALESCE(SUM(COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)), 0), COALESCE(SUM(cost_usd), 0)
                    FROM request_log WHERE status = 200 GROUP BY day, model_id;
                INSERT INTO model_usage SELECT u.day, 'other', 0, 0, SUM(u.usd) - COALESCE(
                    (SELECT SUM(usd) FROM model_usage m WHERE m.day = u.day), 0) AS rest
                    FROM usage u GROUP BY u.day HAVING rest > 0.0001;
            """)

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---- API keys ----
    def create_key(self, kid: str, mac: str, name: str, is_admin: bool = False) -> None:
        self._exec(
            "INSERT INTO api_keys (kid, mac, name_enc, created_at, is_admin) VALUES (?, ?, ?, ?, ?)",
            (kid, mac, self._crypto.encrypt(name, aad=kid), int(time.time()), int(is_admin)),
        )

    def key_is_admin(self, kid: str) -> bool:
        rows = self._exec("SELECT is_admin FROM api_keys WHERE kid = ? AND revoked_at IS NULL", (kid,))
        return bool(rows and rows[0]["is_admin"])

    def get_key_mac(self, kid: str) -> str | None:
        rows = self._exec("SELECT mac FROM api_keys WHERE kid = ? AND revoked_at IS NULL", (kid,))
        return rows[0]["mac"] if rows else None

    def touch_key(self, kid: str) -> None:
        self._exec("UPDATE api_keys SET last_used_at = ? WHERE kid = ?", (int(time.time()), kid))

    def revoke_key(self, kid: str) -> bool:
        rows = self._exec(
            "UPDATE api_keys SET revoked_at = ? WHERE kid = ? AND revoked_at IS NULL RETURNING kid", (int(time.time()), kid)
        )
        return bool(rows)

    def list_keys(self) -> list[ApiKey]:
        rows = self._exec("SELECT * FROM api_keys ORDER BY created_at DESC")
        return [
            ApiKey(
                kid=r["kid"],
                name=self._crypto.decrypt(r["name_enc"], aad=r["kid"]),
                created_at=r["created_at"],
                last_used_at=r["last_used_at"],
                revoked_at=r["revoked_at"],
                is_admin=bool(r["is_admin"]),
            )
            for r in rows
        ]

    # ---- config ----
    def get_config(self, key: str) -> dict | None:
        rows = self._exec("SELECT value FROM app_config WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    def set_config(self, key: str, value: dict) -> None:
        self._exec(
            "INSERT INTO app_config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # ---- usage / budgets ----
    def usage_today(self, kid: str) -> float:
        rows = self._exec("SELECT usd FROM usage WHERE kid = ? AND day = ?", (kid, today()))
        return rows[0]["usd"] if rows else 0.0

    def record_usage(self, kid: str, tokens: int, usd: float, requests: int = 1, model: str = "other") -> None:
        self._exec(
            """INSERT INTO usage (kid, day, requests, tokens, usd) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(kid, day) DO UPDATE SET requests = requests + excluded.requests,
               tokens = tokens + excluded.tokens, usd = usd + excluded.usd""",
            (kid, today(), requests, tokens, usd),
        )
        self._exec(
            """INSERT INTO model_usage (day, model, requests, tokens, usd) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(day, model) DO UPDATE SET requests = requests + excluded.requests,
               tokens = tokens + excluded.tokens, usd = usd + excluded.usd""",
            (today(), model, requests, tokens, usd),
        )

    def model_usage(self) -> list[sqlite3.Row]:
        return self._exec("SELECT day, model, requests, tokens, usd FROM model_usage ORDER BY day, model")

    def spend(self, kid: str | None, start_day: str, end_day: str) -> dict:
        """Totals for one key (or all keys when kid is None) over [start_day, end_day] (YYYY-MM-DD, inclusive)."""
        where, params = "day BETWEEN ? AND ?", (start_day, end_day)
        if kid is not None:
            where, params = where + " AND kid = ?", (*params, kid)
        row = self._exec("SELECT COALESCE(SUM(requests),0) AS requests, COALESCE(SUM(tokens),0) AS tokens, "
                         f"COALESCE(SUM(usd),0) AS usd FROM usage WHERE {where}", params)[0]
        return {"requests": row["requests"], "tokens": row["tokens"], "usd": row["usd"]}

    def usage_summary(self) -> dict[str, dict]:
        rows = self._exec("SELECT kid, requests, tokens, usd FROM usage WHERE day = ?", (today(),))
        return {r["kid"]: {"requests": r["requests"], "tokens": r["tokens"], "usd": round(r["usd"], 4)} for r in rows}

    # ---- training data (see app/telemetry.py) ----
    def log_request(self, row: dict) -> None:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self._exec(f"INSERT INTO request_log ({cols}) VALUES ({marks})", tuple(row.values()))

    def savings(self, kid: str | None, start_ms: int, end_ms: int) -> dict:
        """Actual spend vs the reference-model counterfactual, over successful calls in [start_ms, end_ms)."""
        where, params = "status = 200 AND reference_cost_usd IS NOT NULL AND at_ms >= ? AND at_ms < ?", (start_ms, end_ms)
        if kid is not None:
            where, params = where + " AND kid = ?", (*params, kid)
        row = self._exec(f"SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd),0) AS actual, "
                         f"COALESCE(SUM(reference_cost_usd),0) AS reference FROM request_log WHERE {where}", params)[0]
        return {"requests": row["n"], "actual_usd": row["actual"], "reference_usd": row["reference"]}

    def output_token_history(self, days: int) -> list[tuple[str, str, int]]:
        """(model_id, task_category, completion_tokens) for successful calls in the last `days` days."""
        since = int(time.time() * 1000) - days * 86_400_000
        rows = self._exec("SELECT model_id, task_category, completion_tokens FROM request_log WHERE status = 200 "
                          "AND completion_tokens IS NOT NULL AND at_ms >= ?", (since,))
        return [(r[0], r[1], r[2]) for r in rows]

    def purge_request_log(self, *, keep_days: int = 400, hash_days: int = 90) -> None:
        now_ms = int(time.time() * 1000)
        self._exec("DELETE FROM request_log WHERE at_ms < ?", (now_ms - keep_days * 86_400_000,))
        self._exec("UPDATE request_log SET prompt_hmac = NULL WHERE prompt_hmac IS NOT NULL AND at_ms < ?",
                   (now_ms - hash_days * 86_400_000,))

    # ---- admin sessions (only an HMAC of the session id is stored) ----
    def create_session(self, sid_mac: str, ttl_seconds: int) -> None:
        now = int(time.time())
        self._exec("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
        self._exec("INSERT INTO admin_sessions (sid_mac, expires_at) VALUES (?, ?)", (sid_mac, now + ttl_seconds))

    def session_valid(self, sid_mac: str) -> bool:
        return bool(self._exec("SELECT 1 FROM admin_sessions WHERE sid_mac = ? AND expires_at > ?", (sid_mac, int(time.time()))))

    def delete_session(self, sid_mac: str) -> None:
        self._exec("DELETE FROM admin_sessions WHERE sid_mac = ?", (sid_mac,))

    # ---- audit log (details encrypted; never contains secrets) ----
    def audit(self, action: str, detail: dict) -> None:
        self._exec(
            "INSERT INTO audit (at, action, detail_enc) VALUES (?, ?, ?)",
            (int(time.time()), action, self._crypto.encrypt(json.dumps(detail), aad=action)),
        )

    def recent_audit(self, limit: int = 50) -> list[dict]:
        rows = self._exec("SELECT at, action, detail_enc FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        return [
            {"at": r["at"], "action": r["action"], "detail": json.loads(self._crypto.decrypt(r["detail_enc"], aad=r["action"]))}
            for r in rows
        ]
