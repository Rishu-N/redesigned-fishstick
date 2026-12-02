"""Generate fake request_log-shaped rows so the training pipeline can be exercised before real data exists.

Usage: python synthetic.py --rows 3000 --out ../data/synthetic.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import random
from pathlib import Path

from export import COLUMNS

MODELS = {  # model: (verbosity multiplier, $in/1M, $out/1M, reasons?)
    "deepseek/deepseek-v4.1-flash": (1.0, 0.05, 0.57, False),
    "anthropic/claude-haiku-5.5": (0.7, 0.10, 0.50, False),
    "google/gemini-4-neon": (1.3, 3.0, 15.0, False),
    "z-ai/glm-5.4": (1.6, 0.40, 2.46, True),
    "qwen/qwen4-max": (1.1, 1.43, 4.28, False),
}
TASKS = {"summarize": 180, "extract": 120, "classify": 15, "translate": 1.0, "rewrite": 1.0, "code_gen": 450,
         "code_review": 350, "qa": 220, "creative": 400, "other": 250}  # base output tokens (1.0 = scales with input)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=3000)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    start = 1_790_000_000
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for i in range(args.rows):
            model = rng.choice(list(MODELS))
            verb, pin, pout, reasons = MODELS[model]
            task = rng.choice(list(TASKS))
            in_tok = int(math.exp(rng.gauss(6.5, 1.2)))
            base = TASKS[task] * (in_tok * 0.9 if TASKS[task] == 1.0 else 1)
            cap = rng.choice([1024, 2048, 4096])
            out = min(cap, max(1, int(base * verb * math.exp(rng.gauss(0, 0.45)))))
            reasoning = int(out * math.exp(rng.gauss(0.8, 0.7))) if reasons else 0
            cost = (in_tok * pin + (out + reasoning) * pout) / 1e6
            w.writerow({
                "at_hour": start + i * 600 // 3600 * 3600, "key_pseudo": "synthetic", "model_id": model,
                "endpoint": "delegate", "input_chars": in_tok * 4, "est_input_tokens": in_tok, "message_count": 2,
                "system_chars": 80, "last_user_chars": in_tok * 4 - 80, "image_parts": 0, "file_parts": 0,
                "audio_parts": 0, "max_tokens_req": "", "max_tokens_cap": cap, "temperature": "",
                "reasoning_effort": "", "json_mode": int(task == "extract"), "tools_count": 0, "task_category": task,
                "category_source": "caller", "heuristic_category": task, "prompt_tokens": in_tok,
                "completion_tokens": out + reasoning, "reasoning_tokens": reasoning, "cached_tokens": 0,
                "cost_usd": round(cost, 8), "cost_is_estimate": 0, "finish_reason": "length" if out == cap else "stop",
                "latency_ms": "", "ttft_ms": "", "provider": "", "status": 200, "price_in_mtok": pin,
                "price_out_mtok": pout, "price_cache_mtok": "", "model_tier": "budget",
            })
    print(f"Wrote {args.rows} synthetic rows to {args.out}")


if __name__ == "__main__":
    main()
