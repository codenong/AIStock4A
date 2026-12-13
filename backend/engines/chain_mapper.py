"""
Stage 1C: 产业链战略白名单映射与纯度过滤器 (Strategic Whitelist Mapper)
将 AI 输出的标准化细分环节 (sub_sector) 映射到真实 A 股标的池，
执行流动性、ST 排雷和业务纯度过滤，生成带短/中/长周期标签的战略白名单。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from contracts.chain_contract import ChainAnalysisOutput, ImpactHorizon


@dataclass
class StockProfile:
    code: str
    name: str
    sub_sectors: List[str]
    is_st: bool = False
    is_suspended: bool = False
    avg_turnover_20d_wan: float = 0.0   # 20日日均成交额（万元）
    theme_revenue_ratio: float = 0.0    # 相关主题主营业务营收占比 (0~1)
    overseas_revenue_ratio: float = 0.0 # 海外营收占比 (0~1)


@dataclass
class WhitelistFilterConfig:
    min_avg_turnover_wan: float = 5000.0  # 过滤日均成交额低于 5000 万的流动性陷阱
    min_theme_purity: float = 0.30        # 核心业务营收占比至少 30%
    include_mixed_direction: bool = False # 是否纳入“分化”环节（默认只纳入明确“利多”）


@dataclass
class StrategicWhitelistItem:
    code: str
    name: str
    theme: str
    sub_sector: str
    direction: str
    primary_horizon: str       # short / mid / long
    drive_type: str            # 情绪溢价 / 涨价订单 / 格局重塑
    is_bottleneck: bool
    expectation_gap: str
    purity_score: float        # 综合纯度与映射得分 (0~100)
    falsification_signals: List[str] = field(default_factory=list)
    catalysts: List[str] = field(default_factory=list)


class ChainWhitelistMapper:
    """
    负责将 AI 结构化推演结果与本地 A 股静态映射库对接，过滤出高纯度战略白名单。
    """

    def __init__(
        self,
        universe: List[StockProfile],
        config: Optional[WhitelistFilterConfig] = None,
    ) -> None:
        self.universe = universe
        self.config = config or WhitelistFilterConfig()

    def build_whitelist(self, analysis: ChainAnalysisOutput) -> List[StrategicWhitelistItem]:
        allowed_directions = {"利多", "分化"} if self.config.include_mixed_direction else {"利多"}
        target_impacts = {
            imp.sub_sector: imp
            for imp in analysis.chain_impacts
            if imp.direction in allowed_directions
        }
        if not target_impacts:
            return []

        whitelist: List[StrategicWhitelistItem] = []
        seen_codes = set()

        for stock in self.universe:
            if stock.code in seen_codes:
                continue
            if stock.is_st or stock.is_suspended or "ST" in stock.name.upper():
                continue
            if stock.avg_turnover_20d_wan < self.config.min_avg_turnover_wan:
                continue
            if stock.theme_revenue_ratio < self.config.min_theme_purity:
                continue

            matched_sectors = [s for s in stock.sub_sectors if s in target_impacts]
            if not matched_sectors:
                continue

            # 若命中多个环节，优先取卡脖子或置信度最高的环节
            best_impact = max(
                (target_impacts[s] for s in matched_sectors),
                key=lambda x: (x.is_bottleneck, x.confidence == "高"),
            )

            # 计算业务纯度与海外映射综合分
            purity_score = round(
                min(
                    stock.theme_revenue_ratio * 60.0
                    + stock.overseas_revenue_ratio * 25.0
                    + (15.0 if best_impact.is_bottleneck else 0.0),
                    100.0,
                ),
                1,
            )

            whitelist.append(
                StrategicWhitelistItem(
                    code=stock.code,
                    name=stock.name,
                    theme=analysis.theme.value,
                    sub_sector=best_impact.sub_sector,
                    direction=best_impact.direction,
                    primary_horizon=best_impact.primary_horizon.value,
                    drive_type=best_impact.drive_type,
                    is_bottleneck=best_impact.is_bottleneck,
                    expectation_gap=analysis.expectation_gap,
                    purity_score=purity_score,
                    falsification_signals=analysis.falsification_signals,
                    catalysts=analysis.key_catalysts_ahead,
                )
            )
            seen_codes.add(stock.code)

        whitelist.sort(key=lambda x: (x.is_bottleneck, x.purity_score), reverse=True)
        return whitelist

    @staticmethod
    def save_whitelist(items: List[StrategicWhitelistItem], output_path: Path) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [asdict(item) for item in items]
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")