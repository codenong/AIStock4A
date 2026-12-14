import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import ChainAnalysisOutput
from engines.auto_universe import AutoPoolManager
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from jobs.topdown_daily import _merge_timeline_analyses


def test_stage4_excluded_from_focus_and_cyclical_priority():
    analyses = [
        ChainAnalysisOutput.model_validate({
            "theme": "energy_oil",
            "event_summary": "地缘冲突与船台出清推动船舶制造与光模块板块重估。",
            "expectation_gap": "结构性重估(难以一次充分定价)",
            "impact_source": "供给端冲击",
            "chain_impacts": [
                {
                    "stage": "中游制造与研发",
                    "sub_sector": "光模块与CPO",
                    "direction": "利多",
                    "mechanism": "算力需求持续扩张",
                    "is_bottleneck": False,
                    "primary_horizon": "long",
                    "drive_type": "格局重塑",
                    "confidence": "高",
                },
                {
                    "stage": "中游制造与研发",
                    "sub_sector": "船舶制造与海工",
                    "direction": "利多",
                    "mechanism": "船台深度出清带动订单上行",
                    "is_bottleneck": False,
                    "primary_horizon": "long",
                    "drive_type": "格局重塑",
                    "confidence": "高",
                },
            ],
            "falsification_signals": ["订单大规模取消"],
            "key_catalysts_ahead": ["下季度财报指引"],
        })
    ]
    universe = [
        StockProfile(code="sz300308", name="中际旭创", sub_sectors=["光模块与CPO"], avg_turnover_20d_wan=50000.0, theme_revenue_ratio=0.9),
        StockProfile(code="sh600150", name="中国船舶", sub_sectors=["船舶制造与海工"], avg_turnover_20d_wan=40000.0, theme_revenue_ratio=0.8),
        StockProfile(code="sh601989", name="中国重工", sub_sectors=["船舶制造与海工"], avg_turnover_20d_wan=30000.0, theme_revenue_ratio=0.8),
    ]
    snaps = {
        # 第4阶段下跌趋势：即使有催化，也不进 focus_waiting，应进 watchlist
        "sz300308": DomesticStockSnapshot(code="sz300308", name="中际旭创", date="2026-12-11", weinstein_stage=4, prev_close=100, open=99, high=100, low=96, close=97, volume=1000, avg_volume_20d=1000),
        # 第2阶段上升趋势 + 强周期出清共振：应进 focus_waiting 且带标签
        "sh600150": DomesticStockSnapshot(code="sh600150", name="中国船舶", date="2026-12-11", weinstein_stage=2, prev_close=30, open=30.2, high=31, low=30, close=30.8, volume=1500, avg_volume_20d=1000),
        # 第1阶段筑底：也应进 focus_waiting
        "sh601989": DomesticStockSnapshot(code="sh601989", name="中国重工", date="2026-12-11", weinstein_stage=1, prev_close=5, open=5.0, high=5.1, low=4.9, close=5.05, volume=1100, avg_volume_20d=1000),
    }
    cyc = [{"sub_sector": "船舶制造与海工", "supply_cycle_stage": "深度出清", "demand_saturation": "需求匮乏/刚性回补"}]

    snap = AutoPoolManager().refresh_pool(
        date="2026-12-11",
        previous_entries=[],
        positions=[],
        universe=universe,
        chain_analyses=analyses,
        domestic_snapshots=snaps,
        cyclical_status=cyc,
    )
    focus_codes = [e.code for e in snap.focus_waiting]
    assert "sz300308" not in focus_codes, "Stage 4 stock must not enter focus_waiting"
    assert focus_codes == ["sh600150", "sh601989"]
    assert "强周期出清共振" in snap.focus_waiting[0].current_info
    assert any(e.code == "sz300308" for e in snap.watchlist_by_horizon["long"])


def test_merge_timeline_analyses():
    with tempfile.TemporaryDirectory() as tmp:
        tl = Path(tmp) / "event_timeline.json"
        tl.write_text(json.dumps({
            "events": {
                "biotech": {
                    "latest_analysis": {
                        "theme": "biopharma_gene",
                        "event_summary": "体内CRISPR基因编辑临床试验取得突破性持久疗效。",
                        "expectation_gap": "结构性重估(难以一次充分定价)",
                        "impact_source": "需求端扩张",
                        "chain_impacts": [{
                            "stage": "中游制造与研发",
                            "sub_sector": "基因编辑与精准医疗",
                            "direction": "利多",
                            "mechanism": "底层技术突破带动研发与产业链需求",
                            "is_bottleneck": True,
                            "primary_horizon": "long",
                            "drive_type": "格局重塑",
                            "confidence": "高",
                        }],
                        "falsification_signals": ["临床叫停"],
                        "key_catalysts_ahead": ["FDA受理"],
                    }
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        merged = _merge_timeline_analyses([], tl)
        assert len(merged) == 1 and merged[0].theme.value == "biopharma_gene"


if __name__ == "__main__":
    test_stage4_excluded_from_focus_and_cyclical_priority()
    test_merge_timeline_analyses()
    print("ALL STAGE 28 FOCUS POOL ALIGNMENT TESTS PASSED!")
