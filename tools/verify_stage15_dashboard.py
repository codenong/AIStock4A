import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import ChainAnalysisOutput
from engines.auto_universe import SectorMemberMeta
from engines.auto_universe import AutoPoolManager, build_auto_universe_from_sectors
from routers.topdown_api import get_overview_payload


def test_overview_includes_chain_and_watchlist_fallback():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "data"
        td = root / "topdown"
        raw = root / "raw"
        td.mkdir(parents=True)
        raw.mkdir(parents=True)

        (raw / "sentiment.json").write_text(json.dumps({"date": "2026-12-11", "up": 2817, "down": 2403, "total": 5386}), encoding="utf-8")
        sample_chain = [{
            "theme": "energy_oil",
            "event_summary": "XLE暴跌4.81%",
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
        }]
        (td / "chain_analyses.json").write_text(json.dumps(sample_chain, ensure_ascii=False), encoding="utf-8")

        universe = build_auto_universe_from_sectors([SectorMemberMeta(code="sh601899", name="紫金矿业", sub_sectors=["黄金与贵金属"], theme_revenue_ratio=0.7)], {})
        analyses = [ChainAnalysisOutput.model_validate(c) for c in sample_chain]
        mgr = AutoPoolManager()
        snap = mgr.refresh_pool(
            date="2026-12-11",
            previous_entries=[],
            positions=[],
            universe=universe,
            chain_analyses=analyses,
            domestic_snapshots={},
        )
        mgr.save_snapshot(snap, td / "auto_pool.json")
        assert len(snap.watchlist_by_horizon["short"]) >= 1

        payload = get_overview_payload(data_root=root)
        assert payload["ok"] is True
        assert len(payload["data"]["chain_analyses"]) == 1
        assert len(payload["data"]["auto_pool"]["watchlist_by_horizon"]["short"]) >= 1


if __name__ == "__main__":
    test_overview_includes_chain_and_watchlist_fallback()
    print("ALL STAGE 15 DASHBOARD & POOL TESTS PASSED!")
