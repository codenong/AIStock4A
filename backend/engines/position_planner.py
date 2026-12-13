"""
Stage 3B: 预案分支与概率/以损定仓引擎 (Position Planner)
废弃原版“每只固定买 5 万”的均分逻辑，改为：
1. 以损定仓：单笔最大可承受亏损 / 实际止损幅度 = 基础仓位上限。
2. 概率分层：TRIAL（试错底仓 50%） vs CONFIRMED（确认全配 100%），叠加卡脖子/预期差弹性系数。
3. 双维锁风险：按 short/mid/long 周期差异化绑定止损幅度与催化时间窗（并受 Stage 2 全局闸门动态调控）。
4. 输出结构化分支预案（供 Stage 4 T+1 撮合与盘中条件单执行）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from engines.domestic_resonance import ResonanceResult, SignalTier
from engines.regime_gate import RegimeDecision


@dataclass
class HorizonRiskProfile:
    base_stop_loss_pct: float
    time_stop_days: int
    time_stop_min_gain_pct: float


DEFAULT_HORIZON_PROFILES: Dict[str, HorizonRiskProfile] = {
    "short": HorizonRiskProfile(base_stop_loss_pct=6.0, time_stop_days=3, time_stop_min_gain_pct=2.0),
    "mid": HorizonRiskProfile(base_stop_loss_pct=8.0, time_stop_days=10, time_stop_min_gain_pct=3.0),
    "long": HorizonRiskProfile(base_stop_loss_pct=10.0, time_stop_days=20, time_stop_min_gain_pct=5.0),
}


@dataclass
class PlannerConfig:
    total_capital: float = 600_000.0
    max_risk_per_trade_pct: float = 1.0     # 单笔最大风险敞口（默认总资金 1%，即 6000 元）
    max_single_position_pct: float = 15.0   # 单票硬上限（默认总资金 15%，即 90000 元）
    trial_weight: float = 0.50              # 试错仓位系数
    confirmed_weight: float = 1.00          # 确认仓位系数
    bottleneck_boost: float = 1.15          # 卡脖子环节+强预期差弹性加成
    max_buy_gap_pct: float = 2.5            # 次日高开容忍上限 (%)
    min_buy_gap_pct: float = -2.5           # 次日低开失效下限 (%)


@dataclass
class TradePlan:
    code: str
    name: str
    signal_date: str
    signal_tier: str                        # TRIAL / CONFIRMED
    primary_horizon: str                    # short / mid / long
    ref_close: float                        # T 日收盘参考价
    target_amount: float                    # 计划买入金额
    effective_stop_loss_pct: float          # 经全局闸门调整后的有效止损比例 (%)
    trailing_stop_pct: float                # 峰值回撤止盈比例 (%)
    disable_time_stop: bool                 # 狂热模式是否关闭时间止损
    time_stop_days: int
    time_stop_min_gain_pct: float
    max_buy_gap_pct: float
    min_buy_gap_pct: float
    branches: Dict[str, str] = field(default_factory=dict)


class PositionPlanner:
    """预案与概率分仓引擎。"""

    def __init__(
        self,
        config: Optional[PlannerConfig] = None,
        horizon_profiles: Optional[Dict[str, HorizonRiskProfile]] = None,
    ) -> None:
        self.config = config or PlannerConfig()
        self.horizon_profiles = horizon_profiles or DEFAULT_HORIZON_PROFILES

    def build_plan(
        self,
        *,
        code: str,
        name: str,
        ref_close: float,
        primary_horizon: str,
        is_bottleneck: bool,
        expectation_gap: str,
        resonance: ResonanceResult,
        regime: RegimeDecision,
        falsification_signals: Optional[List[str]] = None,
        catalysts: Optional[List[str]] = None,
    ) -> Optional[TradePlan]:
        if not resonance.passed or resonance.signal_tier == SignalTier.REJECTED:
            return None
        if ref_close <= 0:
            return None

        cfg = self.config
        profile = self.horizon_profiles.get(primary_horizon, self.horizon_profiles["mid"])

        # 1. 结合 Stage 2 全局闸门重算有效止损与回撤止盈幅度
        effective_stop_pct = round(profile.base_stop_loss_pct * regime.stop_loss_factor, 2)
        trailing_stop_pct = round(profile.base_stop_loss_pct * regime.trailing_stop_factor, 2)

        # 2. 以损定仓：最大单笔容忍亏损 / 有效止损幅度
        max_loss_yuan = cfg.total_capital * (cfg.max_risk_per_trade_pct / 100.0)
        risk_based_amount = max_loss_yuan / max(effective_stop_pct / 100.0, 0.01)

        # 3. 信号概率分层 + 产业卡脖子弹性加权
        tier_weight = (
            cfg.confirmed_weight if resonance.signal_tier == SignalTier.CONFIRMED else cfg.trial_weight
        )
        boost = (
            cfg.bottleneck_boost
            if (is_bottleneck and expectation_gap in ("新变量首次出现", "趋势超预期加速"))
            else 1.0
        )

        raw_amount = risk_based_amount * tier_weight * boost
        hard_cap = cfg.total_capital * (cfg.max_single_position_pct / 100.0)
        target_amount = round(min(raw_amount, hard_cap), 2)

        # 4. 组装可执行分支预案
        falsify_txt = "; ".join(falsification_signals or ["大背景逻辑证伪"])
        catalyst_txt = "; ".join(catalysts or ["下一关键产业/政策节点"])
        branches = {
            "on_gap_guard": (
                f"次日开盘涨幅超出 [{cfg.min_buy_gap_pct:+.1f}%, {cfg.max_buy_gap_pct:+.1f}%] 则取消买入（防追高与破位）"
            ),
            "on_breakout_add": (
                "当前为试错底仓，若后续放量确认且催化落地可补齐剩余 50% 额度"
                if resonance.signal_tier == SignalTier.TRIAL
                else "当前已为确认仓位，持仓待涨不再追高"
            ),
            "on_price_stop": f"以 T+1 实际成交价为基准，触发 -{effective_stop_pct}% 硬止损或 -{trailing_stop_pct}% 峰值回撤离场",
            "on_time_stop": (
                "全局处于发疯上涨模式，关闭时间止损，锁仓让利润奔跑"
                if regime.disable_time_stop
                else f"围绕催化 ({catalyst_txt}) 持仓满 {profile.time_stop_days} 天收益 < {profile.time_stop_min_gain_pct}% 则时间止损"
            ),
            "on_falsify_exit": f"若出现证伪信号 ({falsify_txt})，次日开盘无条件撤退",
        }

        return TradePlan(
            code=code,
            name=name,
            signal_date=resonance.date,
            signal_tier=resonance.signal_tier.value,
            primary_horizon=primary_horizon,
            ref_close=ref_close,
            target_amount=target_amount,
            effective_stop_loss_pct=effective_stop_pct,
            trailing_stop_pct=trailing_stop_pct,
            disable_time_stop=regime.disable_time_stop,
            time_stop_days=profile.time_stop_days,
            time_stop_min_gain_pct=profile.time_stop_min_gain_pct,
            max_buy_gap_pct=cfg.max_buy_gap_pct,
            min_buy_gap_pct=cfg.min_buy_gap_pct,
            branches=branches,
        )
