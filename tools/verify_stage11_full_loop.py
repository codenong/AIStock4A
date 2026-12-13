"""
Stage 11 离线全自动闭环验证脚本：
Mock 海外 Yahoo 行情、Tavily 搜索与 DeepSeek LLM 返回，结合真实格式的 klines.json / sentiment.json，
验证从 .env 安全加载 -> 海外风向标 -> AI 产业链推演 -> Stage 8 自动选池 -> Stage 9 看板数据读取的完整闭环。
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.global_signals import DailyBar
from jobs import topdown_daily
from routers.topdown_api import get_overview_payload


class _MockProvider:
    def fetch_recent_bars(self, symbol: str, lookback: int = 25):
        if symbol != "XLU":
            return []
        bars = [
            DailyBar(date=f"2026-11-{i+1:02d}", open=75.0, high=75.3, low=74.7, close=75.0, volume=10_000_000)
            for i in range(20)
        ]
        bars.append(DailyBar(date="2026-12-11", open=75.2, high=77.8, low=75.1, close=77.5, volume=24_000_000))
        return bars


class _MockLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        self.api_key = "test-key"
        self.base_url = "https://mock"
        self.model = "mock-model"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        if "标准细分环节" in user_prompt:
            return json.dumps(
                {
                    "theme": "power_grid",
                    "event_summary": "北美数据中心电力需求激增推动海外变压器交付周期拉长。",
                    "expectation_gap": "趋势超预期加速",
                    "impact_source": "需求端扩张",
                    "chain_impacts": [
                        {
                            "stage": "上游资源与核心设备",
                            "sub_sector": "特高压与电网变压器",
                            "direction": "利多",
                            "mechanism": "出海电网设备订单与毛利双升",
                            "is_bottleneck": True,
                            "primary_horizon": "mid",
                            "drive_type": "涨价订单",
                            "confidence": "高",
                        }
                    ],
                    "falsification_signals": ["海外云厂商下调 Capex"],
                    "key_catalysts_ahead": ["下月云厂商财报"],
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "theme": "power_grid",
                "rumor_density": "升温",
                "consensus_tone": "偏多",
                "sector_high_stagnation": False,
                "regulatory_cooling": False,
            },
            ensure_ascii=False,
        )


def test_stage11_full_auto_loop():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 1. 验证安全 .env 加载（含 Windows CRLF 与注释行）
        env_file = tmp_path / ".env"
        env_file.write_bytes(b"# comment line\r\nTEST_STAGE11_KEY=hello_world\r\n15 some broken comment\r\n")
        cnt = load_dotenv_safe(env_file)
        assert cnt == 1 and os.environ.get("TEST_STAGE11_KEY") == "hello_world"

        # 2. 构造真实 AIStock4A 落盘目录 (klines {"nodes": [...]} + sentiment.json)
        data_root = tmp_path / "data"
        (data_root / "raw").mkdir(parents=True)
        (data_root / "raw" / "sentiment.json").write_text(
            json.dumps({"date": "2026-12-11", "up": 2817, "down": 2403, "flat": 166, "limit_up": 57, "limit_down": 6}),
            encoding="utf-8",
        )
        klines = {
            "sh600089": {
                "nodes": [
                    ["2026-11-{:02d}".format(i + 1), 14.0, 14.0, 14.2, 13.8, 5_000_000] for i in range(20)
                ] + [["2026-12-11", 14.1, 14.6, 14.7, 14.0, 10_000_000]]
            }
        }
        (data_root / "raw" / "klines.json").write_text(json.dumps(klines), encoding="utf-8")

        # 3. 跑全自动闭环（无手工 universe.json，自动用种子池 + klines 生成候选池与 auto_pool.json）
        with patch("datasource.global_market_fetcher.fetch_trigger_news", return_value=["Reuters: Grid transformer shortage deepens"]):
            payload = topdown_daily.run_from_disk(
                data_root=data_root,
                auto_fetch_global=True,
                quote_provider=_MockProvider(),
                llm_client=_MockLLM(),
                debug=True,
            )

        assert payload["ok"] is True
        assert payload["date"] == "2026-12-11"
        assert payload["whitelist_count"] >= 1
        assert payload["next_day_plans_created"] >= 1
        assert (data_root / "topdown" / "auto_pool.json").exists()

        # 4. 验证 Stage 9 看板接口能完整读出 auto_pool 与 pending_plans
        overview = get_overview_payload(data_root=data_root)
        assert len(overview["data"]["auto_pool"]["focus_waiting"]) >= 1
        assert len(overview["data"]["pending_plans"]) >= 1

    print("ALL STAGE 11 FULL AUTO LOOP TESTS PASSED!", payload)


if __name__ == "__main__":
    test_stage11_full_auto_loop()
