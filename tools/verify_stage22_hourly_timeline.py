import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.hourly_event_timeline import HourlyEventTimelineTracker, TIERED_WATCH_EVENTS


class _TimelineMockLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"
        self.prompts = []

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        self.prompts.append(user_prompt)
        return json.dumps({
            "theme": "geopolitics",
            "event_summary": "结合历史旧闻与最新选情进展，政治格局变化将影响中期关税与能源政策，市场尚未充分定价。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "风险溢价重估",
            "chain_impacts": [{
                "stage": "上游资源与核心设备",
                "sub_sector": "油气开采与油服",
                "direction": "利多",
                "mechanism": "传统能源政策预期强化支撑油气资本开支预期",
                "is_bottleneck": False,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "中"
            }],
            "falsification_signals": ["选情逆转或政策转向新能源补贴"],
            "key_catalysts_ahead": ["正式大选投票与国会席位确认"]
        }, ensure_ascii=False)


def test_tiered_events_and_hourly_timeline_dedup():
    tiers = {e.event_id: e.horizon_tier for e in TIERED_WATCH_EVENTS}
    assert tiers["us_presidential_election"] == "long"
    assert tiers["congress_parliament_election"] == "long"
    assert tiers["foreign_leader_election"] == "long"
    assert tiers["regional_war_outbreak"] == "long"
    assert tiers["fed_rate_expectations"] == "short"
    assert tiers["us_nonfarm_payrolls"] == "short"

    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "event_timeline.json"
        tracker = HourlyEventTimelineTracker(store)
        llm = _TimelineMockLLM()

        # 第 1 小时：发现 1 条旧闻
        def _search_hour1(q, **kwargs):
            return ["[https://reuters.com/1] Initial presidential election poll shows tight race"]

        r1 = tracker.run_hourly_cycle(llm_client=llm, search_fn=_search_hour1, max_events_per_run=1)
        assert r1["new_news_events"] == 1 and r1["analyzed_events"] == 1

        # 第 2 小时：返回完全相同的新闻 -> 必须去重并跳过 LLM（不浪费 Token）
        r2 = tracker.run_hourly_cycle(llm_client=llm, search_fn=_search_hour1, max_events_per_run=1)
        assert r2["new_news_events"] == 0 and r2["analyzed_events"] == 0
        assert len(llm.prompts) == 1

        # 第 3 小时：出现刚发生的新闻 -> 把[历史旧闻]和[最新发生]按时间线一起喂给 LLM
        def _search_hour3(q, **kwargs):
            return [
                "[https://reuters.com/1] Initial presidential election poll shows tight race",
                "[https://reuters.com/2] Breaking: Presidential election swing state shift changes policy outlook",
            ]

        r3 = tracker.run_hourly_cycle(llm_client=llm, search_fn=_search_hour3, max_events_per_run=1)
        assert r3["new_news_events"] == 1 and r3["analyzed_events"] == 1
        assert len(llm.prompts) == 2
        assert "[历史旧闻]" in llm.prompts[1] and "[最新发生]" in llm.prompts[1]


if __name__ == "__main__":
    test_tiered_events_and_hourly_timeline_dedup()
    print("ALL STAGE 22 TIERED EVENTS & HOURLY TIMELINE TESTS PASSED!")
