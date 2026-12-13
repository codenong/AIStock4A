import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import (
    CHAIN_SYSTEM_PROMPT,
    ChainAnalysisOutput,
    ImpactHorizon,
    parse_and_validate_chain_output,
)


def test_topdown_horizon_and_gap():
    assert "不可能充分定价" in CHAIN_SYSTEM_PROMPT
    assert "由大到小" in CHAIN_SYSTEM_PROMPT
    assert "马杜罗" in CHAIN_SYSTEM_PROMPT

    sample = {
        "theme": "ai_race",
        "event_summary": "基础大模型与算力基础设施资本开支继续上修，属于重塑全球生产力的长期技术浪潮，市场短期不可能一次充分定价。",
        "expectation_gap": "结构性重估(难以一次充分定价)",
        "impact_source": "需求端扩张",
        "chain_impacts": [
            {
                "stage": "中游制造与研发",
                "sub_sector": "光模块与CPO",
                "direction": "利多",
                "mechanism": "生产力范式跃迁带来持续数年的算力互联带宽升级需求，而非一次性情绪脉冲",
                "is_bottleneck": True,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "高",
            }
        ],
        "falsification_signals": ["全球头部云厂商连续两个季度大幅下调AI资本开支指引"],
        "key_catalysts_ahead": ["下一代算力芯片发布与季度资本开支披露"],
    }
    parsed = parse_and_validate_chain_output(json.dumps(sample, ensure_ascii=False))
    assert parsed.expectation_gap == "结构性重估(难以一次充分定价)"
    assert parsed.chain_impacts[0].primary_horizon == ImpactHorizon.LONG


if __name__ == "__main__":
    test_topdown_horizon_and_gap()
    print("ALL STAGE 20 TOPDOWN HORIZON & PROMPT TESTS PASSED!")
