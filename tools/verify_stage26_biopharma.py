import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.global_signals import GlobalTheme, THEME_AUTHORITY_DOMAINS
from datasource.hourly_event_timeline import HourlyEventTimelineTracker, TIERED_WATCH_EVENTS


class _BioMockLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        return json.dumps({
            "theme": "biopharma_gene",
            "event_summary": "体内CRISPR基因编辑临床试验取得突破性持久疗效，属于改变底层医疗技术曲线的长期范式事件。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "需求端扩张",
            "chain_impacts": [{
                "stage": "中游制造与研发",
                "sub_sector": "基因编辑与精准医疗",
                "direction": "利多",
                "mechanism": "体内基因编辑有效性验证带动上游工具酶、递送载体及精准医疗研发需求扩张",
                "is_bottleneck": True,
                "primary_horizon": "long",
                "drive_type": "格局重塑",
                "confidence": "高"
            }],
            "falsification_signals": ["后续随访出现严重脱靶毒性或监管叫停临床"],
            "key_catalysts_ahead": ["FDA突破性疗法认定与三期临床启动"]
        }, ensure_ascii=False)


def test_biopharma_domains_and_8_topic_single_batch():
    bio_domains = THEME_AUTHORITY_DOMAINS[GlobalTheme.BIOPHARMA_GENE]
    assert "endpts.com" in bio_domains and "statnews.com" in bio_domains and "nature.com" in bio_domains

    ids = {e.event_id: e.horizon_tier for e in TIERED_WATCH_EVENTS}
    assert ids["biotech_gene_breakthrough"] == "long"
    assert ids["fda_approval_biotech_bd"] == "mid"

    with tempfile.TemporaryDirectory() as tmp:
        tracker = HourlyEventTimelineTracker(Path(tmp) / "event_timeline.json")
        calls = []

        def _batch_search(q, **kwargs):
            calls.append(kwargs.get("override_domains"))
            return [
                "[https://statnews.com/crispr1] In vivo CRISPR gene editing achieves durable cure in Nature paper",
                "[https://endpts.com/fda1] FDA grants breakthrough approval and major biotech licensing deal",
            ]

        res = tracker.run_hourly_cycle(llm_client=_BioMockLLM(), search_fn=_batch_search)
        assert res["checked"] >= 8
        assert len(calls) == 1
        assert "endpts.com" in calls[0] and "statnews.com" in calls[0]
        assert res["new_news_events"] == 2
        assert res["analyzed_events"] == 2


if __name__ == "__main__":
    test_biopharma_domains_and_8_topic_single_batch()
    print("ALL STAGE 26 BIOPHARMA AUTHORITY WATCH TESTS PASSED!")
