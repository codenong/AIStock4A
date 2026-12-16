"""
Stage 65: 全市场高性价比漏斗扫描器 (Market Value & Odds Screener)
独立模块，不影响现有 TopDown 主流程。
三层漏斗架构：
1. 第一层（5秒批量初筛）：东财全市场列表接口拉取 A 股现价、PE、PB、总市值、成交额、所属行业，
   剔除 ST 与低流动性微盘股，按行业分桶均衡初筛出 Top N（默认 180 只）；
2. 第二层（限速精算估值与排雷）：调用 valuation_engine 逐只精算赔率、20日均额、单季环比、负债与解禁雷；
3. 第三层（AI 景气边际验证）：对最终高性价比 Top 15 结合近期公告/新闻判断“未来是否在变好”。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field

from datasource.global_market_fetcher import OpenAICompatibleLLMClient, normalize_ashare_code
from datasource.global_signals import GlobalTheme, search_global_news
from datasource.valuation_engine import (
    evaluate_stock_valuation,
    fetch_eastmoney_risk_notices,
    infer_valuation_model,
)

SCREENER_SYSTEM_PROMPT = """你是A股买方基本面与周期研究员。
针对已经通过定量估值与排雷筛选出的“高性价比（高赔率）候选股”，结合其最新公告/新闻线索，判断其【未来1~2个季度基本面是否在变好】。
必须严格输出 JSON 对象：
{
  "items": [
    {
      "code": "股票代码（与输入一致，如 sh600546）",
      "outlook": "边际变好 | 走平筑底 | 边际恶化",
      "cheap_reason": "一句话说明当前便宜的原因（如周期底部/情绪错杀/行业未出清折价）",
      "summary": "一句话判断未来1~2个季度景气度变化及核心观察点"
    }
  ]
}"""


class ScreenerOutlookItem(BaseModel):
    code: str
    outlook: str
    cheap_reason: str = ""
    summary: str = ""


class ScreenerOutlookOutput(BaseModel):
    items: List[ScreenerOutlookItem] = Field(default_factory=list)


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "-" or val == "":
        return None
    try:
        return float(val)
    except Exception:
        return None


def fetch_ashare_market_snapshot_list(
    *,
    max_pages: int = 60,
    page_size: int = 100,
    timeout: float = 8.0,
    pause_sec: float = 0.10,
) -> List[Dict[str, Any]]:
    """通过东财全市场列表接口分页拉取 A 股现价、PE、PB、总市值、成交额、换手率与所属行业。"""
    rows: List[Dict[str, Any]] = []
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Referer": "https://quote.eastmoney.com/",
    }
    for pn in range(1, max_pages + 1):
        params = urllib.parse.urlencode(
            {
                "pn": str(pn),
                "pz": str(page_size),
                "po": "1",
                "np": "1",
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": "2",
                "invt": "2",
                "fid": "f6",
                "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
                "fields": "f2,f6,f8,f9,f12,f14,f20,f23,f100",
            }
        )
        url = f"https://push2.eastmoney.com/api/qt/clist/get?{params}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            diff = (raw.get("data") or {}).get("diff") or []
            if not diff:
                break
            for d in diff:
                code = normalize_ashare_code(str(d.get("f12") or ""))
                name = str(d.get("f14") or "").strip()
                price = _to_float(d.get("f2"))
                mv_raw = _to_float(d.get("f20"))
                amt_raw = _to_float(d.get("f6"))
                if not code or not name or not price or price <= 0:
                    continue
                rows.append(
                    {
                        "code": code,
                        "name": name,
                        "industry": str(d.get("f100") or "").strip(),
                        "price": round(price, 2),
                        "pe_ttm": _to_float(d.get("f9")),
                        "pb": _to_float(d.get("f23")),
                        "total_mv_yi": round(mv_raw / 1e8, 2) if mv_raw else 0.0,
                        "amount_yi": round(amt_raw / 1e8, 3) if amt_raw else 0.0,
                        "turnover_pct": _to_float(d.get("f8")) or 0.0,
                    }
                )
            if len(diff) < page_size:
                break
            if pause_sec > 0:
                time.sleep(pause_sec)
        except Exception as exc:
            print(f"[WARN] 东财全市场列表第 {pn} 页拉取失败: {exc}", file=sys.stderr)
            break
    return rows


def prefilter_market_candidates(
    rows: List[Dict[str, Any]],
    *,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 0.8,
    max_per_industry: int = 8,
    max_candidates: int = 180,
) -> List[Dict[str, Any]]:
    """
    第一层漏斗：按大资金市值与流动性门槛过滤，按真实行业匹配估值模型，
    并在各行业内均衡挑选估值初步偏低的目标（避免单一板块挤占全部名额）。
    """
    scored: List[Dict[str, Any]] = []
    for r in rows:
        name = str(r.get("name") or "")
        if "ST" in name.upper() or "退" in name:
            continue
        mv = float(r.get("total_mv_yi") or 0.0)
        amt = float(r.get("amount_yi") or 0.0)
        if mv < min_mv_yi or amt < min_amount_yi:
            continue
        ind = str(r.get("industry") or "")
        model = infer_valuation_model(ind)
        pb = _to_float(r.get("pb"))
        pe = _to_float(r.get("pe_ttm"))

        # 初步便宜度打分（越大越便宜）
        cheap_score = 0.0
        if model == "dividend":
            if pb is None or pb <= 0 or pe is None or pe <= 0 or pe > 25:
                continue
            cheap_score = (2.0 / max(0.3, pb)) * 50.0 + (15.0 / max(3.0, pe)) * 30.0
        elif model == "cyclical":
            if pb is None or pb <= 0 or pb > 4.0:
                continue
            cheap_score = (2.5 / max(0.35, pb)) * 60.0 + (10.0 if (pe and 0 < pe <= 15) else 0.0)
        else:  # growth
            if pe is None or pe <= 0 or pe > 38.0:
                continue
            cheap_score = (30.0 / max(5.0, pe)) * 60.0 + (10.0 if (pb and 0 < pb <= 4.0) else 0.0)

        item = dict(r)
        item["valuation_model"] = model
        item["prelim_score"] = round(cheap_score, 2)
        scored.append(item)

    scored.sort(key=lambda x: x["prelim_score"], reverse=True)

    # 按行业限额配比，保证多行业均衡覆盖
    by_ind_count: Dict[str, int] = {}
    selected: List[Dict[str, Any]] = []
    overflow: List[Dict[str, Any]] = []
    for item in scored:
        ind_key = item.get("industry") or "其他"
        cnt = by_ind_count.get(ind_key, 0)
        if cnt < max_per_industry:
            selected.append(item)
            by_ind_count[ind_key] = cnt + 1
            if len(selected) >= max_candidates:
                return selected
        else:
            overflow.append(item)

    for item in overflow:
        if len(selected) >= max_candidates:
            break
        selected.append(item)
    return selected


def run_market_screener(
    *,
    data_root: Optional[Path] = None,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 0.8,
    max_candidates: int = 180,
    top_n: int = 25,
    top_llm: int = 15,
    use_llm: bool = True,
    snapshot_list_fetcher: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    evaluator_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    debug: bool = False,
) -> Dict[str, Any]:
    """执行三层全市场性价比扫描并落盘至 data/topdown/market_screener.json。"""
    t0 = time.monotonic()
    raw_list = snapshot_list_fetcher() if snapshot_list_fetcher else fetch_ashare_market_snapshot_list()
    prefiltered = prefilter_market_candidates(
        raw_list,
        min_mv_yi=min_mv_yi,
        min_amount_yi=min_amount_yi,
        max_candidates=max_candidates,
    )
    if debug:
        print(
            f"[DEBUG] 全市场初筛完成: 全市场 {len(raw_list)} 只 -> 候选 {len(prefiltered)} 只",
            file=sys.stderr,
        )

    eval_fn = evaluator_fn or evaluate_stock_valuation
    passed: List[Dict[str, Any]] = []
    for idx, cand in enumerate(prefiltered):
        try:
            val = eval_fn(
                cand["code"],
                sector_or_theme=cand.get("industry") or "",
                name=cand.get("name") or "",
            )
            if not val:
                continue
            if val.get("st_risk_level") == "HIGH":
                continue
            if val.get("liquidity_tier") == "LOW":
                continue
            if val.get("odds_tier") == "NO_FLOOR":
                continue

            warnings = val.get("risk_warnings") or []
            has_severe_warn = any(
                k in w for w in warnings for k in ("单季盈利环比失速", "单季盈利转亏", "近期巨额解禁", "净资产较2年内高点缩水")
            )
            odds = val.get("odds")
            tier = val.get("odds_tier")
            qualifies = (
                tier in ("HIGH_ODDS", "MEDIUM_ODDS", "BELOW_FLOOR_STABLE", "BOOM_PB_DISTORTED")
                and (odds is None or float(odds) >= 1.5 or tier in ("BELOW_FLOOR_STABLE", "BOOM_PB_DISTORTED"))
            )
            if not qualifies:
                continue

            passed.append(
                {
                    "code": val["code"],
                    "name": val.get("name") or cand["name"],
                    "industry": cand.get("industry") or "",
                    "valuation_model": val.get("valuation_model") or cand["valuation_model"],
                    "total_mv_yi": val.get("total_mv_yi") or cand.get("total_mv_yi"),
                    "avg_amount_20d_yi": val.get("avg_amount_20d_yi") or cand.get("amount_yi"),
                    "liquidity_tier": val.get("liquidity_tier") or "MEDIUM",
                    "price": val.get("price"),
                    "floor_price": val.get("floor_price"),
                    "mid_price": val.get("mid_price"),
                    "downside_pct": val.get("downside_pct"),
                    "upside_pct": val.get("upside_pct"),
                    "odds": odds,
                    "odds_tier": tier,
                    "odds_label": val.get("odds_label"),
                    "rank_score": float(val.get("rank_score") or 0.0),
                    "pe_ttm": val.get("pe_ttm"),
                    "pb": val.get("pb"),
                    "dividend_yield_pct": val.get("dividend_yield_pct"),
                    "anchor_note": val.get("anchor_note") or "",
                    "risk_warnings": warnings,
                    "has_severe_warn": has_severe_warn,
                    "outlook": "",
                    "cheap_reason": "",
                    "outlook_summary": "",
                }
            )
        except Exception as exc:
            if debug:
                print(f"[WARN] 精算 {cand.get('code')} 失败: {exc}", file=sys.stderr)

    # 无严重财务预警的排在前面，组内按 rank_score 降序
    passed.sort(key=lambda x: (not x["has_severe_warn"], x["rank_score"]), reverse=True)
    top_items = passed[:top_n]

    # 第三层：对 Top N 洁净标的做“未来是否在变好” AI 验证
    llm = llm_client or OpenAICompatibleLLMClient()
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    if use_llm and llm.available and top_items:
        llm_targets = top_items[:top_llm]
        ctx_list: List[Dict[str, Any]] = []
        for it in llm_targets:
            notices = []
            try:
                notices = [f"[{n.get('date','')}] {n.get('title','')}" for n in (nf(it["code"]) or [])[:5]]
            except Exception:
                pass
            news_snips = []
            try:
                news_snips = search_global_news(f"{it['name']} {it['industry']} earnings outlook", theme=GlobalTheme.AI_RACE, max_results=2)
            except Exception:
                pass
            ctx_list.append(
                {
                    "code": it["code"],
                    "name": it["name"],
                    "industry": it["industry"],
                    "price": it["price"],
                    "odds": it["odds"],
                    "odds_label": it["odds_label"],
                    "pe_ttm": it["pe_ttm"],
                    "pb": it["pb"],
                    "dividend_yield_pct": it["dividend_yield_pct"],
                    "risk_warnings": it["risk_warnings"],
                    "recent_notices": notices,
                    "news_snippets": [s[:160] for s in news_snips[:2]],
                }
            )
        try:
            user_prompt = json.dumps({"candidates": ctx_list}, ensure_ascii=False, indent=2)
            if hasattr(llm, "chat_and_validate"):
                out: ScreenerOutlookOutput = llm.chat_and_validate(
                    SCREENER_SYSTEM_PROMPT,
                    user_prompt,
                    ScreenerOutlookOutput.model_validate_json,
                    max_retries=1,
                    tag="screener:outlook",
                )
            else:
                out = ScreenerOutlookOutput.model_validate_json(llm.chat_json(SCREENER_SYSTEM_PROMPT, user_prompt))
            out_map = {normalize_ashare_code(x.code) or x.code: x for x in out.items}
            for it in top_items:
                o = out_map.get(it["code"])
                if o:
                    it["outlook"] = o.outlook
                    it["cheap_reason"] = o.cheap_reason
                    it["outlook_summary"] = o.summary
        except Exception as exc:
            print(f"[WARN] 全市场筛选 AI 景气边际验证失败: {exc}", file=sys.stderr)

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "scanned_total": len(raw_list),
        "prefiltered_count": len(prefiltered),
        "qualified_count": len(passed),
        "items": top_items,
    }
    if data_root is not None:
        out_path = Path(data_root) / "topdown" / "market_screener.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
