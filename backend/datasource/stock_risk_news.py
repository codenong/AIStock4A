"""个股风险资讯：本地已抓取的国内资讯 + Tavily 中文信源。"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date
from pathlib import Path

from datasource import outbound
from datasource.domestic_feed import local_news, normalize
from datasource.outbound import split_keys, tavily_post

CN_DOMAINS = [
    "finance.sina.com.cn", "stock.qq.com", "news.qq.com", "stcn.com", "cs.com.cn",
    "cnstock.com", "cls.cn", "cninfo.com.cn", "sse.com.cn", "szse.cn",
]

RISK_WORDS = ("立案", "处罚", "问询函", "关注函", "监管函", "警示函", "预亏", "预减", "首亏", "业绩下滑",
              "减持", "解禁", "退市", "违规", "诉讼", "仲裁", "冻结", "终止", "减值", "召回", "事故")
NOISE_WORDS = ("ETF", "基金")  # “基金减持”是持仓变动，不是公司风险


def is_risk_item(text: str, plain: str) -> bool:
    """同一句话里既提到该股票又有风险词才算。"""
    head = normalize(re.split(r"[。:：]", text.split("] ", 1)[-1], maxsplit=1)[0])
    if any(normalize(w) in head for w in NOISE_WORDS):  # 标题是基金持仓类新闻
        return False
    for sentence in re.split(r"[。！？!?\n]", text):
        s = normalize(sentence)
        if plain in s and any(w in sentence for w in RISK_WORDS) and not any(normalize(w) in s for w in NOISE_WORDS):
            return True
    return False


def _root() -> Path:
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env) if env else Path(__file__).resolve().parents[1] / "data"


class NewsUnavailable(RuntimeError):
    """联网资讯没取到(区别于“搜了但没有”)。local 是本地已有的条目。"""

    def __init__(self, reason: str, local: list):
        super().__init__(reason)
        self.local = local


def _tavily(query: str) -> list[dict]:
    if not split_keys():
        raise RuntimeError("未配置 SEARCH_API_KEY")
    body = {"query": query, "topic": "general", "time_range": "month",
            "max_results": 8, "include_domains": CN_DOMAINS}
    results = tavily_post(body, timeout=15).get("results", [])
    # key 全部暂停时 tavily_post 返回空结果而不报错，要和“搜了但没有”区分开
    if not results and all(outbound._BLOCKED.get(k, 0) > time.time() for k in split_keys()):
        raise RuntimeError("Tavily 没有可用的 key")
    return results


def search_stock_risk_news(name: str, max_results: int = 3, *, strict: bool = False) -> list[str]:
    """只返回标题或正文里确实提到该股票的条目。"""
    plain = normalize(name)  # 如“万 科Ａ”→“万科a”、“*ST左江”→“st左江”
    if not plain:
        return []
    out = [x for x in local_news(_root(), date.today().isoformat(), [plain]) if is_risk_item(x, plain)][:max_results]
    if len(out) >= max_results:
        return out
    try:
        results = _tavily(f"{plain} 减持 立案 问询函 处罚 业绩预告 解禁")
    except Exception as exc:
        print(f"[WARN] {plain} 风险资讯搜索失败: {type(exc).__name__}: {exc}", flush=True)
        if strict:
            raise NewsUnavailable(str(exc), out) from exc
        return out
    seen = set()
    for r in results:
        title, content = str(r.get("title") or ""), str(r.get("content") or "")
        key = normalize(title)
        if key not in seen and is_risk_item(title + "。" + content, plain):
            seen.add(key)
            out.append(f"[{r.get('url', '')}] {title}: {content[:200]}")
    return out[:max_results]
