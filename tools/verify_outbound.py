"""出网代理与 Tavily 多 key 的离线测试：python tools/verify_outbound.py"""
import io
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

os.environ["STORAGE_READ"] = "files"
for k in [k for k in os.environ if k.lower().endswith("_proxy")]:
    del os.environ[k]
os.environ.update(GLOBAL_PROXY="http://127.0.0.1:7890", SEARCH_API_KEY="a, b",
                  DOMESTIC_HOSTS="llm.example.cn")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from datasource import outbound as o
from datasource.global_signals import search_global_news

bypass = urllib.request.proxy_bypass
for host in ["push2his.eastmoney.com", "qt.gtimg.cn", "hq.sinajs.cn", "api.deepseek.com", "llm.example.cn"]:
    assert bypass(host), host
for host in ["api.tavily.com", "stooq.com", "query1.finance.yahoo.com", "gamma-api.polymarket.com"]:
    assert not bypass(host), host
assert urllib.request.getproxies()["https"] == "http://127.0.0.1:7890"

used, status = [], {}


def fake(req, timeout=0):
    key = json.loads(req.data)["api_key"]
    used.append(key)
    assert req.get_header("Authorization") == "Bearer " + key
    if key in status:
        raise urllib.error.HTTPError(req.full_url, status[key], "x", {}, None)
    return io.BytesIO(b'{"results": [{"url": "u", "title": "t", "content": "c"}]}')


urllib.request.urlopen = fake
assert search_global_news("q") == ["[u] t: c"] and search_global_news("q")
assert used == ["a", "b"]                       # 轮流

status["a"] = 432
used.clear()
assert search_global_news("q") and used == ["a", "b"]
used.clear()
assert search_global_news("q") and used == ["b"]   # 不再试用尽的 key

status["b"] = 432
assert search_global_news("q") == []
used.clear()
assert search_global_news("q") == [] and used == []  # 全部用尽后不发请求
print("OK")
