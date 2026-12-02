"""Generate routing labels: run prompts on candidate models + a reference model, judge each candidate against the
reference with a jury of cheap non-Anthropic judges (both answer orders), and turn the verdicts into per-task quality
scores the server's router can use directly.

    plan      estimate the cost of a run without calling anything
    generate  get answers from candidates and the reference model
    judge     pairwise judging vs the reference (both orders; split juries escalate to a stronger judge)
    score     non-inferiority rate (wins+ties)/n with a Wilson 95% lower bound per (model, task, difficulty);
              writes scores.json shaped like the router's ShortlistEntry.scores

Every command that spends money stops at --max-usd. Responses are cached in SQLite, so re-runs only fill gaps.
Needs OPENROUTER_API_KEY or OPENROUTER_API_KEY_FILE. Run with the server's venv: ../../../python/.venv/bin/python
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx

HERE = Path(__file__).parent
DEFAULT_DB = HERE.parent.parent / "data" / "routing_eval.db"
DEFAULT_PROMPTS = HERE / "seed_prompts.jsonl"
REFERENCE = "anthropic/claude-sonnet-5.5"
CANDIDATES = ["deepseek/deepseek-v4.1-flash", "anthropic/claude-haiku-5.5", "google/gemini-4-neon",
              "openai/gpt-6.1-terra", "qwen/qwen4-max", "deepseek/deepseek-v4-pro"]
# Judges must not share a family with the reference (self-preference bias), and should differ from each other.
JURY = ["google/gemini-4-neon", "openai/gpt-6.1-terra", "deepseek/deepseek-v4-pro"]
TIEBREAK_JUDGE = "openai/gpt-6.2-sol"
MAX_ANSWER_TOKENS = 1500

JUDGE_PROMPT = """You are an impartial expert judge. Compare two answers to the same user request.
Judge correctness first, then completeness and instruction-following, then clarity. Do NOT prefer an answer for being
longer. {gold_line}
Reply with ONLY a JSON object: {{"verdict": "A>>B" | "A>B" | "A=B" | "B>A" | "B>>A", "reason": "<one sentence>"}}

<request>
{prompt}
</request>

<answer_A>
{a}
</answer_A>

<answer_B>
{b}
</answer_B>"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS responses (
  prompt_id TEXT, model TEXT, text TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL,
  latency_ms INTEGER, error TEXT, at INTEGER, PRIMARY KEY (prompt_id, model));
CREATE TABLE IF NOT EXISTS judgments (
  prompt_id TEXT, candidate TEXT, judge TEXT, order_ TEXT, verdict TEXT, reason TEXT, cost_usd REAL, at INTEGER,
  PRIMARY KEY (prompt_id, candidate, judge, order_));
