"""个股风险资讯：本地已抓取的国内资讯 + Tavily 中文信源。"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import date
from pathlib import Path

from datasource.domestic_feed import local_news, normalize

CN_DOMAINS = [
    "finance.sina.com.cn", "stock.qq.com", "news.qq.com", "stcn.com", "cs.com.cn",
    "cnstock.com", "cls.cn", "cninfo.com.cn", "sse.com.cn", "szse.cn",
]


def _root() -> Path:
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env) if env else Path(__file__).resolve().parents[1] / "data"


def _tavily(query: str) -> list[dict]:
    key = os.getenv("SEARCH_API_KEY", "").strip()
    if not key:
        return []
    body = {"query": query, "topic": "general", "time_range": "month",
            "max_results": 8, "include_domains": CN_DOMAINS}
    req = urllib.request.Request(
        "https://api.tavily.com/search", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8")).get("results", [])


def search_stock_risk_news(name: str, max_results: int = 3) -> list[str]:
    """只返回标题或正文里确实提到该股票的条目。"""
    plain = normalize(name)  # 如“万 科Ａ”→“万科a”、“*ST左江”→“st左江”
    if not plain:
        return []
    out = local_news(_root(), date.today().isoformat(), [plain])[:max_results]
    if len(out) >= max_results:
        return out
    try:
        results = _tavily(f"{plain} 减持 立案 问询函 处罚 业绩预告 解禁")
    except Exception as exc:
        print(f"[WARN] {plain} 风险资讯搜索失败: {type(exc).__name__}: {exc}", flush=True)
        return out
    for r in results:
        title, content = str(r.get("title") or ""), str(r.get("content") or "")
        if plain in normalize(title + content):
            out.append(f"[{r.get('url', '')}] {title}: {content[:200]}")
    return out[:max_results]
