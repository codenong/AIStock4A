"""
Stage 86: 双优交集筛选与统一买方 LLM 复核独立任务 (backend/jobs/intersection_job.py)
用法: PYTHONPATH=backend .venv/bin/python -m jobs.intersection_job --debug
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from datasource.env_loader import load_dotenv_safe
from datasource.intersection_screener import run_intersection_screener
from datasource.job_run_logger import run_with_job_log
from datasource.market_screener import get_screener_top_llm

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def main() -> int:
    load_dotenv_safe()
    parser = argparse.ArgumentParser(description="Compute dual-pool intersection and run single LLM review")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--top-llm", type=int, default=get_screener_top_llm(), help="Max intersection stocks sent to LLM")
    parser.add_argument("--no-llm", action="store_true", help="Skip LLM review and output raw intersection")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    root = Path(args.data_root) if args.data_root else _resolve_data_root()
    res = run_with_job_log(
        root,
        "intersection_job",
        lambda: run_intersection_screener(
            data_root=root,
            use_llm=not args.no_llm,
            top_llm=args.top_llm,
            debug=args.debug,
        ),
        trigger="cli",
        summary_fn=lambda r: f"初步 {r.get('prelim_count',0)} -> LLM复核 {r.get('llm_reviewed_count',0)} -> 淘汰 {r.get('pruned_count',0)} -> 最终 {r.get('count',0)}",
    )
    print(
        f"[intersection] 初步交集 {res['prelim_count']} 只 | LLM复核 {res['llm_reviewed_count']} 只 | "
        f"AI淘汰 {res['pruned_count']} 只 -> 最终输出 {res['count']} 只 (耗时 {res['elapsed_sec']}s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
