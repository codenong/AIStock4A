import gzip
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from jobs.topdown_daily import run_from_disk


class _RecordingFakeLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.api_key = "fake-key"

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        if "sub_sectors" in user_prompt:
            out = json.dumps({
                "candidates": [{
                    "code": "601899",
                    "name": "紫金矿业",
                    "sub_sector": "黄金与贵金属",
                    "theme_revenue_ratio": 0.72,
                    "overseas_revenue_ratio": 0.45,
                }]
            }, ensure_ascii=False)
        else:
            out = json.dumps({
                "theme": "energy_oil",
                "rumor_density": "稀疏",
                "consensus_tone": "分歧较大",
                "sector_high_stagnation": False,
                "regulatory_cooling": False,
            }, ensure_ascii=False)
        self.session_logs.append({
            "timestamp": "2026-12-13T00:00:00Z",
            "model": "deepseek-chat",
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "output": out,
        })
        return out


def test_llm_session_gz_created():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "data"
        raw = root / "raw"
        td = root / "topdown"
        raw.mkdir(parents=True)
        td.mkdir(parents=True)
        (raw / "sentiment.json").write_text(json.dumps({"date": "2026-12-11", "up": 2800, "down": 2400, "total": 5300}), encoding="utf-8")
        (raw / "klines.json").write_text(json.dumps({
            "sh601899": {"nodes": [
                {"date": "2026-12-10", "open": 16.0, "close": 16.2, "high": 16.3, "low": 15.9, "volume": 1200000},
                {"date": "2026-12-11", "open": 16.3, "close": 17.1, "high": 17.2, "low": 16.2, "volume": 2600000},
            ]}
        }), encoding="utf-8")
        (td / "chain_analyses.json").write_text(json.dumps([{
            "theme": "energy_oil",
            "event_summary": "美股能源ETF(XLE)单日放量暴跌4.81%，风险溢价回吐",
            "expectation_gap": "利好出尽/已知消化",
            "impact_source": "风险溢价重估",
            "chain_impacts": [{
                "stage": "替代品与受损方",
                "sub_sector": "黄金与贵金属",
                "direction": "利多",
                "mechanism": "避险轮动支撑黄金板块估值修复",
                "is_bottleneck": False,
                "primary_horizon": "short",
                "drive_type": "情绪溢价",
                "confidence": "中"
            }],
            "falsification_signals": ["油价新高"],
            "key_catalysts_ahead": ["OPEC+会议"]
        }], ensure_ascii=False), encoding="utf-8")

        llm = _RecordingFakeLLM()
        run_from_disk(date="2026-12-11", data_root=root, auto_fetch_global=True, llm_client=llm, dry_run=False)

        stock_gz = td / "llm_session" / "2026-12-11" / "紫金矿业.txt.gz"
        assert stock_gz.exists(), f"Missing {stock_gz}"
        content = gzip.open(stock_gz, "rt", encoding="utf-8").read()
        assert "--- SYSTEM PROMPT ---" in content
        assert "--- USER PROMPT (INPUT) ---" in content
        assert "--- LLM RAW OUTPUT ---" in content
        assert "紫金矿业" in content


if __name__ == "__main__":
    test_llm_session_gz_created()
    print("ALL STAGE 19 LLM SESSION GZ LOG TESTS PASSED!")
