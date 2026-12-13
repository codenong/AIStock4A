"""
Stage 3 离线验证脚本：
测试国内盘口共振拦截假映射、TRIAL vs CONFIRMED 概率分仓、以损定仓与不同周期的时间止损绑定。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.domestic_sentiment import ThemeGateStatus
from engines.domestic_resonance import (
    DomesticResonanceValidator,
    DomesticStockSnapshot,
    SignalTier,
)
from engines.position_planner import PlannerConfig, PositionPlanner
from engines.regime_gate import MarketRegime, RegimeDecision


def test_stage3():
    validator = DomesticResonanceValidator()
    planner = PositionPlanner(PlannerConfig(total_capital=600_000.0, max_risk_per_trade_pct=1.0))

    gate_ok = ThemeGateStatus(theme="power_grid", allow_new_buy=True, tighten_trailing_stop=False)
    gate_blocked = ThemeGateStatus(
        theme="ai_race", allow_new_buy=False, tighten_trailing_stop=True, reasons=["迷魂药过热"]
    )

    normal_regime = RegimeDecision(
        date="2026-12-12",
        regime=MarketRegime.NORMAL,
        allow_new_buy=True,
        disable_time_stop=False,
        stop_loss_factor=1.0,
        trailing_stop_factor=1.0,
        up_ratio=0.52,
        turnover_ratio=1.05,
    )
    bull_regime = RegimeDecision(
        date="2026-12-12",
        regime=MarketRegime.BULL_FRENZY,
        allow_new_buy=True,
        disable_time_stop=True,
        stop_loss_factor=1.0,
        trailing_stop_factor=1.4,
        up_ratio=0.78,
        turnover_ratio=1.4,
    )

    # 1. 假映射：受海外刺激高开 +4.2% 后直接收阴砸盘 -> 必须被国内盘口拦截
    fake_snap = DomesticStockSnapshot(
        code="600001", name="高开低走伪龙头", date="2026-12-12",
        weinstein_stage=2, prev_close=10.0, open=10.42, high=10.48, low=9.90, close=9.95,
        volume=20000, avg_volume_20d=10000,
    )
    res_fake = validator.validate(fake_snap, gate_ok)
    assert res_fake.passed is False and res_fake.signal_tier == SignalTier.REJECTED

    # 2. 闸门拦截：即使盘口好，闸门禁止也不放行
    good_snap = DomesticStockSnapshot(
        code="600002", name="算力核心", date="2026-12-12",
        weinstein_stage=2, prev_close=20.0, open=20.1, high=20.9, low=20.0, close=20.8,
        volume=22000, avg_volume_20d=10000, intraday_vwap=20.5,
    )
    res_blocked = validator.validate(good_snap, gate_blocked)
    assert res_blocked.passed is False

    # 3. 试错信号 (TRIAL)：第1阶段温和放量 1.35x -> 50% 试错仓位
    trial_snap = DomesticStockSnapshot(
        code="600003", name="筑底潜伏电力", date="2026-12-12",
        weinstein_stage=1, prev_close=15.0, open=15.05, high=15.35, low=14.98, close=15.25,
        volume=13500, avg_volume_20d=10000, intraday_vwap=15.18,
    )
    res_trial = validator.validate(trial_snap, gate_ok)
    assert res_trial.passed is True and res_trial.signal_tier == SignalTier.TRIAL

    plan_trial = planner.build_plan(
        code="600003", name="筑底潜伏电力", ref_close=15.25,
        primary_horizon="short", is_bottleneck=False, expectation_gap="新变量首次出现",
        resonance=res_trial, regime=normal_regime,
    )
    # 600000 * 1% / 6% = 100000, TRIAL * 0.5 = 50000
    assert plan_trial is not None
    assert plan_trial.target_amount == 50000.0
    assert plan_trial.time_stop_days == 3

    # 4. 确认信号 (CONFIRMED) + 卡脖子加成 + 发疯上涨模式
    res_conf = validator.validate(good_snap, gate_ok)
    assert res_conf.passed is True and res_conf.signal_tier == SignalTier.CONFIRMED

    plan_conf = planner.build_plan(
        code="600002", name="算力核心", ref_close=20.8,
        primary_horizon="mid", is_bottleneck=True, expectation_gap="趋势超预期加速",
        resonance=res_conf, regime=bull_regime,
    )
    # 600000 * 1% / 8% * 1.15 = 86250 <= 90000(15%上限)
    assert plan_conf is not None
    assert plan_conf.target_amount == 86250.0
    assert plan_conf.disable_time_stop is True
    assert plan_conf.trailing_stop_pct == 11.2

    print("ALL STAGE 3 TESTS PASSED!")
    print("Trial plan:", plan_trial)
    print("Confirmed bull plan:", plan_conf)


if __name__ == "__main__":
    test_stage3()