"""


# ------------------------------------------------------------------------------------------------ helpers
def load_prompts(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for r in rows:
        if "{LONG_DOC}" in r["prompt"]:
            r["prompt"] = r["prompt"].replace("{LONG_DOC}", long_doc())
    return rows


def long_doc(sections: int = 60) -> str:
    rng = random.Random(42)
    words = ["system", "service", "request", "policy", "data", "access", "team", "review", "update", "process", "customer", "report"]
    parts = []
    for i in range(1, sections + 1):
        body = " ".join(rng.choice(words) for _ in range(180))
        if i == 37:
            body += " Retention policy: application logs are retained for 400 days and then deleted."
        parts.append(f"Section {i}: {body}")
    return "\n\n".join(parts)


def api_key() -> str:
    path = os.environ.get("OPENROUTER_API_KEY_FILE")
    key = Path(path).read_text().strip() if path else os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        sys.exit("Set OPENROUTER_API_KEY or OPENROUTER_API_KEY_FILE")
    return key


class Spend:
    def __init__(self, limit: float):
        self.limit, self.total = limit, 0.0

    def add(self, usd: float | None) -> None:
        self.total += usd or 0.0
        if self.total > self.limit:
            sys.exit(f"Stopped: spent ${self.total:.4f}, over --max-usd ${self.limit:.2f}. Re-run to continue.")


def call(client: httpx.Client, model: str, prompt: str, max_tokens: int, temperature: float = 0.0) -> dict:
    started = time.time()
    r = client.post("/chat/completions", json={"model": model, "messages": [{"role": "user", "content": prompt}],
                                               "max_tokens": max_tokens, "temperature": temperature})
    latency = int((time.time() - started) * 1000)
    if r.status_code != 200:
        return {"error": f"HTTP {r.status_code}", "latency_ms": latency}
    data = r.json()
    usage = data.get("usage") or {}
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return {"text": content if isinstance(content, str) else json.dumps(content), "latency_ms": latency,
            "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
            "cost_usd": usage.get("cost")}


def prices() -> dict[str, tuple[float, float]]:
    data = httpx.get("https://openrouter.ai/api/v1/models", timeout=20).json()["data"]
    out = {}
    for m in data:
        try:
            out[m["id"]] = (float(m["pricing"]["prompt"]) * 1e6, float(m["pricing"]["completion"]) * 1e6)
        except (KeyError, TypeError, ValueError):
            pass
    return out


def wilson_lower(successes: float, n: int, z: float = 1.96) -> float:
    if n == 0:
        return 0.0
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / denom


# ------------------------------------------------------------------------------------------------ commands
def cmd_plan(args, prompts: list[dict]) -> None:
    p = prices()
    in_tok = sum(len(x["prompt"]) // 4 for x in prompts)
    out_tok = len(prompts) * 600  # assumed average answer length
    models = [*args.candidates, args.reference]
    gen = sum((in_tok * p[m][0] + out_tok * p[m][1]) / 1e6 for m in models if m in p)
    judge_in = (in_tok + 2 * out_tok + 300 * len(prompts))  # prompt + two answers + instructions, per pair
    judge = sum(2 * len(args.candidates) * (judge_in * p[j][0] + len(prompts) * 60 * p[j][1]) / 1e6
                for j in args.jury if j in p)
    missing = [m for m in [*models, *args.jury] if m not in p]
    print(f"{len(prompts)} prompts x {len(args.candidates)} candidates + reference {args.reference}")
    print(f"  generation ≈ ${gen:.2f}\n  judging (jury of {len(args.jury)}, both orders) ≈ ${judge:.2f}")
    print(f"  total ≈ ${gen + judge:.2f} before escalations (+~10–20%)")
    if missing:
        print(f"  WARNING: not on OpenRouter: {', '.join(missing)}")


def cmd_generate(args, prompts: list[dict], db: sqlite3.Connection, client: httpx.Client) -> None:
    spend = Spend(args.max_usd)
    for model in [args.reference, *args.candidates]:
        for p in prompts:
            if db.execute("SELECT 1 FROM responses WHERE prompt_id=? AND model=? AND error IS NULL",
                          (p["id"], model)).fetchone():
                continue
            res = call(client, model, p["prompt"], MAX_ANSWER_TOKENS)
            db.execute("INSERT OR REPLACE INTO responses VALUES (?,?,?,?,?,?,?,?,?)",
                       (p["id"], model, res.get("text"), res.get("prompt_tokens"), res.get("completion_tokens"),
                        res.get("cost_usd"), res["latency_ms"], res.get("error"), int(time.time())))
            db.commit()
            spend.add(res.get("cost_usd"))
            print(f"{model:<40} {p['id']}  ${res.get('cost_usd') or 0:.5f}  {res.get('error') or 'ok'}")
    print(f"Generation spend this run: ${spend.total:.4f}")


_VERDICT = re.compile(r'"verdict"\s*:\s*"(A>>B|A>B|A=B|B>A|B>>A)"')


def judge_once(client, judge: str, prompt: dict, a: str, b: str) -> tuple[str | None, str, float | None]:
    gold = f"A correct reference answer is: {prompt['gold']}" if prompt.get("gold") else ""
    res = call(client, judge, JUDGE_PROMPT.format(gold_line=gold, prompt=prompt["prompt"][:30_000], a=a, b=b), 200)
    m = _VERDICT.search(res.get("text") or "")
    reason = (res.get("text") or "")[:300]
    return (m.group(1) if m else None), reason, res.get("cost_usd")


def candidate_view(verdict: str, candidate_is: str) -> int:
    """+1 candidate better, 0 tie, -1 reference better."""
    if verdict == "A=B":
        return 0
    better = "A" if verdict.startswith("A") else "B"
    return 1 if better == candidate_is else -1


def cmd_judge(args, prompts: list[dict], db: sqlite3.Connection, client: httpx.Client) -> None:
    spend = Spend(args.max_usd)
    for p in prompts:
        ref = db.execute("SELECT text FROM responses WHERE prompt_id=? AND model=? AND error IS NULL",
                         (p["id"], args.reference)).fetchone()
        if not ref:
            continue
        for cand in args.candidates:
            row = db.execute("SELECT text FROM responses WHERE prompt_id=? AND model=? AND error IS NULL",
                             (p["id"], cand)).fetchone()
            if not row:
                continue
            votes = []
            for judge in args.jury:
                for order, (a, b, cand_is) in {"ref_first": (ref[0], row[0], "B"),
                                               "cand_first": (row[0], ref[0], "A")}.items():
                    cached = db.execute("SELECT verdict FROM judgments WHERE prompt_id=? AND candidate=? AND judge=? "
                                        "AND order_=?", (p["id"], cand, judge, order)).fetchone()
                    if cached:
                        verdict = cached[0]
                    else:
                        verdict, reason, cost = judge_once(client, judge, p, a, b)
                        db.execute("INSERT OR REPLACE INTO judgments VALUES (?,?,?,?,?,?,?,?)",
                                   (p["id"], cand, judge, order, verdict, reason, cost, int(time.time())))
                        db.commit()
                        spend.add(cost)
                    if verdict:
                        votes.append(candidate_view(verdict, cand_is))
            if votes and len(set(votes)) > 1 and args.tiebreak:  # split jury -> one stronger judge, both orders
                for order, (a, b, cand_is) in {"ref_first": (ref[0], row[0], "B"),
                                               "cand_first": (row[0], ref[0], "A")}.items():
                    if not db.execute("SELECT 1 FROM judgments WHERE prompt_id=? AND candidate=? AND judge=? AND "
                                      "order_=?", (p["id"], cand, args.tiebreak, order)).fetchone():
                        verdict, reason, cost = judge_once(client, args.tiebreak, p, a, b)
                        db.execute("INSERT OR REPLACE INTO judgments VALUES (?,?,?,?,?,?,?,?)",
                                   (p["id"], cand, args.tiebreak, order, verdict, reason, cost, int(time.time())))
                        db.commit()
                        spend.add(cost)
            print(f"judged {p['id']} {cand}")
    print(f"Judging spend this run: ${spend.total:.4f}")


def outcome(rows: list[tuple[str, str, str]], tiebreak: str | None) -> int | None:
    """Collapse all verdicts for one (prompt, candidate) into +1/0/-1 (candidate vs reference).

    Per judge, the two orders must agree or the judge counts as a tie (position-bias control). The jury majority wins;
    a tiebreak judge's verdict, when present, decides split juries."""
    per_judge: dict[str, list[int]] = defaultdict(list)
    for judge, order, verdict in rows:
        if verdict:
            per_judge[judge].append(candidate_view(verdict, "B" if order == "ref_first" else "A"))
    scores = {j: (v[0] if len(v) == 2 and v[0] == v[1] else 0) for j, v in per_judge.items() if len(v) == 2}
    if tiebreak in scores:
        return scores[tiebreak]
    if not scores:
        return None
    total = sum(scores.values())
    return (total > 0) - (total < 0)


