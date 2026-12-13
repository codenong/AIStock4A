import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import OpenAICompatibleLLMClient, YahooChartQuoteProvider


def test_dotenv_inline_comments():
    with tempfile.TemporaryDirectory() as tmp:
        env_file = Path(tmp) / ".env"
        env_file.write_text(
            'export LLM_API_KEY=sk-test-12345   # DeepSeek密钥\r\n'
            'LLM_BASE_URL=https://api.deepseek.com/v1 # 接口地址\r\n'
            'QUOTED_VAL="abc#keep_inside" # trailing comment\r\n'
            'GLOBAL_QUOTE_PROXY=http://127.0.0.1:7890\r\n',
            encoding="utf-8",
        )
        backup = {k: os.environ.pop(k, None) for k in ("LLM_API_KEY", "LLM_BASE_URL", "QUOTED_VAL", "GLOBAL_QUOTE_PROXY")}
        try:
            loaded = load_dotenv_safe(env_file)
            assert loaded == 4
            assert os.environ["LLM_API_KEY"] == "sk-test-12345", os.environ["LLM_API_KEY"]
            assert os.environ["LLM_BASE_URL"] == "https://api.deepseek.com/v1", os.environ["LLM_BASE_URL"]
            assert os.environ["QUOTED_VAL"] == "abc#keep_inside", os.environ["QUOTED_VAL"]
            assert os.environ["GLOBAL_QUOTE_PROXY"] == "http://127.0.0.1:7890"
        finally:
            for k, v in backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_quote_proxy_isolation_and_ascii_guard():
    provider = YahooChartQuoteProvider(proxy_url="http://127.0.0.1:7890")
    # 确认仅在 provider.opener 上挂载代理，不污染全局 HTTPS_PROXY
    assert "HTTPS_PROXY" not in os.environ or os.environ.get("HTTPS_PROXY") != "http://127.0.0.1:7890"
    handlers = [type(h).__name__ for h in provider.opener.handlers]
    assert "ProxyHandler" in handlers

    old_key = os.environ.get("LLM_API_KEY")
    os.environ["LLM_API_KEY"] = "sk-测试中文"
    try:
        client = OpenAICompatibleLLMClient()
        raised = False
        try:
            client.chat_json("sys", "usr")
        except ValueError as exc:
            raised = "非 ASCII" in str(exc)
        assert raised
    finally:
        if old_key is None:
            os.environ.pop("LLM_API_KEY", None)
        else:
            os.environ["LLM_API_KEY"] = old_key


if __name__ == "__main__":
    test_dotenv_inline_comments()
    test_quote_proxy_isolation_and_ascii_guard()
    print("ALL STAGE 12 FIXES VERIFIED!")
