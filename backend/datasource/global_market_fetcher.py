"""
Stage 11/12: 全自动源头拉取与 AI 推演客户端
1. YahooChartQuoteProvider: 零依赖拉取海外风向标真实日线行情，支持通过 GLOBAL_QUOTE_PROXY 单独走代理（不影响 DeepSeek 直连）。
2. OpenAICompatibleLLMClient: 复用 .env 中的 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL 自动推演产业链与国内防迷魂药审计。
3. DEFAULT_SEED_MEMBERS: 当本地尚无 sector_members.json 时提供五大主线核心映射种子池，结合 klines.json 自动选股入池。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Optional

from contracts.chain_contract import (
    CHAIN_SYSTEM_PROMPT,
    ChainAnalysisOutput,
    build_chain_prompt,
    parse_and_validate_chain_output,
)
from contracts.domestic_sentiment import (
    DOMESTIC_AUDIT_SYSTEM_PROMPT,
    DomesticSentimentAudit,
    build_domestic_audit_prompt,
)
from datasource.global_signals import (
    DailyBar,
    GlobalTheme,
    GlobalTriggerEvent,
    SignalAnomalyDetector,
    fetch_trigger_news,
)
from engines.auto_universe import SectorMemberMeta


# 内置五大全球主线核心映射种子池（代码兼容 sh/sz 前缀与纯数字，自动匹配 klines.json）
DEFAULT_SEED_MEMBERS: List[SectorMemberMeta] = [
    SectorMemberMeta(code="sh601857", name="中国石油", sub_sectors=["油气开采与油服"], theme_revenue_ratio=0.75, overseas_revenue_ratio=0.30),
    SectorMemberMeta(code="sh600938", name="中国海油", sub_sectors=["油气开采与油服"], theme_revenue_ratio=0.90, overseas_revenue_ratio=0.35),
    SectorMemberMeta(code="sh601872", name="招商轮船", sub_sectors=["油运与集运航运"], theme_revenue_ratio=0.80, overseas_revenue_ratio=0.70),
    SectorMemberMeta(code="sh601899", name="紫金矿业", sub_sectors=["黄金与贵金属"], theme_revenue_ratio=0.65, overseas_revenue_ratio=0.45),
    SectorMemberMeta(code="sh600089", name="特变电工", sub_sectors=["特高压与电网变压器", "燃气轮机与发电设备"], theme_revenue_ratio=0.55, overseas_revenue_ratio=0.25),
    SectorMemberMeta(code="sh600406", name="国电南瑞", sub_sectors=["特高压与电网变压器"], theme_revenue_ratio=0.80, overseas_revenue_ratio=0.10),
    SectorMemberMeta(code="sz300308", name="中际旭创", sub_sectors=["光模块与CPO"], theme_revenue_ratio=0.90, overseas_revenue_ratio=0.85),
    SectorMemberMeta(code="sz300502", name="新易盛", sub_sectors=["光模块与CPO"], theme_revenue_ratio=0.92, overseas_revenue_ratio=0.80),
    SectorMemberMeta(code="sh688981", name="中芯国际", sub_sectors=["先进制程半导体设备"], theme_revenue_ratio=0.85, overseas_revenue_ratio=0.20),
    SectorMemberMeta(code="sh603259", name="药明康德", sub_sectors=["CXO与创新药出海"], theme_revenue_ratio=0.95, overseas_revenue_ratio=0.80),
    SectorMemberMeta(code="sh688271", name="联影医疗", sub_sectors=["基因编辑与精准医疗"], theme_revenue_ratio=0.85, overseas_revenue_ratio=0.20),
]


def _build_quote_opener(proxy_url: Optional[str] = None) -> urllib.request.OpenerDirector:
    proxy = (proxy_url if proxy_url is not None else (os.getenv("GLOBAL_QUOTE_PROXY") or os.getenv("YAHOO_PROXY") or "")).strip()
    if proxy and (proxy.startswith("http://") or proxy.startswith("https://")):
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


class YahooChartQuoteProvider:
    """直接请求 Yahoo Finance 公开 Chart JSON 接口，支持 GLOBAL_QUOTE_PROXY 独立代理。"""

    def __init__(self, proxy_url: Optional[str] = None) -> None:
        self.proxy_url = proxy_url
        self.opener = _build_quote_opener(proxy_url)

    def fetch_recent_bars(self, symbol: str, lookback: int = 25) -> List[DailyBar]:
        encoded = urllib.parse.quote(symbol, safe="")
        hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
        last_exc: Optional[Exception] = None
        data = None
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        for host in hosts:
            url = f"https://{host}/v8/finance/chart/{encoded}?range=2mo&interval=1d"
            req = urllib.request.Request(url, headers=headers)
            try:
                with self.opener.open(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_exc = exc
        if data is None:
            print(f"[WARN] 拉取海外风向标 {symbol} 失败: {last_exc}", file=sys.stderr)
            return []

        try:
            res = data["chart"]["result"][0]
            ts_list = res.get("timestamp") or []
            q = res["indicators"]["quote"][0]
            opens = q.get("open") or []
            highs = q.get("high") or []
            lows = q.get("low") or []
            closes = q.get("close") or []
            vols = q.get("volume") or []

            bars: List[DailyBar] = []
            for i, ts in enumerate(ts_list):
                c = closes[i] if i < len(closes) else None
                o = opens[i] if i < len(opens) else None
                h = highs[i] if i < len(highs) else None
                l = lows[i] if i < len(lows) else None
                v = vols[i] if i < len(vols) else 0
                if c is None or o is None or h is None or l is None:
                    continue
                d_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                bars.append(
                    DailyBar(
                        date=d_str,
                        open=float(o),
                        high=float(h),
                        low=float(l),
                        close=float(c),
                        volume=float(v or 0.0),
                    )
                )
            return bars[-lookback:]
        except Exception as exc:
            print(f"[WARN] 解析海外风向标 {symbol} 失败: {exc}", file=sys.stderr)
            return []


class OpenAICompatibleLLMClient:
    """复用 .env 中配置的 OpenAI 兼容接口 (DeepSeek / 通义等)。"""

    def __init__(self) -> None:
        self.api_key = os.getenv("LLM_API_KEY", "").strip()
        self.base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        self.model = os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat"

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _validate_ascii_config(self) -> None:
        for field_name, val in (("LLM_API_KEY", self.api_key), ("LLM_BASE_URL", self.base_url)):
            try:
                val.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise ValueError(
                    f"{field_name} 包含非 ASCII/中文字符（请检查 .env 是否存在未剥离的中文注释或占位文本）"
                ) from exc

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        self._validate_ascii_config()
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


def run_global_source_pipeline(
    *,
    date: str,
    quote_provider: Optional[object] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    max_events: int = 3,
    debug: bool = False,
) -> tuple[List[GlobalTriggerEvent], List[ChainAnalysisOutput]]:
    """
    自动执行 Stage 1 全链路：
    拉取海外风向标 -> 检测异动 -> 调 Tavily 权威源 -> 调 LLM 推演产业链 -> 校验输出。
    """
    provider = quote_provider or YahooChartQuoteProvider()
    llm = llm_client or OpenAICompatibleLLMClient()

    detector = SignalAnomalyDetector()
    events = detector.scan_all(provider)

    if debug:
        print(f"[DEBUG] 海外风向标扫描完成，命中异动事件 {len(events)} 个", file=sys.stderr)

    analyses: List[ChainAnalysisOutput] = []
    if not llm.available:
        if debug:
            print("[DEBUG] 未配置 LLM_API_KEY，跳过 AI 产业链推演", file=sys.stderr)
        return events, analyses

    for evt in events[:max_events]:
        snippets: List[str] = []
        try:
            snippets = fetch_trigger_news(evt, max_queries=2)
        except Exception as exc:
            print(f"[WARN] Tavily 检索 {evt.symbol} 失败（降级为纯异动推演）: {exc}", file=sys.stderr)
        try:
            prompt = build_chain_prompt(evt, snippets)
            raw_json = llm.chat_json(CHAIN_SYSTEM_PROMPT, prompt)
            parsed = parse_and_validate_chain_output(raw_json)
            analyses.append(parsed)
        except Exception as exc:
            print(f"[WARN] 产业链推演 {evt.symbol} 失败: {exc}", file=sys.stderr)

    return events, analyses


def run_domestic_audits_for_themes(
    themes: List[str],
    domestic_headlines: List[str],
    rumor_items: List[str],
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
) -> List[DomesticSentimentAudit]:
    """针对活跃主线执行国内舆情防迷魂药审计（无 LLM Key 或无新闻时安全返回默认通过对象）。"""
    llm = llm_client or OpenAICompatibleLLMClient()
    audits: List[DomesticSentimentAudit] = []
    for theme in themes:
        if not llm.available or (not domestic_headlines and not rumor_items):
            audits.append(
                DomesticSentimentAudit(
                    theme=theme,
                    rumor_density="稀疏",
                    consensus_tone="分歧较大",
                    sector_high_stagnation=False,
                    regulatory_cooling=False,
                )
            )
            continue
        try:
            prompt = build_domestic_audit_prompt(
                theme=theme,
                domestic_headlines=domestic_headlines[:8],
                rumor_items=rumor_items[:8],
                sector_high_stagnation=False,
            )
            raw = llm.chat_json(DOMESTIC_AUDIT_SYSTEM_PROMPT, prompt)
            audits.append(DomesticSentimentAudit.model_validate_json(raw))
        except Exception:
            audits.append(
                DomesticSentimentAudit(
                    theme=theme,
                    rumor_density="稀疏",
                    consensus_tone="分歧较大",
                    sector_high_stagnation=False,
                    regulatory_cooling=False,
                )
            )
    return audits
