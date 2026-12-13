"""
AIStock4A 盘后调度兼容入口 (backend/jobs/topdown_daily.py)
供 backend/jobs/eod.py 或 backend/autotrade.py 在盘后 15:30 直接调用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from contracts.chain_contract import ChainAnalysisOutput
from contracts.domestic_sentiment import DomesticSentimentAudit
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import MarketBar
from engines.position_planner import PlannerConfig
from engines.regime_gate import MarketBreadthSnapshot
from engines.topdown_pipeline import DailyCycleSummary, TopDownPipeline, TopDownStateStore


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
