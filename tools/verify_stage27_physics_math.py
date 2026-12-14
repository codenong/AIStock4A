import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import STANDARD_SUB_SECTORS
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.hourly_event_timeline import HourlyEventTimelineTracker, TIERED_WATCH_EVENTS


class _PhysicsMockLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        return json.dumps({
            "theme": "power_grid",
            "event_summary": "可控核聚变净能量增益工程节点取得新突破，属于改变全球能源版图的长期技术事件，市场不可能一次充分定价。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "供给端冲击",
            "chain_impacts": [{
                "stage": "上游资源与核心设备",
                "sub_sector": "可控核聚变与高温超导",
                "direction": "利多",
                "mechanism": "强磁场托卡马克工程进度超预期带动高温超导带材与真空室核心设备资本开支",
                "is_bottleneck": True,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "中"
            }],
            "falsification_signals": ["实验装置工程验证延期或材料稳定性未达标"],
            "key_catalysts_ahead": ["商业示范堆关键部件招标节点"]
        }, ensure_ascii=False)


def test_applied_physics_math_watch():
    assert "可控核聚变与高温超导" in STANDARD_SUB_SECTORS
    assert "量子计算与前沿算力架构" in STANDARD_SUB_SECTORS
    tiers = {e.event_id: e.horizon_tier for e in TIERED_WATCH_EVENTS}
    assert tiers["applied_physics_math_breakthrough"] == "long"

    with tempfile.TemporaryDirectory() as tmp:
        tracker = HourlyEventTimelineTracker(Path(tmp) / "event_timeline.json")
        calls = []

        def _batch_search(q, **kwargs):
            calls.append(kwargs.get("override_domains"))
            return [
                "[https://science.org/fusion1] Breakthrough in nuclear fusion tokamak magnet with high-temperature superconductor",
            ]

        res = tracker.run_hourly_cycle(llm_client=_PhysicsMockLLM(), search_fn=_batch_search)
        assert res["checked"] == 9
        assert len(calls) == 1
        assert "science.org" in calls[0]
        assert res["new_news_events"] == 1
        assert res["analyzed_events"] == 1


if __name__ == "__main__":
    test_applied_physics_math_watch()
    print("ALL STAGE 27 APPLIED PHYSICS & MATH WATCH TESTS PASSED!")
