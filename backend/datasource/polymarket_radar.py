"""
Stage 21: Polymarket 世界级高影响事件雷达 (Polymarket World Radar)
只关注必定影响世界秩序、地缘政治、能源、宏观政策或技术格局的重大事件（过滤体育/娱乐/币价短线噪音），
收集背景信息并沿用“由大到小”产业链契约做前瞻情景预案分析。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from contracts.chain_contract import (
    CHAIN_SYSTEM_PROMPT,
    ChainAnalysisOutput,
    build_chain_prompt,
    parse_and_validate_chain_output,
)
from datasource.global_market_fetcher import OpenAICompatibleLLMClient, _build_quote_opener
from datasource.global_signals import GlobalTheme, GlobalTriggerEvent, fetch_trigger_news

GAMMA_EVENTS_URL = (
    "https://gamma-api.polymarket.com/events"
    "?closed=false&active=true&order=volume24hr&ascending=false&limit=35"
)

# 过滤体育、娱乐、加密币价短赌等与实体经济无关的噪音事件
_NOISE_KEYWORDS = (
    "nba", "nfl", "nhl", "mlb", "ufc", "soccer", "premier league", "champions league",
    "oscars", "grammy", "taylor swift", "mrbeast", "bitcoin price", "ethereum price",
    "solana price", "dogecoin", "super bowl", "world cup", "tennis", "f1 ",
)

# 映射到五大全球主线的世界级事件关键词
_WORLD_THEME_RULES = [
    (GlobalTheme.GEOPOLITICS, ("iran", "israel", "russia", "ukraine", "china", "taiwan", "tariff", "war", "ceasefire", "nato", "trump", "fed ", "recession", "maduro", "venezuela", "sanction")),
    (GlobalTheme.ENERGY_OIL, ("oil", "opec", "hormuz", "crude", "gas", "energy", "lng")),
    (GlobalTheme.AI_RACE, ("openai", "ai ", "artificial intelligence", "nvidia", "semiconductor", "chip", "export control")),
    (GlobalTheme.POWER_GRID, ("nuclear", "grid", "power", "electricity", "data center")),
    (GlobalTheme.BIOPHARMA_GENE, ("fda", "bird flu", "pandemic", "crispr", "biotech", "vaccine")),
]


@dataclass
class PolymarketWorldEvent:
    event_id: str
    title: str
    slug: str
    theme: str
    yes_probability: float
    volume_24h: float
    total_volume: float
    end_date: str
    url: str


import re as _re

def _classify_world_theme(text: str) -> Optional[GlobalTheme]:
    low = text.lower()
    if any(_re.search(rf"\b{_re.escape(n.strip())}\b", low) for n in _NOISE_KEYWORDS):
        return None
    for theme, kws in _WORLD_THEME_RULES:
        if any(_re.search(rf"\b{_re.escape(kw.strip())}\b", low) for kw in kws):
            return theme
    return None


def parse_polymarket_events(
    raw_events: List[Dict[str, Any]],
    min_volume_24h: float = 20_000.0,
    max_items: int = 3,
) -> List[PolymarketWorldEvent]:
    selected: List[PolymarketWorldEvent] = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        title = str(ev.get("title") or "").strip()
        desc = str(ev.get("description") or "")
        theme = _classify_world_theme(f"{title} {desc}")
        if theme is None:
            continue
        vol24 = float(ev.get("volume24hr") or 0.0)
        total_vol = float(ev.get("volume") or 0.0)
        if vol24 < min_volume_24h and total_vol < min_volume_24h * 10:
            continue

        # 提取主市场 Yes 概率
        yes_prob = 0.5
        markets = ev.get("markets") or []
        if markets and isinstance(markets[0], dict):
            raw_prices = markets[0].get("outcomePrices")
            try:
                prices = json.loads(raw_prices) if isinstance(raw_prices, str) else raw_prices
                if isinstance(prices, list) and prices:
                    yes_prob = round(float(prices[0]), 3)
            except Exception:
                pass

        slug = str(ev.get("slug") or "")
        selected.append(
            PolymarketWorldEvent(
                event_id=str(ev.get("id") or slug or title[:24]),
                title=title,
                slug=slug,
                theme=theme.value,
                yes_probability=yes_prob,
                volume_24h=round(vol24, 1),
                total_volume=round(total_vol, 1),
                end_date=str(ev.get("endDate") or "")[:10],
                url=f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com",
            )
        )
    selected.sort(key=lambda x: x.volume_24h, reverse=True)
    return selected[:max_items]


def get_polymarket_max_items(default: int = 5) -> int:
    """读取环境变量 POLYMARKET_MAX_ITEMS（默认 5 条，安全范围 1~15）。"""
    raw = os.getenv("POLYMARKET_MAX_ITEMS", "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return max(1, min(15, val))
    except Exception:
        return default


class PolymarketWorldRadar:
    """拉取 Polymarket 高成交世界级事件，并输出由大到小前瞻预案分析。"""

    def __init__(self, proxy_url: Optional[str] = None) -> None:
        self.opener = _build_quote_opener(proxy_url)

    def fetch_world_events(self, max_items: Optional[int] = None) -> List[PolymarketWorldEvent]:
        limit = max_items if max_items is not None else get_polymarket_max_items()
        req = urllib.request.Request(
            GAMMA_EVENTS_URL,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        with self.opener.open(req, timeout=12) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        if not isinstance(raw, list):
            return []
        return parse_polymarket_events(raw, max_items=limit)

    def build_scenario_plans(
        self,
        *,
        date: str,
        llm_client: Optional[OpenAICompatibleLLMClient] = None,
        events: Optional[List[PolymarketWorldEvent]] = None,
        max_items: Optional[int] = None,
        debug: bool = False,
    ) -> List[Dict[str, Any]]:
        enabled = os.getenv("POLYMARKET_RADAR_ENABLED", "1").strip().lower() not in ("0", "false", "no")
        if not enabled and events is None:
            return []

        limit = max_items if max_items is not None else get_polymarket_max_items()
        llm = llm_client or OpenAICompatibleLLMClient()
        try:
            world_events = events if events is not None else self.fetch_world_events(max_items=limit)
        except Exception as exc:
            print(f"[WARN] 拉取 Polymarket 世界事件失败（已跳过）: {exc}", file=sys.stderr)
            return []

        if debug:
            print(f"[DEBUG] Polymarket 世界级事件筛选完成: {len(world_events)} 个 (上限 {limit})", file=sys.stderr)

        plans: List[Dict[str, Any]] = []
        for ev in world_events[:limit]:
            trig = GlobalTriggerEvent(
                symbol=f"PM:{ev.event_id}",
                name=f"Polymarket世界事件({ev.title})",
                theme=GlobalTheme(ev.theme),
                date=date,
                close=ev.yes_probability,
                daily_return_pct=0.0,
                range_vs_atr=1.0,
                vol_ratio=1.0,
                direction="UP" if ev.yes_probability >= 0.5 else "DOWN",
                trigger_reasons=[
                    f"Polymarket 隐含概率 {ev.yes_probability * 100:.1f}%",
                    f"24h 成交额 ${ev.volume_24h:,.0f}",
                ],
                strength_score=min(100.0, round(ev.yes_probability * 100.0, 1)),
                suggested_queries=[ev.title],
            )
            snippets: List[str] = []
            try:
                snippets = fetch_trigger_news(trig, max_queries=1)
            except Exception:
                pass

            if not llm.available:
                plans.append({"event": asdict(ev), "analysis": None})
                continue

            try:
                prompt = (
                    "【情景预案分析模式】以下是 Polymarket 上高成交量的世界级重大事件，"
                    "请你按由大到小（世界/能源/生产力影响深度 -> 核心行业 -> 产业链及强周期供需出清评估）给出前瞻预案分析。\n\n"
                    + build_chain_prompt(trig, snippets)
                )
                if hasattr(llm, "chat_and_validate"):
                    parsed: ChainAnalysisOutput = llm.chat_and_validate(
                        CHAIN_SYSTEM_PROMPT,
                        prompt,
                        parse_and_validate_chain_output,
                        max_retries=2,
                        tag=f"polymarket:{ev.theme}:{ev.event_id}",
                    )
                else:
                    parsed = parse_and_validate_chain_output(llm.chat_json(CHAIN_SYSTEM_PROMPT, prompt))
                parsed.source_type = "polymarket_scenario"
                plans.append({"event": asdict(ev), "analysis": parsed.model_dump(mode="json")})
            except Exception as exc:
                print(f"[WARN] Polymarket 情景预案推演 {ev.title[:30]} 失败: {exc}", file=sys.stderr)
                plans.append({"event": asdict(ev), "analysis": None})
        return plans


_RISK_CONTRACT_KEYWORDS = (
    "default",
    "recession",
    "bankrupt",
    "crash",
    "blockade",
    "war",
    "strike",
    "tariff",
    "ban",
    "shutdown",
    "crisis",
    "sanction",
)


def is_risk_contract(title: str) -> bool:
    low = (title or "").lower()
    return any(kw in low for kw in _RISK_CONTRACT_KEYWORDS)


def evaluate_polymarket_inflections(
    plans: List[Dict[str, Any]],
    history_path: Path,
    *,
    date: str,
    high_threshold: float = 0.15,
    clear_threshold: float = 0.03,
    jump_threshold: float = 0.05,
    persist: bool = True,
) -> Dict[str, Any]:
    """
    Stage 40: 跟踪 Polymarket 风险合约隐含概率的历史拐点：
    - 风险升级 (ESCALATED): 风险合约概率 >= 15% 或 较上次跃升 >= +5%
    - 警报解除 (CLEARED): 曾报警的风险合约回落至 < 3%
    返回 {"escalated": [...], "cleared": [...], "active_high_risk_themes": {theme: max_prob}}
    """
    history: Dict[str, Dict[str, Any]] = {}
    if history_path.exists():
        try:
            loaded = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                history = loaded
        except Exception:
            history = {}

    escalated: List[Dict[str, Any]] = []
    cleared: List[Dict[str, Any]] = []
    active_high_risk_themes: Dict[str, float] = {}

    for item in plans:
        ev = item.get("event")
        if not isinstance(ev, dict):
            continue
        eid = str(ev.get("event_id") or ev.get("slug") or ev.get("title") or "")
        title = str(ev.get("title") or "")
        theme = str(ev.get("theme") or "")
        prob = float(ev.get("yes_probability") or 0.0)
        if not eid:
            continue

        prev_rec = history.get(eid) or {}
        prev_prob = prev_rec.get("prev_prob")
        was_alerted = bool(prev_rec.get("alerted", False))
        delta = round(prob - float(prev_prob), 4) if prev_prob is not None else None
        ev["prob_delta"] = delta

        risk_flag = is_risk_contract(title)
        status = "NORMAL"
        now_alerted = was_alerted

        if risk_flag:
            jumped = delta is not None and delta >= jump_threshold
            if prob >= high_threshold or jumped:
                status = "ESCALATED"
                now_alerted = True
                escalated.append(
                    {
                        "event_id": eid,
                        "title": title,
                        "theme": theme,
                        "prob": prob,
                        "delta": delta,
                    }
                )
            elif was_alerted and prob < clear_threshold:
                status = "CLEARED"
                now_alerted = False
                cleared.append(
                    {
                        "event_id": eid,
                        "title": title,
                        "theme": theme,
                        "prob": prob,
                        "delta": delta,
                    }
                )
            elif was_alerted:
                status = "WATCHING"

            if prob >= high_threshold and theme:
                active_high_risk_themes[theme] = max(active_high_risk_themes.get(theme, 0.0), prob)

        ev["alert_status"] = status
        history[eid] = {
            "title": title,
            "theme": theme,
            "prev_prob": prob,
            "alerted": now_alerted,
            "updated_at": date,
        }

    if persist and plans:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "escalated": escalated,
        "cleared": cleared,
        "active_high_risk_themes": active_high_risk_themes,
    }
