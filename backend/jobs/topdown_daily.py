"""
AIStock4A 盘后调度与前端 API 统一入口 (backend/jobs/topdown_daily.py)
支持：
1. 由 backend/jobs/eod.py 以子进程 `python -m jobs.topdown_daily` 调用；
2. 由 backend/main.py (`/api/autotrade/run` 与 `/api/autotrade/preview`) 同进程调用。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from contracts.chain_contract import ChainAnalysisOutput
from contracts.domestic_sentiment import DomesticSentimentAudit
from datasource.local_data_adapter import (
    load_bars_and_snapshots_from_klines,
    load_breadth_from_sentiment,
    load_chain_analyses,
    load_domestic_audits,
    load_universe,
)
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import MarketBar
from engines.position_planner import PlannerConfig
from engines.regime_gate import MarketBreadthSnapshot
from engines.topdown_pipeline import DailyCycleSummary, TopDownPipeline, TopDownStateStore

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_ROOT = BACKEND_ROOT / "data"


def run(
    *,
    date: str,
    data_dir: Path,
    breadth: MarketBreadthSnapshot,
    bars_by_code: Dict[str, MarketBar],
    domestic_snapshots: Dict[str, DomesticStockSnapshot],
    domestic_audits: List[DomesticSentimentAudit],
    universe: List[StockProfile],
    chain_analyses: List[ChainAnalysisOutput],
    total_capital: float = 600_000.0,
    dry_run: bool = False,
) -> DailyCycleSummary:
    store = TopDownStateStore(data_dir=data_dir)
    pipeline = TopDownPipeline(
        store=store,
        planner_config=PlannerConfig(total_capital=total_capital),
    )
    return pipeline.run_daily_cycle(
        date=date,
        breadth=breadth,
        bars_by_code=bars_by_code,
        domestic_snapshots=domestic_snapshots,
        domestic_audits=domestic_audits,
        universe=universe,
        chain_analyses=chain_analyses,
        dry_run=dry_run,
    )


def summary_to_api_payload(summary: DailyCycleSummary) -> Dict[str, Any]:
    """转为与 main.py 前端接口兼容的 JSON 结构。"""
    reports = []
    for r in summary.reports:
        item = asdict(r)
        item["status"] = r.status.value
        reports.append(item)
    return {
        "ok": True,
        "date": summary.date,
        "regime": summary.regime,
        "buy": summary.buys_filled,
        "buy_cancelled": summary.buys_cancelled,
        "sell": summary.sells_filled,
        "sell_locked_limit_down": summary.sells_locked_limit_down,
        "whitelist_count": summary.whitelist_count,
        "next_day_plans_created": summary.next_day_plans_created,
        "active_positions_count": summary.active_positions_count,
        "reports": reports,
    }


def run_from_disk(
    *,
    date: Optional[str] = None,
    data_root: Optional[Path] = None,
    total_capital: float = 600_000.0,
    dry_run: bool = False,
    debug: bool = False,
) -> Dict[str, Any]:
    """从 backend/data/ 目录读取落盘数据并执行全链路引擎。"""
    root = data_root or DEFAULT_DATA_ROOT
    topdown_dir = root / "topdown"

    universe = load_universe(topdown_dir / "universe.json")
    names_by_code = {u.code: u.name for u in universe}

    resolved_date, bars_by_code, snaps_by_code = load_bars_and_snapshots_from_klines(
        root / "raw" / "klines.json",
        target_date=date,
        names_by_code=names_by_code,
    )
    breadth_probe = load_breadth_from_sentiment(root / "raw" / "sentiment.json", date="")
    run_date = date or resolved_date or breadth_probe.date or datetime.now().strftime("%Y-%m-%d")

    breadth = load_breadth_from_sentiment(root / "raw" / "sentiment.json", date=run_date)
    chain_analyses = load_chain_analyses(topdown_dir / "chain_analyses.json")
    domestic_audits = load_domestic_audits(topdown_dir / "domestic_audits.json")

    if debug:
        print(
            f"[DEBUG] data_root={root} | run_date={run_date} | sentiment_up={breadth.up_count} "
            f"| klines_bars={len(bars_by_code)} | universe={len(universe)} "
            f"| chain_analyses={len(chain_analyses)} | domestic_audits={len(domestic_audits)}",
            file=sys.stderr,
        )

    summary = run(
        date=run_date,
        data_dir=topdown_dir,
        breadth=breadth,
        bars_by_code=bars_by_code,
        domestic_snapshots=snaps_by_code,
        domestic_audits=domestic_audits,
        universe=universe,
        chain_analyses=chain_analyses,
        total_capital=total_capital,
        dry_run=dry_run,
    )
    return summary_to_api_payload(summary)


def main(argv: Optional[List[str]] = None) -> Dict[str, Any]:
    parser = argparse.ArgumentParser(description="Run Top-Down AIStock4A daily pipeline")
    parser.add_argument("--date", default=None, help="Target trading date YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Preview without persisting state")
    parser.add_argument("--total-capital", type=float, default=600_000.0, help="Total simulation capital")
    parser.add_argument("--data-root", default=None, help="Override data root directory")
    parser.add_argument("--debug", action="store_true", help="Print debug diagnostics to stderr")
    args = parser.parse_args(argv)

    payload = run_from_disk(
        date=args.date,
        data_root=Path(args.data_root) if args.data_root else None,
        total_capital=args.total_capital,
        dry_run=args.dry_run,
        debug=args.debug,
    )
    print(json.dumps(payload, ensure_ascii=False))
    return payload


if __name__ == "__main__":
    main()
