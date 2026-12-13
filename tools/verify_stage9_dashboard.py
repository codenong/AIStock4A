"""
Stage 9 离线验证脚本：
验证独立路由 backend/routers/topdown_api.py 与前端看板 frontend/topdown.html。
"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from routers.topdown_api import get_overview_payload


def test_stage9_dashboard():
    html_path = ROOT / "frontend" / "topdown.html"
    assert html_path.exists()
    html = html_path.read_text(encoding="utf-8")
    assert "/api/topdown/overview" in html and "watchlist_by_horizon" in html

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "raw").mkdir()
        (root / "topdown").mkdir()
        (root / "raw" / "sentiment.json").write_text(
            json.dumps({"date": "2026-12-12", "up": 2600, "down": 2200, "limit_up": 55, "limit_down": 6}),
            encoding="utf-8",
        )
        (root / "topdown" / "auto_pool.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-12",
                    "focus_waiting": [{"code": "600001", "name": "测试龙头", "horizon_tier": "mid"}],
                    "held_protected": [],
                    "watchlist_by_horizon": {"short": [], "mid": [], "long": []},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = get_overview_payload(data_root=root)
        assert res["ok"] is True
        assert res["data"]["regime"]["status"] == "NORMAL"
        assert len(res["data"]["auto_pool"]["focus_waiting"]) == 1

    print("ALL STAGE 9 DASHBOARD TESTS PASSED!")


if __name__ == "__main__":
    test_stage9_dashboard()
