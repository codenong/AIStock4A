"""
Stage 65: 全市场高性价比扫描独立定时/手动任务 (backend/jobs/screener_job.py)
用法: python -m jobs.screener_job --debug
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from datasource.env_loader import load_dotenv_safe
from datasource.job_run_logger import run_with_job_log
from datasource.market_screener import get_screener_max_candidates, get_screener_top_llm
from datasource.market_screener import run_market_screener

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def main() -> int:
    load_dotenv_safe()
    parser = argparse.ArgumentParser(description="Run 3-layer A-share market value & odds screener")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--min-mv", type=float, default=50.0, help="Min total market cap in 亿元")
    parser.add_argument("--min-amount", type=float, default=1.0, help="Min daily turnover in 亿元")
    parser.add_argument("--max-candidates", type=int, default=get_screener_max_candidates())
    parser.add_argument("--top-n", type=int, default=25)
    parser.add_argument("--top-llm", type=int, default=get_screener_top_llm(), help="Max stocks sent to LLM (env SCREENER_TOP_LLM)")
    parser.add_argument("--llm-all", action="store_true", help="Call LLM on all top_n instead of only preliminary intersection")
    parser.add_argument("--with-llm", action="store_true", help="Optional: run LLM inside this pool (default off; use jobs.intersection_job)")
    parser.add_argument("--no-llm", action="store_true", help="Deprecated compatibility flag (already default off)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    root = Path(args.data_root) if args.data_root else _resolve_data_root()
    res = run_with_job_log(
        root,
        "screener_job",
        lambda: run_market_screener(
            data_root=root,
            min_mv_yi=args.min_mv,
            min_amount_yi=args.min_amount,
            max_candidates=args.max_candidates,
            top_n=args.top_n,
            top_llm=args.top_llm,
            llm_only_intersection=not args.llm_all,
            use_llm=bool(args.with_llm and not args.no_llm),
            debug=args.debug,
        ),
        trigger="cli",
        summary_fn=lambda r: f"扫描 {r.get('scanned_total',0)} -> 初筛 {r.get('prefiltered_count',0)} -> 合格 {r.get('qualified_count',0)} -> Top {len(r.get('items',[]))}",
    )
    print(
        f"[screener] 扫描 {res['scanned_total']} 只 -> 初筛 {res['prefiltered_count']} 只 -> "
        f"合格 {res['qualified_count']} 只 -> 输出 Top {len(res['items'])} 只 (耗时 {res['elapsed_sec']}s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
