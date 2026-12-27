"""出网规则：海外走 GLOBAL_PROXY，国内直连；Tavily 多 key 轮换。

  GLOBAL_PROXY     海外请求代理，http(s):// 或 socks5(h)://
                   (socks5 只覆盖 Tavily 和行情/Polymarket 源)
  DOMESTIC_HOSTS   追加直连域名，逗号分隔
  DOMESTIC_DIRECT  设为 0 则不强制国内直连
  SEARCH_API_KEY   可写多个，逗号分隔
LLM_PROXY 仍单独控制 LLM。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

DOMESTIC = (
    "localhost", "127.0.0.1", "eastmoney.com", "dfcfw.com", "gtimg.cn", "qq.com", "sina.com.cn",
    "sina.cn", "sinajs.cn", "tushare.pro", "cninfo.com.cn", "sse.com.cn", "szse.cn", "cls.cn",
    "stcn.com", "cs.com.cn", "cnstock.com", "deepseek.com", "aliyuncs.com", "moonshot.cn",
    "bigmodel.cn", "volces.com",
)
TAVILY_URL = "https://api.tavily.com/search"
# 这些状态说明当前 key 暂时不可用，换下一个
COOLDOWN = {401: 6 * 3600, 432: 6 * 3600, 433: 6 * 3600, 429: 60}

_LOCK = threading.Lock()
_BLOCKED: dict[str, float] = {}
_NEXT = 0
_ANNOUNCED = False


def global_proxy() -> str:
    return os.getenv("GLOBAL_PROXY", "").strip()


def configure() -> None:
    """按当前环境变量设置代理(幂等)；.env 加载后需再调用一次。"""
    changed = False
    if os.getenv("DOMESTIC_DIRECT", "1").strip() != "0":
        old = os.getenv("no_proxy") or os.getenv("NO_PROXY") or ""
        extra = os.getenv("DOMESTIC_HOSTS", "")
        hosts = [h.strip() for h in f"{old},{extra}".split(",") if h.strip()]
        value = ",".join(dict.fromkeys([*hosts, *DOMESTIC]))
        if value != old:
            os.environ["no_proxy"] = os.environ["NO_PROXY"] = value
            changed = True
    proxy = global_proxy()
    if proxy.lower().startswith(("http://", "https://")):
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            if os.environ.get(k) != proxy:
                os.environ[k] = proxy
                changed = True
    if changed:
        urllib.request.install_opener(None)     # 丢弃按旧环境缓存的全局 opener


def split_keys(raw: str | None = None) -> list[str]:
    raw = os.getenv("SEARCH_API_KEY", "") if raw is None else raw
    return list(dict.fromkeys(k for k in re.split(r"[,;\s]+", raw) if k))


def _open(req, timeout):
    proxy = global_proxy()
    if proxy.lower().startswith("socks5"):
        from datasource.global_market_fetcher import _build_quote_opener
        return _build_quote_opener(proxy).open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def tavily_post(body: dict, timeout: int = 15, url: str = TAVILY_URL, keys: str | None = None) -> dict:
    """轮流使用各 key；全部不可用时返回空结果且不再发请求。其他错误照常抛出。"""
    global _NEXT, _ANNOUNCED
    configure()
    pool = split_keys(keys)
    with _LOCK:
        start, _NEXT = _NEXT, _NEXT + 1
    for n in range(len(pool)):
        i = (start + n) % len(pool)
        key = pool[i]
        if _BLOCKED.get(key, 0) > time.time():
            continue
        req = urllib.request.Request(
            url, data=json.dumps({**body, "api_key": key}).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            with _open(req, timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            _ANNOUNCED = False
            return data
        except urllib.error.HTTPError as exc:
            if exc.code not in COOLDOWN:
                raise
            _BLOCKED[key] = time.time() + COOLDOWN[exc.code]
            print(f"[WARN] Tavily 第 {i + 1}/{len(pool)} 个 key 返回 {exc.code}，暂停使用", flush=True)
    if pool and not _ANNOUNCED:
        _ANNOUNCED = True
        print("[WARN] Tavily 没有可用的 key(额度用尽、限流或无效)，暂时跳过在线搜索", flush=True)
    return {"results": []}