def cmd_score(args, prompts: list[dict], db: sqlite3.Connection) -> None:
    meta = {p["id"]: p for p in prompts}
    cells: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for cand in args.candidates:
        for pid in meta:
            rows = db.execute("SELECT judge, order_, verdict FROM judgments WHERE prompt_id=? AND candidate=?",
                              (pid, cand)).fetchall()
            o = outcome(rows, args.tiebreak)
            if o is not None:
                cells[(cand, meta[pid]["task"], meta[pid]["difficulty"])].append(o)
    by_task: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    print(f"{'model':<34} {'task':<13} {'diff':<7} {'n':>3} {'win+tie':>8} {'lower95':>8}")
    for (model, task, diff), outs in sorted(cells.items()):
        ok = sum(o >= 0 for o in outs)
        print(f"{model:<34} {task:<13} {diff:<7} {len(outs):>3} {ok / len(outs):>8.2f} {wilson_lower(ok, len(outs)):>8.2f}")
        by_task[model][task].extend(outs)
    # Router score = Wilson lower bound of "no worse than the reference", pooled over difficulties for now.
    scores = {m: {t: round(wilson_lower(sum(o >= 0 for o in outs), len(outs)), 3) for t, outs in tasks.items()}
              for m, tasks in by_task.items()}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"reference": args.reference, "metric": "wilson_lower95(win+tie vs reference)",
                                    "scores": scores}, indent=1))
    print(f"\nWrote router scores to {args.out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "generate", "judge", "score"])
    ap.add_argument("--prompts", type=Path, default=DEFAULT_PROMPTS)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--reference", default=REFERENCE)
    ap.add_argument("--candidates", nargs="+", default=CANDIDATES)
    ap.add_argument("--jury", nargs="+", default=JURY)
    ap.add_argument("--tiebreak", default=TIEBREAK_JUDGE, help="stronger judge for split juries ('' to disable)")
    ap.add_argument("--max-usd", type=float, default=2.0, help="hard spend cap for this run")
    ap.add_argument("--out", type=Path, default=HERE.parent.parent / "data" / "router_scores.json")
    args = ap.parse_args()
    if any(j.split("/")[0] == args.reference.split("/")[0] for j in args.jury):
        sys.exit("Judges must not share a provider family with the reference model (self-preference bias).")

    prompts = load_prompts(args.prompts)
    if args.command == "plan":
        return cmd_plan(args, prompts)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(args.db)
    db.executescript(SCHEMA)
    if args.command == "score":
        return cmd_score(args, prompts, db)
    with httpx.Client(base_url="https://openrouter.ai/api/v1", headers={"Authorization": f"Bearer {api_key()}"},
                      timeout=180, trust_env=False) as client:
        (cmd_generate if args.command == "generate" else cmd_judge)(args, prompts, db, client)


if __name__ == "__main__":
    main()
