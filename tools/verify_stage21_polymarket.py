import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import CHAIN_SYSTEM_PROMPT, STANDARD_SUB_SECTORS, parse_and_validate_chain_output
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.polymarket_radar import PolymarketWorldRadar, parse_polymarket_events


class _FakeScenarioLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        return json.dumps({
            "theme": "energy_oil",
            "event_summary": "美伊冲突升级概率升至62%，属于改变全球能源运输与风险溢价的长期结构性事件，市场不可能一次充分定价。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "供给端冲击",
            "chain_impacts": [{
                "stage": "中游制造与研发",
                "sub_sector": "船舶制造与海工",
                "direction": "利多",
                "mechanism": "船台产能出清叠加老船替换与绕行拉长运距需求，新船订单周期延续",
                "is_bottleneck": True,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "高"
            }],
            "cyclical_assessments": [{
                "sub_sector": "船舶制造与海工",
                "supply_cycle_stage": "深度出清",
                "demand_saturation": "需求匮乏/刚性回补",
                "cyclical_verdict": "船坞产能长期出清且更新需求刚性，具备跨年度景气弹性"
            }],
            "falsification_signals": ["中东达成全面停火协议且红海航线立即恢复"],
            "key_catalysts_ahead": ["霍尔木兹海峡航运保费与船期数据"]
        }, ensure_ascii=False)


def test_polymarket_filter_and_cyclical_schema():
    assert "船舶制造与海工" in STANDARD_SUB_SECTORS
    assert "畜禽养殖与生猪" in STANDARD_SUB_SECTORS
    assert "扩产拥挤" in CHAIN_SYSTEM_PROMPT

    raw_events = [
        {"id": "1", "title": "Will NBA Lakers win tonight?", "slug": "nba", "volume24hr": 900000, "volume": 2000000, "markets": [{"outcomePrices": "[0.5, 0.5]"}]},
        {"id": "2", "title": "US-Iran military conflict before July?", "slug": "us-iran-conflict", "volume24hr": 450000, "volume": 3000000, "endDate": "2027-07-01T00:00:00Z", "markets": [{"outcomePrices": "[0.62, 0.38]"}]},
    ]
    filtered = parse_polymarket_events(raw_events)
    assert len(filtered) == 1 and filtered[0].event_id == "2" and filtered[0].yes_probability == 0.62

    radar = PolymarketWorldRadar()
    plans = radar.build_scenario_plans(date="2026-12-11", llm_client=_FakeScenarioLLM(), events=filtered)
    assert len(plans) == 1
    assert plans[0]["analysis"]["source_type"] == "polymarket_scenario"
    assert plans[0]["analysis"]["cyclical_assessments"][0]["supply_cycle_stage"] == "深度出清"


if __name__ == "__main__":
    test_polymarket_filter_and_cyclical_schema()
    print("ALL STAGE 21 POLYMARKET & CYCLICAL LOGIC TESTS PASSED!")
