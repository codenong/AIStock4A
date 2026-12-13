"""
Stage 4 离线端到端验证脚本：
验证一字涨停买不进、高开/低开偏离废单、真实含费成本重算、T+1 锁仓、
盘中条件单止损、一字跌停卖不出顺延、时间止损与高开重检。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from engines.execution_engine import (
    MarketBar,
    OrderStatus,
    T1ExecutionEngine,
)
from engines.position_planner import TradePlan


def make_plan(code="600001", ref_close=10.0, target_amount=50000.0) -> TradePlan:
    return TradePlan(
        code=code,
        name="测试标的",
        signal_date="2026-12-10",
        signal_tier="CONFIRMED",
        primary_horizon="mid",
        ref_close=ref_close,
        target_amount=target_amount,
        effective_stop_loss_pct=8.0,
        trailing_stop_pct=8.0,
        disable_time_stop=False,
        time_stop_days=3,
        time_stop_min_gain_pct=2.0,
        max_buy_gap_pct=2.5,
        min_buy_gap_pct=-2.5,
    )


def test_stage4():
    engine = T1ExecutionEngine()
    plan = make_plan()

    # 1. 一字涨停买不进
    limit_up_bar = MarketBar(
        code="600001", date="2026-12-11", prev_close=10.0,
        open=11.0, high=11.0, low=11.0, close=11.0, volume=10000,
    )
    pos, rep = engine.execute_buy_plan(plan, limit_up_bar)
    assert pos is None and rep.status == OrderStatus.CANCELLED_LIMIT_UP

    # 2. 大幅高开 (+4%) 放弃追高
    high_gap_bar = MarketBar(
        code="600001", date="2026-12-11", prev_close=10.0,
        open=10.40, high=10.60, low=10.20, close=10.50, volume=50000,
    )
    pos, rep = engine.execute_buy_plan(plan, high_gap_bar)
    assert pos is None and rep.status == OrderStatus.CANCELLED_GAP_TOO_HIGH

    # 3. 正常开盘买入 + T+1 当日锁仓 + 盘中条件单止损
    normal_buy_bar = MarketBar(
        code="600001", date="2026-12-11", prev_close=10.0,
        open=10.10, high=10.30, low=10.00, close=10.20, volume=50000,
    )
    pos, rep = engine.execute_buy_plan(plan, normal_buy_bar)
    assert pos is not None and rep.status == OrderStatus.FILLED
    assert pos.effective_cost > pos.raw_fill_price  # 含滑点与买入手续费

    # 当日不可卖
    pos_t1, rep_t1 = engine.evaluate_position_day(pos, normal_buy_bar)
    assert pos_t1 is not None and rep_t1.status == OrderStatus.HOLD_T1_LOCKED

    # T+2 盘中跌破基于 effective_cost 的 8% 止损价 -> 条件单成交
    stop_trigger_bar = MarketBar(
        code="600001", date="2026-12-14", prev_close=10.20,
        open=10.00, high=10.05, low=9.20, close=9.40, volume=60000,
    )
    pos_after, rep_stop = engine.evaluate_position_day(pos_t1, stop_trigger_bar)
    assert pos_after is None and rep_stop.status == OrderStatus.FILLED
    assert rep_stop.net_pnl is not None and rep_stop.net_pnl < 0

    # 4. 一字跌停卖不出顺延，次日开板卖出
    pos2, _ = engine.execute_buy_plan(plan, normal_buy_bar)
    assert pos2 is not None
    limit_down_bar = MarketBar(
        code="600001", date="2026-12-14", prev_close=10.20,
        open=9.18, high=9.18, low=9.18, close=9.18, volume=5000,
    )
    pos2_ld, rep_ld = engine.evaluate_position_day(pos2, limit_down_bar)
    assert pos2_ld is not None and rep_ld.status == OrderStatus.HELD_LIMIT_DOWN_LOCKED

    open_board_bar = MarketBar(
        code="600001", date="2026-12-15", prev_close=9.18,
        open=8.80, high=9.00, low=8.60, close=8.85, volume=120000,
    )
    pos2_final, rep_final = engine.evaluate_position_day(pos2_ld, open_board_bar)
    assert pos2_final is None and rep_final.status == OrderStatus.FILLED
    assert rep_final.fill_price <= 8.80

    # 5. 时间止损挂单 + 次日高开重检撤销
    pos3, _ = engine.execute_buy_plan(plan, normal_buy_bar)
    assert pos3 is not None
    for d in ("2026-12-14", "2026-12-15", "2026-12-16"):
        flat_bar = MarketBar(
            code="600001", date=d, prev_close=10.10,
            open=10.10, high=10.20, low=10.00, close=10.12, volume=30000,
        )
        pos3, rep_flat = engine.evaluate_position_day(pos3, flat_bar)
        assert pos3 is not None
    assert rep_flat.status == OrderStatus.PENDING_NEXT_OPEN_SELL

    recover_bar = MarketBar(
        code="600001", date="2026-12-17", prev_close=10.12,
        open=10.45, high=10.60, low=10.35, close=10.55, volume=80000,
    )
    pos3_rec, rep_rec = engine.evaluate_position_day(pos3, recover_bar)
    assert pos3_rec is not None and pos3_rec.pending_sell_reason is None
    assert rep_rec.status == OrderStatus.HOLD

    print("ALL STAGE 4 TESTS PASSED!")
    print("Stop loss report:", rep_stop)
    print("Limit-down next-day exit report:", rep_final)


if __name__ == "__main__":
    test_stage4()
