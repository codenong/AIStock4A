"""
Stage 5: 自上而下全链路胶水编排器 (Top-Down Pipeline Orchestrator)
串联 Stage 1 (全球风向标/产业链白名单) -> Stage 2 (疯狗市总闸门/防迷魂药)
-> Stage 3 (国内盘口共振/以损定仓预案) -> Stage 4 (T+1真实撮合与止盈止损)。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from contracts.chain_contract import ChainAnalysisOutput
from contracts.domestic_sentiment import (
    DomesticSentimentAudit,
    ThemeGateStatus,
    combine_regime_and_sentiment,
)
from engines.chain_mapper import ChainWhitelistMapper, StockProfile, StrategicWhitelistItem
from engines.domestic_resonance import DomesticResonanceValidator, DomesticStockSnapshot
from engines.execution_engine import (
    ExecutionReport,
    MarketBar,
    OrderStatus,
    PositionState,
    T1ExecutionEngine,
)
from engines.position_planner import PlannerConfig, PositionPlanner, TradePlan
from engines.regime_gate import MarketBreadthSnapshot, RegimeDecision, RegimeGateEngine


class TopDownStateStore:
    """本地 JSON 状态存储（对齐 AIStock4A 文件即数据库风格）。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.positions_path = self.data_dir / "positions.json"
        self.pending_plans_path = self.data_dir / "pending_plans.json"
        self.ledger_path = self.data_dir / "trade_ledger.json"
        self.whitelist_path = self.data_dir / "strategic_whitelist.json"

    def load_positions(self) -> List[PositionState]:
        if not self.positions_path.exists():
            return []
        raw = json.loads(self.positions_path.read_text(encoding="utf-8"))
        return [PositionState(**item) for item in raw]

    def save_positions(self, positions: List[PositionState]) -> None:
        self.positions_path.write_text(
            json.dumps([asdict(p) for p in positions], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def load_pending_plans(self) -> List[TradePlan]:
        if not self.pending_plans_path.exists():
            return []
        raw = json.loads(self.pending_plans_path.read_text(encoding="utf-8"))
        return [TradePlan(**item) for item in raw]

    def save_pending_plans(self, plans: List[TradePlan]) -> None:
        self.pending_plans_path.write_text(
            json.dumps([asdict(p) for p in plans], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def append_ledger(self, reports: List[ExecutionReport]) -> None:
        existing = []
        if self.ledger_path.exists():
            existing = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        for r in reports:
            if r.status == OrderStatus.FILLED:
                item = asdict(r)
                item["status"] = r.status.value
                existing.append(item)
        self.ledger_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def save_whitelist(self, items: List[StrategicWhitelistItem]) -> None:
        self.whitelist_path.write_text(
            json.dumps([asdict(x) for x in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


@dataclass
class DailyCycleSummary:
    date: str
    regime: str
    buys_filled: int = 0
    buys_cancelled: int = 0
    sells_filled: int = 0
    sells_locked_limit_down: int = 0
    whitelist_count: int = 0
    next_day_plans_created: int = 0
    active_positions_count: int = 0
    reports: List[ExecutionReport] = field(default_factory=list)


class TopDownPipeline:
    """每日盘后 EOD 全链路编排引擎。"""

    def __init__(
        self,
        store: TopDownStateStore,
        planner_config: Optional[PlannerConfig] = None,
    ) -> None:
        self.store = store
        self.regime_gate = RegimeGateEngine()
        self.resonance_validator = DomesticResonanceValidator()
        self.planner_config = planner_config or PlannerConfig()
        self.planner = PositionPlanner(self.planner_config)
        self.executor = T1ExecutionEngine()

    def run_daily_cycle(
        self,
        *,
        date: str,
        breadth: MarketBreadthSnapshot,
        bars_by_code: Dict[str, MarketBar],
        domestic_snapshots: Dict[str, DomesticStockSnapshot],
        domestic_audits: List[DomesticSentimentAudit],
        universe: List[StockProfile],
        chain_analyses: List[ChainAnalysisOutput],
        dry_run: bool = False,
    ) -> DailyCycleSummary:
        summary = DailyCycleSummary(date=date, regime="NORMAL")
        all_reports: List[ExecutionReport] = []

        positions = self.store.load_positions()
        pending_plans = self.store.load_pending_plans()

        # --- Step A1: 评估现有持仓的当日止盈止损与条件单撮合 ---
        surviving_positions: List[PositionState] = []
        for pos in positions:
            bar = bars_by_code.get(pos.code)
            if bar is None:
                surviving_positions.append(pos)
                continue
            next_pos, rep = self.executor.evaluate_position_day(pos, bar)
            all_reports.append(rep)
            if rep.status == OrderStatus.FILLED and rep.action == "SELL":
                summary.sells_filled += 1
            elif rep.status == OrderStatus.HELD_LIMIT_DOWN_LOCKED:
                summary.sells_locked_limit_down += 1
            if next_pos is not None:
                surviving_positions.append(next_pos)

        # --- Step A2: 撮合昨日盘后挂起的 T+1 买单 ---
        held_codes = {p.code for p in surviving_positions}
        for plan in pending_plans:
            if plan.code in held_codes:
                continue
            bar = bars_by_code.get(plan.code)
            if bar is None:
                continue
            new_pos, rep = self.executor.execute_buy_plan(plan, bar)
            all_reports.append(rep)
            if new_pos is not None and rep.status == OrderStatus.FILLED:
                surviving_positions.append(new_pos)
                held_codes.add(new_pos.code)
                summary.buys_filled += 1
            else:
                summary.buys_cancelled += 1

        # --- Step B: 全局“疯狗市”闸门 + 国内舆情防迷魂药 + 战略白名单 ---
        regime_dec: RegimeDecision = self.regime_gate.evaluate(breadth)
        summary.regime = regime_dec.regime.value

        theme_gates: Dict[str, ThemeGateStatus] = combine_regime_and_sentiment(
            regime_dec, domestic_audits
        )

        mapper = ChainWhitelistMapper(universe)
        whitelist: List[StrategicWhitelistItem] = []
        seen_wl = set()
        for analysis in chain_analyses:
            for item in mapper.build_whitelist(analysis):
                if item.code not in seen_wl:
                    whitelist.append(item)
                    seen_wl.add(item.code)
        summary.whitelist_count = len(whitelist)

        # --- Step C: 国内盘口承接共振 + 预案概率分仓生成次日挂单 ---
        used_capital = sum(p.qty * p.effective_cost for p in surviving_positions)
        next_plans: List[TradePlan] = []

        for item in whitelist:
            if item.code in held_codes:
                continue
            snap = domestic_snapshots.get(item.code)
            if snap is None:
                continue
            gate = theme_gates.get(
                item.theme,
                ThemeGateStatus(
                    theme=item.theme,
                    allow_new_buy=regime_dec.allow_new_buy,
                    tighten_trailing_stop=False,
                ),
            )
            res = self.resonance_validator.validate(snap, gate)
            if not res.passed:
                continue

            plan = self.planner.build_plan(
                code=item.code,
                name=item.name,
                ref_close=snap.close,
                primary_horizon=item.primary_horizon,
                is_bottleneck=item.is_bottleneck,
                expectation_gap=item.expectation_gap,
                resonance=res,
                regime=regime_dec,
                falsification_signals=item.falsification_signals,
                catalysts=item.catalysts,
            )
            if plan is None:
                continue
            if used_capital + plan.target_amount > self.planner_config.total_capital:
                continue
            next_plans.append(plan)
            used_capital += plan.target_amount

        summary.next_day_plans_created = len(next_plans)
        summary.active_positions_count = len(surviving_positions)
        summary.reports = all_reports

        if not dry_run:
            self.store.save_positions(surviving_positions)
            self.store.save_pending_plans(next_plans)
            self.store.append_ledger(all_reports)
            self.store.save_whitelist(whitelist)

        return summary
