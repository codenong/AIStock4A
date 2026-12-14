import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.cyclical_monitor import run_cyclical_sector_monitor
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from routers.topdown_api import get_overview_payload


class _FakeCyclicalLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        return json.dumps({
            "assessments": [
                {
                    "sub_sector": "船舶制造与海工",
                    "supply_cycle_stage": "深度出清",
                    "demand_saturation": "需求匮乏/刚性回补",
                    "cyclical_verdict": "船台长期出清叠加老船替换周期，订单饱满",
                },
                {
                    "sub_sector": "畜禽养殖与生猪",
                    "supply_cycle_stage": "温和去化",
                    "demand_saturation": "需求温和复苏",
                    "cyclical_verdict": "能繁母猪去化推进，关注猪价右侧拐点",
                },
            ]
        }, ensure_ascii=False)


def test_cyclical_monitor_and_overview():
    rows = run_cyclical_sector_monitor(
        date="2026-12-11",
        llm_client=_FakeCyclicalLLM(),
        search_fn=lambda *a, **kw: ["[https://reuters.com/s] Shipyards see tight capacity"],
    )
    assert len(rows) == 2
    assert rows[0]["sub_sector"] == "船舶制造与海工"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "data"
        td = root / "topdown"
        raw = root / "raw"
        td.mkdir(parents=True)
        raw.mkdir(parents=True)
        (raw / "sentiment.json").write_text(json.dumps({"date": "2026-12-11", "up": 2800, "down": 2400, "total": 5300}), encoding="utf-8")
        (td / "cyclical_status.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

        payload = get_overview_payload(data_root=root)
        assert len(payload["data"]["cyclical_status"]) == 2


if __name__ == "__main__":
    test_cyclical_monitor_and_overview()
    print("ALL STAGE 25 CYCLICAL DASHBOARD PANEL TESTS PASSED!")
