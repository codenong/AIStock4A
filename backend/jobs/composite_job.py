"""
Stage 91: 三赛道连续打分 + 偏科惩罚均衡选股任务 (backend/jobs/composite_job.py)
用法:
  PYTHONPATH=backend .venv/bin/python -m jobs.composite_job --debug
  PYTHONPATH=backend .venv/bin/python -m jobs.composite_job --no-llm --debug
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from datasource.composite_screener import run_composite_screener
from datasource.env_loader import load_dotenv_safe
from datasource.job_run_logger import run_with_job_log
from jobs.data_audit import audit_data_completeness, print_audit_table
from datasource.market_screener import get_screener_max_per_industry, get_screener_top_llm

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def main() -> int:
    load_dotenv_safe()
    parser = argparse.ArgumentParser(description="Run 3-track balanced composite screener (Q/V/F + imbalance penalty)")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--min-mv", type=float, default=40.0)
    parser.add_argument("--per-track", type=int, default=80, help="Top candidates kept per track before scoring")
    parser.add_argument("--top-llm", type=int, default=get_screener_top_llm(default=30), help="Top N sent to single LLM review (env SCREENER_TOP_LLM)")
    parser.add_argument("--max-per-industry", type=int, default=get_screener_max_per_industry(default=5), help="Max stocks per industry in Top N (env SCREENER_MAX_PER_INDUSTRY, 0=unlimited)")
    parser.add_argument("--no-llm", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--strict", action="store_true", help="Abort if any core layer coverage is below 80%%")
    args = parser.parse_args()

    root = Path(args.data_root) if args.data_root else _resolve_data_root()
    audit_rep = audit_data_completeness(root, scope="candidates", save_report=True)
    if args.debug or audit_rep.get("weak_fields_below_95pct"):
        print_audit_table(audit_rep)
    if args.strict:
        critical_bad = [
            f"{k}({v}%)"
            for k, v in (audit_rep.get("coverage_pct") or {}).items()
            if k in ("universe_industry", "snap_price_mv", "kline_60bars", "fin_latest_quarter", "fin_debt_roe") and v < 80.0
        ]
        if critical_bad:
            print(f"[ERROR] --strict 阻断：关键数据完整度低于 80%: {', '.join(critical_bad)}", file=sys.stderr)
            return 2

    res = run_with_job_log(
        root,
        "composite_job",
        lambda: run_composite_screener(
            data_root=root,
            min_mv_yi=args.min_mv,
            per_track_limit=args.per_track,
            top_llm=args.top_llm,
            max_per_industry=args.max_per_industry,
            use_llm=not args.no_llm,
            debug=args.debug,
        ),
        trigger="cli",
        summary_fn=lambda r: (
            f"扫描 {r.get('scanned_total',0)} -> 三赛道初筛 {r.get('prefiltered_count',0)} -> "
            f"硬排雷后 {r.get('qualified_count',0)} -> 送LLM {r.get('llm_reviewed_count',0)} -> "
            f"输出 {r.get('count',0)} 只"
        ),
    )
    print(
        f"[composite] 扫描 {res['scanned_total']} 只 -> 初筛 {res['prefiltered_count']} 只 -> "
        f"过硬排雷 {res['qualified_count']} 只 -> Top {res['prelim_count']} (LLM复核 {res['llm_reviewed_count']}) -> "
        f"最终 {res['count']} 只 (耗时 {res['elapsed_sec']}s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
