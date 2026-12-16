"""
Stage 1A: 全球风向标监测模块 (Global Signals Monitor)
用于监测海外受监管的真实市场（大宗商品、汇率、美股核心行业ETF、波动率指数），
捕捉先于新闻与公告的“聪明钱”价格与波动率异动，作为战略白名单的第一触发器。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from statistics import mean, stdev
from typing import Dict, List, Optional, Protocol


class GlobalTheme(str, Enum):
    ENERGY_OIL = "energy_oil"          # 石油与传统能源
    POWER_GRID = "power_grid"          # 电力与电网基建
    AI_RACE = "ai_race"                # AI 竞赛与算力
    BIOPHARMA_GENE = "biopharma_gene"  # 生物医药与基因研究
    GEOPOLITICS = "geopolitics"        # 重大地缘政治与风险偏好


@dataclass(frozen=True)
class BenchmarkAsset:
    symbol: str
    name: str
    theme: GlobalTheme
    asset_type: str  # "commodity" | "fx" | "etf" | "volatility"
    return_threshold_pct: float = 2.0     # 单日涨跌幅异动阈值 (%)
    vol_ratio_threshold: float = 1.8      # 成交量较20日均量放大倍数
    atr_z_threshold: float = 1.8          # 相对近期波动率偏离倍数
    search_keywords: List[str] = field(default_factory=list)


# 核心全球风向标资产池
DEFAULT_BENCHMARKS: List[BenchmarkAsset] = [
    BenchmarkAsset(
        symbol="BZ=F",
        name="布伦特原油期货",
        theme=GlobalTheme.ENERGY_OIL,
        asset_type="commodity",
        return_threshold_pct=2.5,
        search_keywords=["Brent crude oil", "OPEC", "Middle East oil supply"],
    ),
    BenchmarkAsset(
        symbol="USDILS=X",
        name="美元兑以色列谢克尔",
        theme=GlobalTheme.GEOPOLITICS,
        asset_type="fx",
        return_threshold_pct=1.2,
        vol_ratio_threshold=1.0,  # 外汇现货部分源无成交量，主要看波幅
        search_keywords=["Israel election", "Netanyahu", "Middle East ceasefire"],
    ),
    BenchmarkAsset(
        symbol="GC=F",
        name="COMEX黄金期货",
        theme=GlobalTheme.GEOPOLITICS,
        asset_type="commodity",
        return_threshold_pct=1.8,
        search_keywords=["Gold price geopolitical risk", "Fed rate expectations"],
    ),
    BenchmarkAsset(
        symbol="XLE",
        name="美股能源ETF",
        theme=GlobalTheme.ENERGY_OIL,
        asset_type="etf",
        return_threshold_pct=2.0,
        search_keywords=["US energy stocks", "oil gas capex"],
    ),
    BenchmarkAsset(
        symbol="XLU",
        name="美股公用事业/电力ETF",
        theme=GlobalTheme.POWER_GRID,
        asset_type="etf",
        return_threshold_pct=1.8,
        search_keywords=["AI datacenter power demand", "US grid transformer shortage"],
    ),
    BenchmarkAsset(
        symbol="SMH",
        name="美股半导体ETF",
        theme=GlobalTheme.AI_RACE,
        asset_type="etf",
        return_threshold_pct=2.5,
        search_keywords=["NVIDIA AI chip", "hyperscaler AI capex", "semiconductor export"],
    ),
    BenchmarkAsset(
        symbol="XBI",
        name="美股生物科技ETF",
        theme=GlobalTheme.BIOPHARMA_GENE,
        asset_type="etf",
        return_threshold_pct=2.5,
        search_keywords=["FDA approval", "gene therapy breakthrough", "biotech phase 3"],
    ),
    BenchmarkAsset(
        symbol="^VIX",
        name="CBOE恐慌指数",
        theme=GlobalTheme.GEOPOLITICS,
        asset_type="volatility",
        return_threshold_pct=10.0,
        vol_ratio_threshold=1.0,
        search_keywords=["VIX spike", "global market risk-off"],
    ),
]


@dataclass
class DailyBar:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class GlobalTriggerEvent:
    symbol: str
    name: str
    theme: GlobalTheme
    date: str
    close: float
    daily_return_pct: float
    range_vs_atr: float
    vol_ratio: float
    direction: str  # "UP" | "DOWN"
    trigger_reasons: List[str]
    strength_score: float  # 0 ~ 100
    suggested_queries: List[str]


class MarketQuoteProvider(Protocol):
    def fetch_recent_bars(self, symbol: str, lookback: int = 25) -> List[DailyBar]:
        ...


class SignalAnomalyDetector:
    """
    基于价格涨跌幅、日内振幅与近期波动率(ATR近似)、成交量异动，
    识别海外风向标的先行异动信号。
    """

    def __init__(self, benchmarks: Optional[List[BenchmarkAsset]] = None) -> None:
        self.benchmarks = benchmarks or DEFAULT_BENCHMARKS

    def evaluate_asset(
        self, asset: BenchmarkAsset, bars: List[DailyBar]
    ) -> Optional[GlobalTriggerEvent]:
        if len(bars) < 6:
            return None

        latest = bars[-1]
        prev = bars[-2]
        if prev.close <= 0:
            return None

        daily_ret_pct = (latest.close - prev.close) / prev.close * 100.0
        history = bars[:-1][-20:]

        # 计算历史日内振幅比例 (True Range 近似)
        hist_ranges = [
            max(b.high - b.low, abs(b.high - b.open), abs(b.low - b.open)) / b.close
            for b in history
            if b.close > 0
        ]
        avg_range = mean(hist_ranges) if hist_ranges else 0.01
        latest_range = (
            max(latest.high - latest.low, abs(latest.high - prev.close), abs(latest.low - prev.close))
            / prev.close
        )
        range_vs_atr = latest_range / avg_range if avg_range > 0 else 1.0

        # 计算成交量放大倍数
        hist_vols = [b.volume for b in history if b.volume > 0]
        avg_vol = mean(hist_vols) if hist_vols else 0.0
        vol_ratio = (latest.volume / avg_vol) if (avg_vol > 0 and latest.volume > 0) else 1.0

        reasons: List[str] = []
        if abs(daily_ret_pct) >= asset.return_threshold_pct:
            reasons.append(f"单日涨跌幅 {daily_ret_pct:+.2f}% 超过阈值 ±{asset.return_threshold_pct}%")
        if range_vs_atr >= asset.atr_z_threshold:
            reasons.append(f"日内波幅达近期均值的 {range_vs_atr:.2f} 倍")
        if asset.vol_ratio_threshold > 1.0 and vol_ratio >= asset.vol_ratio_threshold:
            reasons.append(f"成交量达20日均量的 {vol_ratio:.2f} 倍")

        if not reasons:
            return None

        # 综合异动强度评分 (0~100)
        ret_score = min(abs(daily_ret_pct) / max(asset.return_threshold_pct, 0.5) * 40.0, 50.0)
        atr_score = min(range_vs_atr / max(asset.atr_z_threshold, 1.0) * 25.0, 30.0)
        vol_score = min((vol_ratio - 1.0) * 15.0, 20.0) if vol_ratio > 1.0 else 0.0
        strength = round(min(ret_score + atr_score + vol_score, 100.0), 1)

        return GlobalTriggerEvent(
            symbol=asset.symbol,
            name=asset.name,
            theme=asset.theme,
            date=latest.date,
            close=latest.close,
            daily_return_pct=round(daily_ret_pct, 2),
            range_vs_atr=round(range_vs_atr, 2),
            vol_ratio=round(vol_ratio, 2),
            direction="UP" if daily_ret_pct >= 0 else "DOWN",
            trigger_reasons=reasons,
            strength_score=strength,
            suggested_queries=list(asset.search_keywords),
        )

    def evaluate_early_signal(self, asset: BenchmarkAsset, bars: List[DailyBar]) -> Optional[GlobalTriggerEvent]:
        """检测尚未扣动扳机前的早期温和异动（如涨跌 >= 0.4x 阈值 或 量比 >= 1.25x），作为消息驱动的辅助印证。"""
        if len(bars) < 6:
            return None
        latest, prev = bars[-1], bars[-2]
        if prev.close <= 0:
            return None
        daily_ret_pct = (latest.close - prev.close) / prev.close * 100.0
        history = bars[:-1][-20:]
        hist_vols = [b.volume for b in history if b.volume > 0]
        avg_vol = mean(hist_vols) if hist_vols else 0.0
        vol_ratio = (latest.volume / avg_vol) if (avg_vol > 0 and latest.volume > 0) else 1.0
        early_ret_thr = max(0.8, asset.return_threshold_pct * 0.4)
        reasons: List[str] = []
        if abs(daily_ret_pct) >= early_ret_thr:
            reasons.append(f"早期温和波动 {daily_ret_pct:+.2f}%")
        if vol_ratio >= 1.25:
            reasons.append(f"温和放量 {vol_ratio:.2f}x")
        if not reasons:
            return None
        strength = round(min(abs(daily_ret_pct) / max(asset.return_threshold_pct, 0.5) * 35.0 + max(0.0, vol_ratio - 1.0) * 15.0, 60.0), 1)
        return GlobalTriggerEvent(
            symbol=asset.symbol,
            name=asset.name,
            theme=asset.theme,
            date=latest.date,
            close=latest.close,
            daily_return_pct=round(daily_ret_pct, 2),
            range_vs_atr=1.0,
            vol_ratio=round(vol_ratio, 2),
            direction="UP" if daily_ret_pct >= 0 else "DOWN",
            trigger_reasons=reasons,
            strength_score=strength,
            suggested_queries=list(asset.search_keywords),
        )

    def scan_all(self, provider: MarketQuoteProvider, include_early: bool = False) -> List[GlobalTriggerEvent]:
        events: List[GlobalTriggerEvent] = []
        for asset in self.benchmarks:
            bars = provider.fetch_recent_bars(asset.symbol)
            evt = self.evaluate_asset(asset, bars)
            if evt is None and include_early:
                evt = self.evaluate_early_signal(asset, bars)
            if evt is not None:
                events.append(evt)
        events.sort(key=lambda e: e.strength_score, reverse=True)
        return events


# ---------------- Stage 7: 海外权威源 Tavily 分流检索 ----------------

import json
import os
import urllib.request

THEME_AUTHORITY_DOMAINS: Dict[GlobalTheme, List[str]] = {
    GlobalTheme.ENERGY_OIL: ["reuters.com", "eia.gov", "oilprice.com", "opec.org", "ft.com"],
    GlobalTheme.POWER_GRID: ["reuters.com", "datacenterdynamics.com", "energy.gov", "ft.com"],
    GlobalTheme.AI_RACE: ["reuters.com", "apnews.com", "semianalysis.com", "bis.gov", "ft.com"],
    GlobalTheme.BIOPHARMA_GENE: ["endpts.com", "statnews.com", "fiercebiotech.com", "fiercepharma.com", "nature.com", "fda.gov", "reuters.com"],
    GlobalTheme.GEOPOLITICS: ["reuters.com", "apnews.com", "ft.com", "bloomberg.com"],
}


def build_tavily_global_payload(
    query: str,
    theme: Optional[GlobalTheme] = None,
    override_domains: Optional[List[str]] = None,
    max_results: Optional[int] = None,
) -> Dict[str, object]:
    """构造海外权威源专用 Tavily 请求体（与原版 fetch_news.py 的 zh-cn 完全隔离）。"""
    domains_raw = os.getenv("GLOBAL_TAVILY_INCLUDE_DOMAINS", "").strip()
    env_domains = [d.strip() for d in domains_raw.split(",") if d.strip()]

    if override_domains is not None:
        include_domains = override_domains
    elif env_domains:
        include_domains = env_domains
    elif theme is not None and theme in THEME_AUTHORITY_DOMAINS:
        include_domains = THEME_AUTHORITY_DOMAINS[theme]
    else:
        include_domains = []

    body: Dict[str, object] = {
        "api_key": os.getenv("SEARCH_API_KEY", "").strip(),
        "query": query,
        "topic": "news",
        "time_range": os.getenv("GLOBAL_TAVILY_TIME_RANGE", "day").strip() or "day",
        "max_results": int(max_results if max_results is not None else os.getenv("GLOBAL_TAVILY_MAX_RESULTS", "5")),
        "include_raw_content": False,
    }
    lang = os.getenv("GLOBAL_TAVILY_LANGUAGE", "en").strip()
    if lang:
        body["language"] = lang
    if include_domains:
        body["include_domains"] = include_domains
    return body


def search_global_news(
    query: str,
    theme: Optional[GlobalTheme] = None,
    override_domains: Optional[List[str]] = None,
    max_results: Optional[int] = None,
    timeout: int = 15,
) -> List[str]:
    """调用 Tavily 检索海外权威源新闻摘要；未配置 SEARCH_API_KEY 时安全返回空列表。"""
    api_key = os.getenv("SEARCH_API_KEY", "").strip()
    if not api_key:
        return []

    payload = build_tavily_global_payload(
        query=query,
        theme=theme,
        override_domains=override_domains,
        max_results=max_results,
    )
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    return [
        f"[{item.get('url', '')}] {item.get('title', '')}: {item.get('content', '')}"
        for item in data.get("results", [])
    ]


def fetch_trigger_news(trigger: GlobalTriggerEvent, max_queries: int = 2) -> List[str]:
    """针对风向标异动事件，按建议关键词自动检索海外权威源摘要。"""
    snippets: List[str] = []
    for q in trigger.suggested_queries[:max_queries]:
        snippets.extend(search_global_news(q, theme=trigger.theme))
    return snippets


THEME_PROACTIVE_QUERIES: Dict[GlobalTheme, List[str]] = {
    GlobalTheme.GEOPOLITICS: [
        "Iran Israel Russia Ukraine tariff sanctions Fed rate geopolitical escalation",
    ],
    GlobalTheme.ENERGY_OIL: [
        "OPEC crude oil LNG Hormuz tanker freight supply disruption",
    ],
    GlobalTheme.AI_RACE: [
        "AI semiconductor chip export control Nvidia OpenAI robotics world model",
    ],
    GlobalTheme.POWER_GRID: [
        "AI data center power grid transformer nuclear electricity shortage",
    ],
    GlobalTheme.BIOPHARMA_GENE: [
        "FDA breakthrough approval gene editing biopharma clinical trial",
    ],
}


def fetch_proactive_macro_news(theme: GlobalTheme, max_results: int = 5) -> List[str]:
    """主动按全球主线抓取权威新闻，不依赖标的暴涨暴跌后再滞后检索。"""
    queries = THEME_PROACTIVE_QUERIES.get(theme) or []
    snippets: List[str] = []
    for q in queries:
        snippets.extend(search_global_news(q, theme=theme, max_results=max_results))
    return snippets
