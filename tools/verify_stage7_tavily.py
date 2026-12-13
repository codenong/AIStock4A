"""
Stage 7 离线验证脚本：
验证海外权威源 Tavily 分流搜索（环境变量覆盖、按主线域名白名单、language=en、mock 请求解析）。
"""

import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_signals import (
    GlobalTheme,
    GlobalTriggerEvent,
    build_tavily_global_payload,
    fetch_trigger_news,
    search_global_news,
)


class _DummyResp:
    def __init__(self, payload: dict) -> None:
        self._bytes = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_stage7_tavily_global():
    # 1. 无 Key 时安全返回空列表
    with patch.dict(os.environ, {"SEARCH_API_KEY": ""}, clear=False):
        assert search_global_news("Brent crude oil") == []

    # 2. 环境变量覆盖白名单与语言
    env = {
        "SEARCH_API_KEY": "tvly-test-key",
        "GLOBAL_TAVILY_LANGUAGE": "en",
        "GLOBAL_TAVILY_TIME_RANGE": "day",
        "GLOBAL_TAVILY_MAX_RESULTS": "4",
        "GLOBAL_TAVILY_INCLUDE_DOMAINS": "reuters.com,eia.gov,fda.gov",
    }
    with patch.dict(os.environ, env, clear=False):
        payload = build_tavily_global_payload("OPEC oil output")
        assert payload["language"] == "en"
        assert payload["topic"] == "news"
        assert payload["time_range"] == "day"
        assert payload["max_results"] == 4
        assert payload["include_domains"] == ["reuters.com", "eia.gov", "fda.gov"]

    # 3. 未设 GLOBAL_TAVILY_INCLUDE_DOMAINS 时按主线自动匹配权威域名
    env_no_domains = {
        "SEARCH_API_KEY": "tvly-test-key",
        "GLOBAL_TAVILY_INCLUDE_DOMAINS": "",
    }
    with patch.dict(os.environ, env_no_domains, clear=False):
        bio_payload = build_tavily_global_payload("FDA gene therapy", theme=GlobalTheme.BIOPHARMA_GENE)
        assert "fda.gov" in bio_payload["include_domains"]

        mock_response = {
            "results": [
                {
                    "url": "https://www.fda.gov/news/sample",
                    "title": "FDA Approves Gene Therapy",
                    "content": "Accelerated approval granted.",
                }
            ]
        }
        trig = GlobalTriggerEvent(
            symbol="XBI",
            name="美股生物科技ETF",
            theme=GlobalTheme.BIOPHARMA_GENE,
            date="2026-12-12",
            close=95.0,
            daily_return_pct=3.1,
            range_vs_atr=2.0,
            vol_ratio=2.2,
            direction="UP",
            trigger_reasons=["放量突破"],
            strength_score=85.0,
            suggested_queries=["FDA approval gene therapy"],
        )
        with patch("urllib.request.urlopen", return_value=_DummyResp(mock_response)) as mocked:
            snippets = fetch_trigger_news(trig)
            assert mocked.called
            assert len(snippets) == 1
            assert "fda.gov" in snippets[0]

    print("ALL STAGE 7 GLOBAL TAVILY SEARCH TESTS PASSED!")


if __name__ == "__main__":
    test_stage7_tavily_global()
