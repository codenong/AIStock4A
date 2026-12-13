import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import ChainAnalysisOutput
from datasource.global_market_fetcher import (
    discover_ashare_candidates_via_llm,
    normalize_ashare_code,
    verify_and_enrich_dynamic_candidates,
)
from jobs.topdown_daily import run_from_disk


class _FakeMapperLLM:
    available = True

    def chat_json(self, system_prompt: str, user_prompt: str) -> str:
        if "sub_sectors" in user_prompt:
            return json.dumps({
                "candidates": [
                    {
                        "code": "601899",
                        "name": "紫金矿业",
                        "sub_sector": "黄金与贵金属",
                        "theme_revenue_ratio": 0.72,
                        "overseas_revenue_ratio": 0.45,
                        "reason": "国内最大矿产金龙头",
                    },
                    {
                        "code": "INVALID_US",
                        "name": "假代码",
                        "sub_sector": "黄金与贵金属",
                        "theme_revenue_ratio": 0.9,
                    },
                ]
            }, ensure_ascii=False)
        return "{}"


def test_dynamic_llm_mapping_and_kline_verify():
    assert normalize_ashare_code("601899") == "sh601899"
    assert normalize_ashare_code("300308") == "sz300308"
    assert normalize_ashare_code("AAPL") is None

    sample_chain = [ChainAnalysisOutput.model_validate({
        "theme": "energy_oil",
        "event_summary": "美股能源ETF(XLE)单日放量暴跌4.81%，风险溢价回吐",
        "expectation_gap": "利好出尽/已知消化",
        "impact_source": "风险溢价重估",
        "chain_impacts": [{
            "stage": "替代品与受损方",
            "sub_sector": "黄金与贵金属",
            "direction": "利多",
            "mechanism": "避险轮动支撑金价",
            "is_bottleneck": False,
            "primary_horizon": "short",
            "drive_type": "情绪溢价",
            "confidence": "中"
        }],
        "falsification_signals": ["油价突破前高"],
        "key_catalysts_ahead": ["OPEC+会议"]
    })]

    cands = discover_ashare_candidates_via_llm(sample_chain, llm_client=_FakeMapperLLM())
    assert len(cands) == 1 and cands[0].code == "sh601899"

    # 本地无 sh601899 K线时，通过 fetcher 补拉并校验出非停牌、成交额达标
    def _mock_tencent(code: str):
        return [
            ["2026-12-10", "16.0", "16.2", "16.3", "15.9", "1200000"],
            ["2026-12-11", "16.3", "17.1", "17.2", "16.2", "2600000"],
        ]

    universe, enriched = verify_and_enrich_dynamic_candidates(cands, {}, fetch_missing=True, kline_fetcher=_mock_tencent)
    assert len(universe) == 1
    assert universe[0].code == "sh601899"
    assert universe[0].is_suspended is False
    assert universe[0].avg_turnover_20d_wan > 0
    assert "sh601899" in enriched


def test_topdown_daily_no_hardcoded_seeds():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "data"
        raw = root / "raw"
        td = root / "topdown"
        raw.mkdir(parents=True)
        td.mkdir(parents=True)
        (raw / "sentiment.json").write_text(json.dumps({"date": "2026-12-11", "up": 2800, "down": 2400, "total": 5300}), encoding="utf-8")
        (raw / "klines.json").write_text(json.dumps({}), encoding="utf-8")
        (td / "chain_analyses.json").write_text(json.dumps([{
            "theme": "energy_oil",
            "event_summary": "美股能源ETF(XLE)单日放量暴跌4.81%，风险溢价回吐",
            "expectation_gap": "利好出尽/已知消化",
            "impact_source": "风险溢价重估",
            "chain_impacts": [{
                "stage": "替代品与受损方",
                "sub_sector": "黄金与贵金属",
                "direction": "利多",
                "mechanism": "避险轮动支撑黄金板块",
                "is_bottleneck": False,
                "primary_horizon": "short",
                "drive_type": "情绪溢价",
                "confidence": "中"
            }],
            "falsification_signals": ["油价新高"],
            "key_catalysts_ahead": ["OPEC"]
        }], ensure_ascii=False), encoding="utf-8")

        res = run_from_disk(
            date="2026-12-11",
            data_root=root,
            auto_fetch_global=True,
            llm_client=_FakeMapperLLM(),
            dry_run=False,
        )
        assert res["ok"] is True
        dyn_saved = json.loads((td / "dynamic_candidates.json").read_text(encoding="utf-8"))
        assert len(dyn_saved) == 1 and dyn_saved[0]["code"] == "sh601899"


if __name__ == "__main__":
    test_dynamic_llm_mapping_and_kline_verify()
    test_topdown_daily_no_hardcoded_seeds()
    print("ALL STAGE 16 DYNAMIC LLM MAPPING TESTS PASSED!")
