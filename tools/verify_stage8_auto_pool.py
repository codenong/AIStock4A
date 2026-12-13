"""
Stage 8 离线验证脚本：
验证自动选入（无需手工 universe.json）、自动剔除（无持仓剔除 vs 有持仓强制保留），
以及按 short/mid/long 背景与 WAITING_TRIGGER 重点关注的分级列表生成。
"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import parse_and_validate_chain_output
from engines.auto_universe import (
    AutoPoolManager,
    FocusStatus,
    SectorMemberMeta,
    build_auto_universe_from_sectors,
)
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import PositionState


def test_stage8_auto_pool():
    # 1. 自动从板块成分股 + klines 构建候选池（零手工 universe.json）
    sector_members = [
        SectorMemberMeta(code="600001", name="出海变压器", sub_sectors=["特高压与电网变压器"], theme_revenue_ratio=0.75, overseas_revenue_ratio=0.4),
        SectorMemberMeta(code="600002", name="旧周期油服", sub_sectors=["油气开采与油服"], theme_revenue_ratio=0.80),
        SectorMemberMeta(code="600003", name="微盘杂毛", sub_sectors=["特高压与电网变压器"], theme_revenue_ratio=0.60),
    ]
    klines = {
        "600001": [["2026-12-11", 20.0, 20.0, 20.5, 19.8, 5000000] for _ in range(20)],  # 均成交额 1亿 > 5000万
        "600002": [["2026-12-11", 10.0, 10.0, 10.2, 9.9, 8000000] for _ in range(20)],   # 均成交额 8000万
        "600003": [["2026-12-11", 5.0, 5.0, 5.1, 4.9, 20000] for _ in range(20)],       # 均成交额 100万 -> 自动过滤
    }
    universe = build_auto_universe_from_sectors(sector_members, klines)
    assert len(universe) == 3

    # Day 1: 两个主线都有效（600001 归 mid 重点等待催化，600002 归 short）
    analysis_power = parse_and_validate_chain_output(
        json.dumps(
            {
                "theme": "power_grid",
                "event_summary": "北美数据中心扩建拉动海外电网变压器需求。",
                "expectation_gap": "趋势超预期加速",
                "impact_source": "需求端扩张",
                "chain_impacts": [
                    {
                        "stage": "上游资源与核心设备",
                        "sub_sector": "特高压与电网变压器",
                        "direction": "利多",
                        "mechanism": "出海订单饱满",
                        "is_bottleneck": True,
                        "primary_horizon": "mid",
                        "drive_type": "涨价订单",
                        "confidence": "高",
                    }
                ],
                "falsification_signals": ["云厂商削减资本开支"],
                "key_catalysts_ahead": ["下周北美电网招标落地"],
            },
            ensure_ascii=False,
        )
    )
    analysis_oil = parse_and_validate_chain_output(
        json.dumps(
            {
                "theme": "energy_oil",
                "event_summary": "中东地缘摩擦引发原油短期脉冲。",
                "expectation_gap": "新变量首次出现",
                "impact_source": "风险溢价重估",
                "chain_impacts": [
                    {
                        "stage": "上游资源与核心设备",
                        "sub_sector": "油气开采与油服",
                        "direction": "利多",
                        "mechanism": "油价风险溢价抬升",
                        "is_bottleneck": False,
                        "primary_horizon": "short",
                        "drive_type": "情绪溢价",
                        "confidence": "中",
                    }
                ],
                "falsification_signals": ["迅速达成停火协议"],
                "key_catalysts_ahead": [],
            },
            ensure_ascii=False,
        )
    )

    mgr = AutoPoolManager()
    snaps = {
        "600001": DomesticStockSnapshot(
            code="600001", name="出海变压器", date="2026-12-11",
            weinstein_stage=1, prev_close=20.0, open=20.0, high=20.2, low=19.9, close=20.1,
            volume=550000, avg_volume_20d=500000,
        ),
        "600002": DomesticStockSnapshot(
            code="600002", name="旧周期油服", date="2026-12-11",
            weinstein_stage=3, prev_close=10.0, open=10.0, high=10.1, low=9.9, close=10.0,
            volume=800000, avg_volume_20d=800000,
        ),
    }

    pool_d1 = mgr.refresh_pool(
        date="2026-12-11",
        previous_entries=[],
        positions=[],
        universe=universe,
        chain_analyses=[analysis_power, analysis_oil],
        domestic_snapshots=snaps,
    )
    # 600003 被微盘过滤，600001 进入重点关注等待触发，600002(stage3且无催化)进 short 常规列表
    assert len(pool_d1.focus_waiting) == 1 and pool_d1.focus_waiting[0].code == "600001"
    assert pool_d1.focus_waiting[0].horizon_tier == "mid"
    assert len(pool_d1.watchlist_by_horizon["short"]) == 1 and pool_d1.watchlist_by_horizon["short"][0].code == "600002"

    # Day 2: 假设油服逻辑失效被移出 chain_analyses，但假设我们持有 600002，此时 600002 必须被持仓保护保留！
    # 同时假设另有一只旧无持仓标的 600999 在 previous_entries 里 -> 必须被自动剔除
    prev_entries = mgr.load_previous_entries_from_snapshot = []
    from engines.auto_universe import PoolEntry
    old_entries = pool_d1.focus_waiting + pool_d1.watchlist_by_horizon["short"] + [
        PoolEntry(
            code="600999", name="已失效无持仓股", horizon_tier="short",
            focus_status=FocusStatus.WATCHLIST.value, has_position=False,
            removal_blocked_by_position=False, theme="energy_oil", sub_sector="油气开采与油服",
            background_summary="旧背景", current_info="旧信息", weinstein_stage=4,
            weinstein_stage_label="第4阶段", is_bottleneck=False, purity_score=50.0,
        )
    ]
    pos_600002 = PositionState(
        code="600002", name="旧周期油服", buy_date="2026-12-11", qty=5000,
        raw_fill_price=10.0, effective_cost=10.02, buy_fee=12.5,
        primary_horizon="short", effective_stop_loss_pct=6.0, trailing_stop_pct=6.0,
        disable_time_stop=False, time_stop_days=3, time_stop_min_gain_pct=2.0,
        holding_days=1, peak_rate_pct=1.2,
    )

    pool_d2 = mgr.refresh_pool(
        date="2026-12-12",
        previous_entries=old_entries,
        positions=[pos_600002],
        universe=universe,
        chain_analyses=[analysis_power],  # 只剩电力，油服已失效
        domestic_snapshots=snaps,
    )
    assert "600999" in pool_d2.auto_removed_codes
    assert "600002" not in pool_d2.auto_removed_codes
    assert len(pool_d2.held_protected) == 1
    assert pool_d2.held_protected[0].code == "600002"
    assert pool_d2.held_protected[0].removal_blocked_by_position is True

    with tempfile.TemporaryDirectory() as tmp:
        out_p = Path(tmp) / "auto_pool.json"
        mgr.save_snapshot(pool_d2, out_p)
        loaded = mgr.load_previous_entries(out_p)
        assert len(loaded) == 2

    print("ALL STAGE 8 AUTO-POOL & TIER TESTS PASSED!")


if __name__ == "__main__":
    test_stage8_auto_pool()
