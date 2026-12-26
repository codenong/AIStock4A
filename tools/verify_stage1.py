"""
Stage 1 离线端到端验证测试：
模拟两条典型全球线索（中东政局变动 + 海外AI算力电力瓶颈），
验证：风向标异动监测 -> AI Prompt生成与契约校验 -> 战略白名单纯度过滤。
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chain_contract import (
    build_chain_prompt,
    parse_and_validate_chain_output,
)
from chain_mapper import (
    ChainWhitelistMapper,
    StockProfile,
    WhitelistFilterConfig,
)
from global_signals import (
    DailyBar,
    GlobalTheme,
    SignalAnomalyDetector,
)


class MockQuoteProvider:
    def __init__(self, bars_by_symbol):
        self.bars_by_symbol = bars_by_symbol

    def fetch_recent_bars(self, symbol: str, lookback: int = 25):
        return self.bars_by_symbol.get(symbol, [])


def make_stable_bars(base_price: float, count: int = 20, vol: float = 1000.0):
    return [
        DailyBar(
            date=f"2026-11-{i+1:02d}",
            open=base_price,
            high=base_price * 1.005,
            low=base_price * 0.995,
            close=base_price,
            volume=vol,
        )
        for i in range(count)
    ]


def test_stage1_pipeline():
    # 1. 构造行情数据：USD/ILS 汇率大幅波动 + XLU 电力ETF放量上涨
    usd_ils_bars = make_stable_bars(3.70, 20, vol=0.0)
    usd_ils_bars.append(
        DailyBar(date="2026-12-12", open=3.70, high=3.78, low=3.69, close=3.77, volume=0.0)  # +1.89%
    )

    xlu_bars = make_stable_bars(75.0, 20, vol=10_000_000)
    xlu_bars.append(
        DailyBar(date="2026-12-12", open=75.2, high=77.8, low=75.1, close=77.5, volume=24_000_000)  # +3.33%, 2.4x vol
    )

    provider = MockQuoteProvider({"USDILS=X": usd_ils_bars, "XLU": xlu_bars})
    detector = SignalAnomalyDetector()
    events = detector.scan_all(provider)

    assert len(events) == 2, f"Expected 2 trigger events, got {len(events)}"
    xlu_evt = next(e for e in events if e.symbol == "XLU")
    assert xlu_evt.theme == GlobalTheme.POWER_GRID
    assert xlu_evt.direction == "UP"

    # 2. 验证 Prompt 构建与 AI 输出 Pydantic 契约校验（模拟 LLM 返回）
    prompt = build_chain_prompt(
        xlu_evt,
        news_snippets=["北美云厂商再度上调数据中心供电设备采购指引，大型变压器交付周期延长至140周。"],
    )
    assert "XLU" in prompt and "特高压与电网变压器" in prompt

    mock_llm_json = json.dumps(
        {
            "theme": "power_grid",
            "event_summary": "北美数据中心用电需求推动电力ETF放量突破，变压器交付周期进一步拉长。",
            "expectation_gap": "趋势超预期加速",
            "impact_source": "需求端扩张",
            "chain_impacts": [
                {
                    "stage": "上游资源与核心设备",
                    "sub_sector": "特高压与电网变压器",
                    "direction": "利多",
                    "mechanism": "海外电网扩容叠加交付紧缺，具备出海资质的变压器企业订单与毛利双升",
                    "is_bottleneck": True,
                    "primary_horizon": "mid",
                    "drive_type": "涨价订单",
                    "confidence": "高",
                },
                {
                    "stage": "替代品与受损方",
                    "sub_sector": "下游化工与航空",
                    "direction": "利空",
                    "mechanism": "工业电价中枢抬升增加高耗能环节成本",
                    "is_bottleneck": False,
                    "primary_horizon": "mid",
                    "drive_type": "涨价订单",
                    "confidence": "中",
                },
            ],
            "falsification_signals": ["海外云厂商下调年度 Capex 指引", "美国能源部放缓数据中心并网审批"],
            "key_catalysts_ahead": ["下月北美云厂商季度财报 Capex 指引"],
        },
        ensure_ascii=False,
    )
    analysis = parse_and_validate_chain_output(mock_llm_json)
    assert analysis.chain_impacts[0].is_bottleneck is True

    # 3. 验证战略白名单映射与纯度/ST/流动性过滤
    universe = [
        StockProfile(
            code="600001", name="真出海变压器龙头", sub_sectors=["特高压与电网变压器"],
            avg_turnover_20d_wan=85000, theme_revenue_ratio=0.72, overseas_revenue_ratio=0.45,
        ),
        StockProfile(
            code="600002", name="蹭概念小盘股", sub_sectors=["特高压与电网变压器"],
            avg_turnover_20d_wan=12000, theme_revenue_ratio=0.08, overseas_revenue_ratio=0.0,  # 纯度不足
        ),
        StockProfile(
            code="600003", name="*ST电力退市风险", sub_sectors=["特高压与电网变压器"],
            is_st=True, avg_turnover_20d_wan=9000, theme_revenue_ratio=0.60,
        ),
        StockProfile(
            code="600004", name="低流动性微盘", sub_sectors=["特高压与电网变压器"],
            avg_turnover_20d_wan=1500, theme_revenue_ratio=0.80,
        ),
        StockProfile(
            code="600005", name="受损高耗能化工", sub_sectors=["下游化工与航空"],
            avg_turnover_20d_wan=30000, theme_revenue_ratio=0.90,  # 属于利空环节，应被过滤
        ),
    ]

    mapper = ChainWhitelistMapper(universe, WhitelistFilterConfig(min_avg_turnover_wan=5000, min_theme_purity=0.30))
    whitelist = mapper.build_whitelist(analysis)

    assert len(whitelist) == 1
    assert whitelist[0].code == "600001"
    assert whitelist[0].primary_horizon == "mid"
    assert whitelist[0].is_bottleneck is True

    print("ALL STAGE 1 TESTS PASSED! Generated whitelist item:", whitelist[0])


if __name__ == "__main__":
    test_stage1_pipeline()