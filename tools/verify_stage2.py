"""
Stage 2 离线验证脚本：
测试 A 股“疯狗市”状态总闸门（杀跌熔断 / 狂热锁仓 / 常态）与国内舆情防迷魂药过滤。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.domestic_sentiment import (
    DomesticSentimentAudit,
    build_domestic_audit_prompt,
    combine_regime_and_sentiment,
)
from engines.regime_gate import (
    MarketBreadthSnapshot,
    MarketRegime,
    RegimeGateEngine,
)


def test_stage2():
    gate = RegimeGateEngine()

    # 1. 发疯杀跌场景：跌停 45 家、上涨占比 12%
    crash_snap = MarketBreadthSnapshot(
        date="2026-12-12",
        up_count=600,
        down_count=4300,
        flat_count=100,
        limit_up_count=15,
        limit_down_count=45,
        prev_limit_up_avg_ret=-4.2,
        total_turnover_yi=9500,
        avg_turnover_20d_yi=12000,
        index_return_pct=-2.6,
    )
    crash_dec = gate.evaluate(crash_snap)
    assert crash_dec.regime == MarketRegime.CRASH_FRENZY
    assert crash_dec.allow_new_buy is False
    assert crash_dec.stop_loss_factor < 1.0

    # 2. 发疯上涨场景：放量 1.4x、上涨占比 78%、涨停 110 家、昨日涨停高溢价
    bull_snap = MarketBreadthSnapshot(
        date="2026-12-12",
        up_count=3900,
        down_count=1000,
        flat_count=100,
        limit_up_count=110,
        limit_down_count=3,
        prev_limit_up_avg_ret=3.1,
        total_turnover_yi=18200,
        avg_turnover_20d_yi=13000,
        index_return_pct=2.4,
    )
    bull_dec = gate.evaluate(bull_snap)
    assert bull_dec.regime == MarketRegime.BULL_FRENZY
    assert bull_dec.allow_new_buy is True
    assert bull_dec.disable_time_stop is True
    assert bull_dec.trailing_stop_factor > 1.0

    # 3. 常态震荡 + 国内舆情防迷魂药测试
    normal_snap = MarketBreadthSnapshot(
        date="2026-12-12",
        up_count=2600,
        down_count=2200,
        flat_count=200,
        limit_up_count=48,
        limit_down_count=8,
        prev_limit_up_avg_ret=0.8,
        total_turnover_yi=12500,
        avg_turnover_20d_yi=12000,
        index_return_pct=0.35,
    )
    normal_dec = gate.evaluate(normal_snap)
    assert normal_dec.regime == MarketRegime.NORMAL

    audits = [
        DomesticSentimentAudit(
            theme="ai_race",
            rumor_density="全网刷屏",
            consensus_tone="一致狂热看多",
            sector_high_stagnation=True,
            regulatory_cooling=False,
            overheat_evidence=["周末自媒体小作文刷屏，板块高位放巨量收长上影"],
        ),
        DomesticSentimentAudit(
            theme="power_grid",
            rumor_density="升温",
            consensus_tone="偏多",
            sector_high_stagnation=False,
            regulatory_cooling=False,
        ),
        DomesticSentimentAudit(
            theme="biopharma_gene",
            rumor_density="稀疏",
            consensus_tone="分歧较大",
            sector_high_stagnation=False,
            regulatory_cooling=True,
            cooling_evidence=["龙头公司发布严重异动停牌核查公告"],
        ),
    ]

    prompt = build_domestic_audit_prompt("ai_race", ["某大模型突破刷屏"], ["传某厂拿下千亿算力单"], True)
    assert "ai_race" in prompt and "小作文" in prompt

    gate_map = combine_regime_and_sentiment(normal_dec, audits)
    assert gate_map["ai_race"].allow_new_buy is False
    assert gate_map["ai_race"].tighten_trailing_stop is True
    assert gate_map["power_grid"].allow_new_buy is True
    assert gate_map["biopharma_gene"].allow_new_buy is False

    print("ALL STAGE 2 TESTS PASSED!")
    print("Crash decision:", crash_dec)
    print("Bull decision:", bull_dec)
    print("Theme gates:", gate_map)


if __name__ == "__main__":
    test_stage2()
