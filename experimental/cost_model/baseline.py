"""Phase-1 baseline: P50/P90 output-token tables per (model, task), shrunk towards model -> global.

Evaluated on a time-based split against two naive estimators (worst case = max_tokens, global median).
Predicts tokens; cost = prompt_tokens * input price + predicted tokens * output price (reasoning tokens bill as output).

Usage: python baseline.py DATA.csv [--out table.json] [--test-frac 0.2] [--shrink 20]
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path


def quantile(xs: list[float], q: float) -> float:
    s = sorted(xs)
    if not s:
        return math.nan
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def num(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def load(path: Path) -> list[dict]:
    with path.open() as f:
        rows = [r for r in csv.DictReader(f) if r["status"] == "200" and num(r["completion_tokens"]) is not None]
    for r in rows:
        r["y"] = math.log1p(num(r["completion_tokens"]))
        r["t"] = num(r["at_hour"]) or 0
    return sorted(rows, key=lambda r: r["t"])


class QuantileTable:
    """Hierarchical quantiles in log space with empirical-Bayes-style shrinkage towards the parent level."""

    def __init__(self, shrink: float):
        self.k = shrink
        self.table: dict[str, dict[str, dict]] = {}

    def fit(self, rows: list[dict]) -> QuantileTable:
        levels = {
            "global": lambda r: "*",
            "model": lambda r: r["model_id"],
            "model_task": lambda r: f'{r["model_id"]}|{r["task_category"]}',
        }
        groups: dict[str, dict[str, list[float]]] = {lv: defaultdict(list) for lv in levels}
        for r in rows:
            for lv, key in levels.items():
                groups[lv][key(r)].append(r["y"])
        parent_of = {"model": lambda k: "*", "model_task": lambda k: k.split("|")[0]}
        parent_level = {"model": "global", "model_task": "model"}
        for lv in levels:
            self.table[lv] = {}
            for key, ys in groups[lv].items():
                stats = {"n": len(ys), "p50": quantile(ys, 0.5), "p90": quantile(ys, 0.9)}
                if lv != "global":
                    parent = self.table[parent_level[lv]][parent_of[lv](key)]
                    w = len(ys) / (len(ys) + self.k)
                    stats = {"n": len(ys), **{q: w * stats[q] + (1 - w) * parent[q] for q in ("p50", "p90")}}
                self.table[lv][key] = stats
        return self

    def predict(self, model_id: str, task: str) -> tuple[float, float]:
        for lv, key in (("model_task", f"{model_id}|{task}"), ("model", model_id), ("global", "*")):
            if key in self.table[lv]:
                s = self.table[lv][key]
                return s["p50"], s["p90"]
        raise KeyError("empty table")


def cost(r: dict, out_tokens: float) -> float:
    pin, pout = num(r["price_in_mtok"]) or 0.0, num(r["price_out_mtok"]) or 0.0
    return ((num(r["prompt_tokens"]) or num(r["est_input_tokens"]) or 0) * pin + out_tokens * pout) / 1e6


def evaluate(name: str, rows: list[dict], predict) -> dict:
    abs_err, covered, over, pred_cost, true_cost = [], 0, [], 0.0, 0.0
    for r in rows:
        cap = num(r["max_tokens_cap"]) or math.inf
        p50, p90 = predict(r)
        p50, p90 = min(math.expm1(p50), cap), min(math.expm1(p90), cap)
        actual = num(r["completion_tokens"])
        abs_err.append(abs(math.log1p(p50) - r["y"]))
        covered += actual <= p90
        over.append((p90 + 1) / (actual + 1))
        pred_cost += cost(r, p50)
        true_cost += cost(r, actual)
    mae = sum(abs_err) / len(abs_err)
    return {
        "estimator": name,
        "mae_log_tokens": round(mae, 3),
        "typical_error_factor": round(math.exp(mae), 2),
        "p90_coverage": round(covered / len(rows), 3),
        "median_over_reservation": round(quantile(over, 0.5), 2),
        "total_cost_ratio": round(pred_cost / true_cost, 3) if true_cost else None,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("data", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--test-frac", type=float, default=0.2)
    ap.add_argument("--shrink", type=float, default=20, help="pseudo-count pulling small groups towards their parent")
    args = ap.parse_args()

    rows = load(args.data)
    if len(rows) < 100:
        raise SystemExit(f"Only {len(rows)} usable rows; collect more data first (see experimental/README.md).")
    cut = int(len(rows) * (1 - args.test_frac))
    train, test = rows[:cut], rows[cut:]

    table = QuantileTable(args.shrink).fit(train)
    g50, g90 = table.table["global"]["*"]["p50"], table.table["global"]["*"]["p90"]
    results = [
        evaluate("worst case (max_tokens)", test, lambda r: (math.log1p(num(r["max_tokens_cap"])),) * 2),
        evaluate("global median", test, lambda r: (g50, g90)),
        evaluate("per model+task table", test, lambda r: table.predict(r["model_id"], r["task_category"])),
    ]
    print(f"train={len(train)} test={len(test)} (time-based split)\n")
    for res in results:
        print(f'{res["estimator"]:<26} MAE(log)={res["mae_log_tokens"]:<6} (x{res["typical_error_factor"]})  '
              f'P90 coverage={res["p90_coverage"]:<6} over-reserve={res["median_over_reservation"]}x  '
              f'cost ratio={res["total_cost_ratio"]}')

    if args.out:
        full = QuantileTable(args.shrink).fit(rows)  # refit on everything for deployment
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"space": "log1p(completion_tokens)", "shrink": args.shrink,
                                        "evaluation": results, "table": full.table}, indent=1))
        print(f"\nWrote table to {args.out}")


if __name__ == "__main__":
    main()
