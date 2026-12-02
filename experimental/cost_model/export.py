"""Export request_log for training: column allowlist, pseudonymised key ids, timestamps rounded to the hour.

Usage: python export.py --db ../../python/data/router.db --out ../data/requests.csv [--since-days 90]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import secrets
import sqlite3
import time
from pathlib import Path

# Never exported: prompt_hmac (linkable across exports), raw ids. Everything here is numeric/categorical.
COLUMNS = [
    "at_hour", "key_pseudo", "model_id", "endpoint", "input_chars", "est_input_tokens", "message_count",
    "system_chars", "last_user_chars", "image_parts", "file_parts", "audio_parts", "max_tokens_req",
    "max_tokens_cap", "temperature", "reasoning_effort", "json_mode", "tools_count", "task_category",
    "category_source", "heuristic_category", "prompt_tokens", "completion_tokens", "reasoning_tokens",
    "cached_tokens", "cost_usd", "cost_is_estimate", "finish_reason", "latency_ms", "ttft_ms", "provider",
    "status", "price_in_mtok", "price_out_mtok", "price_cache_mtok", "model_tier",
]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--since-days", type=int, default=400)
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)  # read-only
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'request_log'").fetchone():
        raise SystemExit("No request_log table yet: start the updated server and make some requests first.")
    since = int((time.time() - args.since_days * 86400) * 1000)
    rows = con.execute("SELECT * FROM request_log WHERE at_ms >= ? ORDER BY at_ms", (since,)).fetchall()

    salt = secrets.token_bytes(16)  # fresh per export: pseudonyms can't be joined across exports
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            d = dict(r)
            d["at_hour"] = d["at_ms"] // 3_600_000 * 3600
            d["key_pseudo"] = hmac.new(salt, d["kid"].encode(), hashlib.sha256).hexdigest()[:10]
            w.writerow({c: d.get(c) for c in COLUMNS})
    args.out.chmod(0o600)
    print(f"Exported {len(rows)} rows to {args.out}")


if __name__ == "__main__":
    main()
