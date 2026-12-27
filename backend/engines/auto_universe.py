"""
Stage 8: 全自动选股入池、持仓保护剔除与多级背景视图管理器 (Auto Pool Manager)
彻底摆脱手工维护 universe.json：
1. 自动选入：根据 AI 产业链细分环节，从全市场/板块成分股与 K 线自动提取合规标的。
2. 自动剔除（持仓保护）：逻辑失效或掉出白名单的标的自动剔除；但当前有持仓的标的强制保留直到清仓。
3. 多级分类：按背景周期 (short/mid/long) 与关注状态 (WAITING_TRIGGER 重点等待触发 / ACTIVE_POSITION / WATCHLIST) 组织，
   每条记录携带完整背景逻辑、当前最新信息与所处温斯坦阶段，供列表直接展示。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from statistics import mean
from typing import Dict, List, Optional, Set

from contracts.chain_contract import ChainAnalysisOutput
from engines.chain_mapper import ChainWhitelistMapper, StockProfile, StrategicWhitelistItem, WhitelistFilterConfig
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import PositionState


class FocusStatus(str, Enum):
    WAITING_TRIGGER = "WAITING_TRIGGER"  # 重点关注：大背景确立，等待事件催化或盘口突破触发
    ACTIVE_POSITION = "ACTIVE_POSITION"  # 持仓中（受保护，绝不自动剔除）
    WATCHLIST = "WATCHLIST"              # 常规列表：保留背景、当前信息与阶段供随时查阅


STAGE_LABELS = {
    1: "第1阶段(筑底潜伏)",
    2: "第2阶段(上升趋势)",
    3: "第3阶段(高位滞涨)",
    4: "第4阶段(下跌趋势)",
}

# 按周期设定未命中冷却缓冲期（交易日）：short 5天 / mid 15天 / long 25天
HORIZON_COOLDOWN_DAYS = {
    "short": 5,
    "mid": 15,
    "long": 25,
}


@dataclass
class SectorMemberMeta:
    code: str
    name: str
    sub_sectors: List[str]
    theme_revenue_ratio: float = 0.50     # 若未接财报库，可默认给板块核心成分股 0.50
    overseas_revenue_ratio: float = 0.0
    is_st: bool = False
    impact_direction: str = "利多"        # 利多 | 利空 | 分化
    impact_reason: str = ""


@dataclass
class PoolEntry:
    code: str
    name: str
    horizon_tier: str            # "short" | "mid" | "long"
    focus_status: str            # WAITING_TRIGGER / ACTIVE_POSITION / WATCHLIST
    has_position: bool
    removal_blocked_by_position: bool
    theme: str
    sub_sector: str
    background_summary: str      # 大背景逻辑说明
    current_info: str            # 当前最新信息（量价异动/催化/盈亏/风险提示）
    weinstein_stage: int
    weinstein_stage_label: str
    is_bottleneck: bool
    purity_score: float
    catalysts: List[str] = field(default_factory=list)
    falsification_signals: List[str] = field(default_factory=list)
    updated_at: str = ""
    missed_days: int = 0
    last_hit_date: str = ""


@dataclass
class AutoPoolSnapshot:
    date: str
    focus_waiting: List[PoolEntry] = field(default_factory=list)
    held_protected: List[PoolEntry] = field(default_factory=list)
    watchlist_by_horizon: Dict[str, List[PoolEntry]] = field(
        default_factory=lambda: {"short": [], "mid": [], "long": []}
    )
    auto_removed_codes: List[str] = field(default_factory=list)


def build_auto_universe_from_sectors(
    sector_members: List[SectorMemberMeta],
    klines_raw: Dict[str, list],
) -> List[StockProfile]:
    """
    自动从板块成分股与 klines.json 构建 StockProfile 候选池，
    自动计算近20日均成交额并标记停牌/ST，无需人工维护 universe.json。
    """
    profiles: List[StockProfile] = []
    for m in sector_members:
        bare = m.code[2:] if len(m.code) > 2 and m.code[:2].lower() in ("sh", "sz", "bj") else m.code
        series = klines_raw.get(m.code) or klines_raw.get(bare) or []
        if isinstance(series, dict):
            series = series.get("nodes") or series.get("bars") or series.get("klines") or []
        avg_turn_wan = 0.0
        is_susp = True
        if isinstance(series, list) and len(series) >= 1:
            recent = series[-20:]
            turnovers = []
            for row in recent:
                if isinstance(row, dict):
                    c = float(row.get("close", 0.0) or 0.0)
                    v = float(row.get("volume", 0.0) or 0.0)
                    amt = float(row.get("amount") or 0.0)
                elif isinstance(row, (list, tuple)) and len(row) >= 6:
                    c = float(row[2] or 0.0)
                    v = float(row[5] or 0.0)
                    amt = float(row[6] or 0.0) if len(row) > 6 else 0.0
                else:
                    continue
                if v > 0 and c > 0:
                    # 优先用真实成交额(元)；缺失时按 价 * 手 * 100 估算。结果单位为万元
                    turnovers.append(amt / 1e4 if amt > 0 else c * v / 100.0)
            if turnovers:
                avg_turn_wan = round(mean(turnovers), 1)
                is_susp = False

        profiles.append(
            StockProfile(
                code=m.code,
                name=m.name,
                sub_sectors=m.sub_sectors,
                is_st=m.is_st or ("ST" in m.name.upper()),
                is_suspended=is_susp,
                avg_turnover_20d_wan=avg_turn_wan,
                theme_revenue_ratio=m.theme_revenue_ratio,
                overseas_revenue_ratio=m.overseas_revenue_ratio,
            )
        )
    return profiles


class AutoPoolManager:
    """自动选入、自动剔除（持仓保护）与短/中/长 + 等待触发分级管理器。"""

    def __init__(self, filter_config: Optional[WhitelistFilterConfig] = None) -> None:
        self.filter_config = filter_config or WhitelistFilterConfig()

    def refresh_pool(
        self,
        *,
        date: str,
        previous_entries: List[PoolEntry],
        positions: List[PositionState],
        universe: List[StockProfile],
        chain_analyses: List[ChainAnalysisOutput],
        domestic_snapshots: Dict[str, DomesticStockSnapshot],
        cyclical_status: Optional[List[dict]] = None,
    ) -> AutoPoolSnapshot:
        held_map: Dict[str, PositionState] = {p.code: p for p in positions}
        prev_map: Dict[str, PoolEntry] = {e.code: e for e in previous_entries}
        analysis_by_theme: Dict[str, ChainAnalysisOutput] = {a.theme.value: a for a in chain_analyses}

        # 1. 自动选入：基于最新产业链分析与合规过滤生成当前有效白名单
        mapper = ChainWhitelistMapper(universe, self.filter_config)
        new_wl_map: Dict[str, StrategicWhitelistItem] = {}
        for analysis in chain_analyses:
            for item in mapper.build_whitelist(analysis):
                if item.code not in new_wl_map:
                    new_wl_map[item.code] = item

        snapshot = AutoPoolSnapshot(date=date)
        kept_codes: Set[str] = set()

        # 2. 先处理当前白名单自动选入的标的
        for code, wl in new_wl_map.items():
            snap = domestic_snapshots.get(code)
            stage = snap.weinstein_stage if snap else 1
            stage_label = STAGE_LABELS.get(stage, f"阶段{stage}")
            analysis = analysis_by_theme.get(wl.theme)
            bg_summary = analysis.event_summary if analysis else f"{wl.theme} / {wl.sub_sector} 主线"

            has_pos = code in held_map
            if has_pos:
                pos = held_map[code]
                status = FocusStatus.ACTIVE_POSITION.value
                cur_info = f"持仓中（第{pos.holding_days}天，成本 {pos.effective_cost:.2f}，峰值 {pos.peak_rate_pct:+.2f}%）"
            else:
                # 真有事件催化时资金不看技术指标，温斯坦仅作参考展示，不阻断进入重点关注
                status = FocusStatus.WAITING_TRIGGER.value
                vol_txt = f"量比 {snap.vol_ratio:.2f}x" if snap else "等待量价"
                cat_txt = f"待触发催化: {wl.catalysts[0]}" if wl.catalysts else "等待盘口突破信号"
                cur_info = f"{vol_txt} | {cat_txt} (参考:{stage_label})"

            entry = PoolEntry(
                code=code,
                name=wl.name,
                horizon_tier=wl.primary_horizon,
                focus_status=status,
                has_position=has_pos,
                removal_blocked_by_position=False,
                theme=wl.theme,
                sub_sector=wl.sub_sector,
                background_summary=bg_summary,
                current_info=cur_info,
                weinstein_stage=stage,
                weinstein_stage_label=stage_label,
                is_bottleneck=wl.is_bottleneck,
                purity_score=wl.purity_score,
                catalysts=wl.catalysts,
                falsification_signals=wl.falsification_signals,
                updated_at=date,
                missed_days=0,
                last_hit_date=date,
            )
            kept_codes.add(code)
            self._bucket_entry(snapshot, entry)

        # 2.5 若板块处于AI推演利多方向，但本地 klines.json 暂未收录该种子股行情，保留在对应周期常规观察池（不参与实盘/模拟买入）
        for analysis in chain_analyses:
            bullish_impacts = [imp for imp in analysis.chain_impacts if imp.direction == "利多"]
            for imp in bullish_impacts:
                for prof in universe:
                    if prof.code in kept_codes or prof.is_st:
                        continue
                    if imp.sub_sector not in prof.sub_sectors:
                        continue
                    if prof.code in domestic_snapshots or prof.avg_turnover_20d_wan > 0:
                        continue
                    entry = PoolEntry(
                        code=prof.code,
                        name=prof.name,
                        horizon_tier=imp.primary_horizon,
                        focus_status=FocusStatus.WATCHLIST.value,
                        has_position=False,
                        removal_blocked_by_position=False,
                        theme=analysis.theme.value,
                        sub_sector=imp.sub_sector,
                        background_summary=analysis.event_summary,
                        current_info="本地 klines.json 暂缺该股行情（仅观察，待补充K线后参与共振）",
                        weinstein_stage=1,
                        weinstein_stage_label=STAGE_LABELS[1],
                        is_bottleneck=imp.is_bottleneck,
                        purity_score=round(prof.theme_revenue_ratio * 100.0, 1),
                        catalysts=list(analysis.key_catalysts_ahead),
                        falsification_signals=list(analysis.falsification_signals),
                        updated_at=date,
                    )
                    kept_codes.add(prof.code)
                    self._bucket_entry(snapshot, entry)

        # 3. 检查旧池子与持仓：无持仓且不在新白名单 -> 自动剔除；有持仓 -> 强制保留！
        for code, pos in held_map.items():
            if code in kept_codes:
                continue
            prev = prev_map.get(code)
            snap = domestic_snapshots.get(code)
            stage = snap.weinstein_stage if snap else (prev.weinstein_stage if prev else 2)
            entry = PoolEntry(
                code=code,
                name=pos.name,
                horizon_tier=pos.primary_horizon,
                focus_status=FocusStatus.ACTIVE_POSITION.value,
                has_position=True,
                removal_blocked_by_position=True,
                theme=prev.theme if prev else "held_legacy",
                sub_sector=prev.sub_sector if prev else "持仓保护保留",
                background_summary=prev.background_summary if prev else "原建仓背景已移出最新白名单，因尚有持仓强制保留跟踪",
                current_info=f"[持仓保护] 已掉出最新白名单，继续盯防止损（第{pos.holding_days}天，峰值 {pos.peak_rate_pct:+.2f}%）",
                weinstein_stage=stage,
                weinstein_stage_label=STAGE_LABELS.get(stage, f"阶段{stage}"),
                is_bottleneck=prev.is_bottleneck if prev else False,
                purity_score=prev.purity_score if prev else 0.0,
                catalysts=prev.catalysts if prev else [],
                falsification_signals=prev.falsification_signals if prev else [],
                updated_at=date,
            )
            kept_codes.add(code)
            self._bucket_entry(snapshot, entry)

        # 3.5 冷却缓冲期：short 5天 / mid 15天 / long 25天（明确逻辑证伪或跌入第4阶段时立刻踢出）
        for old_code, prev in prev_map.items():
            if old_code in kept_codes:
                continue
            snap = domestic_snapshots.get(old_code)
            stage = snap.weinstein_stage if snap else prev.weinstein_stage
            stage_label = STAGE_LABELS.get(stage, f"阶段{stage}")

            # 检查是否明确触发「逻辑证伪」或「跌入阶段 4」
            theme_analysis = analysis_by_theme.get(prev.theme)
            is_falsified = False
            if theme_analysis is not None:
                gap_val = getattr(theme_analysis.expectation_gap, "value", str(theme_analysis.expectation_gap))
                if gap_val in ("证伪", "逻辑证伪"):
                    is_falsified = True
                for imp in (theme_analysis.chain_impacts or []):
                    if imp.sub_sector == prev.sub_sector and imp.direction == "利空":
                        is_falsified = True
                        break

            if is_falsified:
                snapshot.auto_removed_codes.append(old_code)
                continue

            new_missed = prev.missed_days if prev.updated_at == date else (prev.missed_days + 1)
            cooldown = HORIZON_COOLDOWN_DAYS.get(prev.horizon_tier, 15)
            if new_missed < cooldown:
                buf_entry = PoolEntry(
                    code=prev.code,
                    name=prev.name,
                    horizon_tier=prev.horizon_tier,
                    focus_status=prev.focus_status,
                    has_position=False,
                    removal_blocked_by_position=False,
                    theme=prev.theme,
                    sub_sector=prev.sub_sector,
                    background_summary=prev.background_summary,
                    current_info=f"[冷却缓冲 {new_missed}/{cooldown}天] 逻辑未证伪，保留观察（参考:{stage_label}）",
                    weinstein_stage=stage,
                    weinstein_stage_label=stage_label,
                    is_bottleneck=prev.is_bottleneck,
                    purity_score=prev.purity_score,
                    catalysts=list(prev.catalysts),
                    falsification_signals=list(prev.falsification_signals),
                    updated_at=date,
                    missed_days=new_missed,
                    last_hit_date=prev.last_hit_date or prev.updated_at,
                )
                kept_codes.add(old_code)
                self._bucket_entry(snapshot, buf_entry)
            else:
                snapshot.auto_removed_codes.append(old_code)

        # 结合强周期出清状态、long 长期定性与卡脖子纯度排序
        favorable_cyclical = {
            str(cy.get("sub_sector") or "")
            for cy in (cyclical_status or [])
            if cy.get("supply_cycle_stage") in ("深度出清", "温和去化")
            and "饱和" not in str(cy.get("demand_saturation") or "")
        }
        for entry in snapshot.focus_waiting:
            if entry.sub_sector in favorable_cyclical:
                entry.current_info = f"{entry.current_info} | 强周期出清共振"

        snapshot.focus_waiting.sort(
            key=lambda e: (
                e.missed_days == 0,
                e.is_bottleneck,
                e.sub_sector in favorable_cyclical,
                e.horizon_tier == "long",
                e.purity_score,
            ),
            reverse=True,
        )
        return snapshot

    @staticmethod
    def _bucket_entry(snapshot: AutoPoolSnapshot, entry: PoolEntry) -> None:
        if entry.focus_status == FocusStatus.ACTIVE_POSITION.value:
            snapshot.held_protected.append(entry)
        elif entry.focus_status == FocusStatus.WAITING_TRIGGER.value:
            snapshot.focus_waiting.append(entry)
        else:
            tier = entry.horizon_tier if entry.horizon_tier in snapshot.watchlist_by_horizon else "mid"
            snapshot.watchlist_by_horizon[tier].append(entry)

    @staticmethod
    def save_snapshot(snapshot: AutoPoolSnapshot, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(snapshot), ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def load_previous_entries(path: Path) -> List[PoolEntry]:
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries: List[PoolEntry] = []
        valid_fields = set(PoolEntry.__dataclass_fields__.keys())
        for item in raw.get("focus_waiting", []):
            entries.append(PoolEntry(**{k: v for k, v in item.items() if k in valid_fields}))
        for item in raw.get("held_protected", []):
            entries.append(PoolEntry(**{k: v for k, v in item.items() if k in valid_fields}))
        for tier_items in raw.get("watchlist_by_horizon", {}).values():
            for item in tier_items:
                entries.append(PoolEntry(**{k: v for k, v in item.items() if k in valid_fields}))
        return entries
