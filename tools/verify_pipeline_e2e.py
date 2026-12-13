"""
全链路端到端离线联调测试 (Day 1 -> Day 2 -> Day 3)：
验证 Stage 1 ~ Stage 4 通过 topdown_pipeline 完整跑通，且 JSON 状态文件正确持久化。
"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import parse_and_validate_chain_output
from contracts.domestic_sentiment import DomesticSentimentAudit
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import MarketBar, OrderStatus
from engines.regime_gate import MarketBreadthSnapshot
from jobs import topdown_daily


def test_e2e_three_days():
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "topdown"
        universe = [
            StockProfile(
                code="600001",
                name="出海电网龙头",
                sub_sectors=["特高压与电网变压器"],
                avg_turnover_20d_wan=85000,
                theme_revenue_ratio=0.72,
                overseas_revenue_ratio=0.45,
            )
        ]

        chain_json = json.dumps(
            {
                "theme": "power_grid",
                "event_summary": "北美电力ETF放量突破，变压器交付周期拉长至140周。",
                "expectation_gap": "趋势超预期加速",
                "impact_source": "需求端扩张",
                "chain_impacts": [
                    {
                        "stage": "上游资源与核心设备",
                        "sub_sector": "特高压与电网变压器",
                        "direction": "利多",
                        "mechanism": "海外电网扩容推动出海龙头订单与毛利双升",
                        "is_bottleneck": True,
                        "primary_horizon": "mid",
                        "drive_type": "涨价订单",
                        "confidence": "高",
                    }
                ],
                "falsification_signals": ["海外云厂商下调 Capex"],
                "key_catalysts_ahead": ["下月云厂商财报"],
            },
            ensure_ascii=False,
        )
        analysis = parse_and_validate_chain_output(chain_json)

        normal_breadth_d1 = MarketBreadthSnapshot(
            date="2026-12-10", up_count=2600, down_count=2200, flat_count=200,
            limit_up_count=55, limit_down_count=6, prev_limit_up_avg_ret=1.0,
            total_turnover_yi=12500, avg_turnover_20d_yi=12000, index_return_pct=0.4,
        )
        audits_ok = [
            DomesticSentimentAudit(
                theme="power_grid", rumor_density="升温", consensus_tone="偏多",
                sector_high_stagnation=False, regulatory_cooling=False,
            )
        ]

        # Day 1: 盘后生成战略白名单 + 国内盘口确认 + 生成 T+1 买入预案
        snap_d1 = DomesticStockSnapshot(
            code="600001", name="出海电网龙头", date="2026-12-10",
            weinstein_stage=2, prev_close=20.0, open=20.1, high=20.8, low=20.0, close=20.7,
            volume=22000, avg_volume_20d=10000, intraday_vwap=20.5,
        )
        sum_d1 = topdown_daily.run(
            date="2026-12-10",
            data_dir=data_dir,
            breadth=normal_breadth_d1,
            bars_by_code={},
            domestic_snapshots={"600001": snap_d1},
            domestic_audits=audits_ok,
            universe=universe,
            chain_analyses=[analysis],
        )
        assert sum_d1.whitelist_count == 1
        assert sum_d1.next_day_plans_created == 1
        assert sum_d1.active_positions_count == 0

        # Day 2: T+1 开盘撮合成交（开盘微幅高开 +0.97%，在 ±2.5% 偏离容忍内）
        normal_breadth_d2 = MarketBreadthSnapshot(
            date="2026-12-11", up_count=2500, down_count=2300, flat_count=200,
            limit_up_count=50, limit_down_count=8, prev_limit_up_avg_ret=0.8,
            total_turnover_yi=12200, avg_turnover_20d_yi=12000, index_return_pct=0.2,
        )
        bar_d2 = MarketBar(
            code="600001", date="2026-12-11", prev_close=20.7,
            open=20.9, high=21.2, low=20.7, close=21.0, volume=18000,
        )
        sum_d2 = topdown_daily.run(
            date="2026-12-11",
            data_dir=data_dir,
            breadth=normal_breadth_d2,
            bars_by_code={"600001": bar_d2},
            domestic_snapshots={},
            domestic_audits=audits_ok,
            universe=universe,
            chain_analyses=[analysis],
        )
        assert sum_d2.buys_filled == 1
        assert sum_d2.active_positions_count == 1

        # Day 3: 盘中破位触发基于真实成本的 8% 硬止损 -> 条件单成交并记录净盈亏
        bar_d3 = MarketBar(
            code="600001", date="2026-12-14", prev_close=21.0,
            open=20.5, high=20.6, low=18.8, close=19.0, volume=35000,
        )
        sum_d3 = topdown_daily.run(
            date="2026-12-14",
            data_dir=data_dir,
            breadth=normal_breadth_d2,
            bars_by_code={"600001": bar_d3},
            domestic_snapshots={},
            domestic_audits=audits_ok,
            universe=universe,
            chain_analyses=[analysis],
        )
        assert sum_d3.sells_filled == 1
        assert sum_d3.active_positions_count == 0
        ledger = json.loads((data_dir / "trade_ledger.json").read_text(encoding="utf-8"))
        assert len(ledger) == 2  # 1 买 + 1 卖
        assert ledger[1]["action"] == "SELL" and ledger[1]["net_pnl"] < 0

        print("ALL E2E 3-DAY PIPELINE TESTS PASSED!")
        print("Day 1:", sum_d1)
        print("Day 2:", sum_d2)
        print("Day 3:", sum_d3)


if __name__ == "__main__":
    test_e2e_three_days()
