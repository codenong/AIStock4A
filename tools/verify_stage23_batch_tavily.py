import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.hourly_event_timeline import HourlyEventTimelineTracker


class _BatchMockLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        return json.dumps({
            "theme": "geopolitics",
            "event_summary": "单次合并巡检命中最新美联储与局部冲突新闻，结合历史时间线重估预期。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "风险溢价重估",
            "chain_impacts": [{
                "stage": "上游资源与核心设备",
                "sub_sector": "黄金与贵金属",
                "direction": "利多",
                "mechanism": "降息预期升温与地缘冲突共振支撑黄金避险需求",
                "is_bottleneck": False,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "中"
            }],
            "falsification_signals": ["通胀大幅反弹导致美联储重启加息"],
            "key_catalysts_ahead": ["下一次FOMC议息会议"]
        }, ensure_ascii=False)


def test_single_batch_search_for_all_6_events():
    with tempfile.TemporaryDirectory() as tmp:
        tracker = HourlyEventTimelineTracker(Path(tmp) / "event_timeline.json")
        llm = _BatchMockLLM()
        search_calls = []

        def _batch_search(query, **kwargs):
            search_calls.append(query)
            return [
                "[https://reuters.com/fed1] Federal Reserve FOMC signals rate cut path",
                "[https://reuters.com/war1] Strait of Hormuz military escalation raises war risk",
            ]

        res = tracker.run_hourly_cycle(llm_client=llm, search_fn=_batch_search, debug=True)
        # 核心断言：检查了全部 6 个观察项，但只调用了 1 次 Tavily 搜索！
        assert res["checked"] == 6
        assert len(search_calls) == 1
        assert res["new_news_events"] == 2
        assert res["analyzed_events"] == 2


if __name__ == "__main__":
    test_single_batch_search_for_all_6_events()
    print("ALL STAGE 23 SINGLE-BATCH TAVILY TESTS PASSED!")
