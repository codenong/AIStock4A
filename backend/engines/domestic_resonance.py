"""
Stage 3A: 国内盘口与结构共振校验器 (Domestic Resonance Validator)
解决“海外涨了但 A 股不认 / 高开低走被量化收割”的跨市场脱敏问题。
在全局闸门放行的前提下，用标的自身的温斯坦阶段、量比与日内承接度做二次确认，
区分出 TRIAL（不明朗期试错信号）与 CONFIRMED（右侧放量确认信号）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional

from contracts.domestic_sentiment import ThemeGateStatus


class SignalTier(str, Enum):
    TRIAL = "TRIAL"          # 不明朗期试错底仓信号
    CONFIRMED = "CONFIRMED"  # 右侧放量确认信号
    REJECTED = "REJECTED"    # 未通过本地盘口共振


@dataclass
class DomesticStockSnapshot:
    code: str
    name: str
    date: str
    weinstein_stage: int          # 1=筑底, 2=上升, 3=滞涨, 4=下跌
    prev_close: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    avg_volume_20d: float
    intraday_vwap: Optional[float] = None
    is_suspended: bool = False

    @property
    def open_gap_pct(self) -> float:
        if self.prev_close <= 0:
            return 0.0
        return (self.open - self.prev_close) / self.prev_close * 100.0

    @property
    def daily_return_pct(self) -> float:
        if self.prev_close <= 0:
            return 0.0
        return (self.close - self.prev_close) / self.prev_close * 100.0

    @property
    def close_vs_open_pct(self) -> float:
        if self.open <= 0:
            return 0.0
        return (self.close - self.open) / self.open * 100.0

    @property
    def vol_ratio(self) -> float:
        if self.avg_volume_20d <= 0:
            return 1.0
        return self.volume / self.avg_volume_20d

    @property
    def upper_shadow_ratio(self) -> float:
        total_range = self.high - self.low
        if total_range <= 1e-6:
            return 0.0
        body_top = max(self.open, self.close)
        return (self.high - body_top) / total_range


@dataclass
class ResonanceConfig:
    high_open_trap_gap_pct: float = 3.5     # 高开 >= 3.5% 且收阴/长上影视为假映射陷阱
    min_trial_vol_ratio: float = 1.2        # 试错信号最小量比
    min_confirmed_vol_ratio: float = 1.8    # 确认信号最小量比
    min_confirmed_ret_pct: float = 2.0      # 确认信号最小阳线涨幅 (%)
    max_upper_shadow_ratio: float = 0.55    # 允许的最大上影线比例


@dataclass
class ResonanceResult:
    code: str
    name: str
    date: str
    passed: bool
    signal_tier: SignalTier
    resonance_score: float
    reasons: List[str] = field(default_factory=list)


class DomesticResonanceValidator:
    """国内盘口承接与结构共振校验器。"""

    def __init__(self, config: Optional[ResonanceConfig] = None) -> None:
        self.config = config or ResonanceConfig()

    def validate(
        self,
        snap: DomesticStockSnapshot,
        theme_gate: ThemeGateStatus,
    ) -> ResonanceResult:
        cfg = self.config

        # 1. 全局与国内舆情闸门一票否决
        if not theme_gate.allow_new_buy:
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=0.0,
                reasons=[f"闸门拦截: {'; '.join(theme_gate.reasons)}"],
            )

        if snap.is_suspended or snap.volume <= 0:
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=0.0,
                reasons=["停牌或无成交量"],
            )

        # 2. 温斯坦阶段过滤：拒绝第3阶段高位滞涨、第4阶段下跌
        if snap.weinstein_stage in (3, 4):
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=10.0,
                reasons=[f"标的处于温斯坦第 {snap.weinstein_stage} 阶段（滞涨/下跌），不接飞刀"],
            )

        # 3. 高开低走 / 放巨量滞涨陷阱过滤
        if snap.open_gap_pct >= cfg.high_open_trap_gap_pct and (
            snap.close < snap.open or snap.upper_shadow_ratio > cfg.max_upper_shadow_ratio
        ):
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=15.0,
                reasons=[
                    f"高开 {snap.open_gap_pct:+.2f}% 后承接失败（收阴或长上影 {snap.upper_shadow_ratio:.0%}），疑似假映射派发"
                ],
            )

        if snap.upper_shadow_ratio > cfg.max_upper_shadow_ratio and snap.vol_ratio >= 2.0:
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=20.0,
                reasons=["放巨量留长上影线，抛压过重"],
            )

        # 4. 承接力检验：收盘强于开盘或站上均价线
        vwap_ok = snap.intraday_vwap is None or snap.close >= snap.intraday_vwap * 0.995
        support_ok = snap.close >= snap.open or vwap_ok
        if not support_ok:
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=False,
                signal_tier=SignalTier.REJECTED,
                resonance_score=25.0,
                reasons=["收盘跌破开盘价与日内均价，资金承接不足"],
            )

        # 5. 区分 CONFIRMED (右侧确认) vs TRIAL (潜伏试错)
        if (
            snap.weinstein_stage == 2
            and snap.vol_ratio >= cfg.min_confirmed_vol_ratio
            and snap.daily_return_pct >= cfg.min_confirmed_ret_pct
            and snap.close > snap.open
        ):
            score = min(70.0 + snap.vol_ratio * 8.0, 100.0)
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=True,
                signal_tier=SignalTier.CONFIRMED,
                resonance_score=round(score, 1),
                reasons=[
                    f"第2阶段放量 {snap.vol_ratio:.2f}x 阳线突破 ({snap.daily_return_pct:+.2f}%)，盘口右侧确认"
                ],
            )

        if snap.vol_ratio >= cfg.min_trial_vol_ratio:
            score = min(50.0 + snap.vol_ratio * 10.0, 75.0)
            return ResonanceResult(
                code=snap.code,
                name=snap.name,
                date=snap.date,
                passed=True,
                signal_tier=SignalTier.TRIAL,
                resonance_score=round(score, 1),
                reasons=[
                    f"第{snap.weinstein_stage}阶段温和放量 {snap.vol_ratio:.2f}x 且承接良好，符合不明朗期试错条件"
                ],
            )

        return ResonanceResult(
            code=snap.code,
            name=snap.name,
            date=snap.date,
            passed=False,
            signal_tier=SignalTier.REJECTED,
            resonance_score=30.0,
            reasons=[f"量比 {snap.vol_ratio:.2f}x 偏低，尚无明显先知资金异动痕迹"],
        )
