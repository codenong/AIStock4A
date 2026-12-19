"""
Stage 86: 双优交集筛选与统一买方 LLM 复核模块 (Intersection Screener)
完全解耦于 market_screener（纯定量性价比池）和 quality_screener（纯定量好公司池）：
- 仅读取 data/topdown/market_screener.json 与 quality_screener.json 的完整合格池 (qualified_items)
- 计算初步交集后，仅对交集标的发起 **1 次** 买方 LLM 深度复核（大幅省 token 与耗时）
- 自动剔除 `淘汰 / 伪增长 / 边际恶化` 标的，按 `核心优质 -> 双池交集 -> 未降档优先 -> 质量分降序` 输出
- 落盘至 data/topdown/screener_intersection.json
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from datasource.global_market_fetcher import OpenAICompatibleLLMClient, normalize_ashare_code
from datasource.global_signals import GlobalTheme, search_global_news
from datasource.composite_screener import merge_intersection_pools
from datasource.market_screener import get_screener_top_llm
from datasource.quality_screener import (
    QUALITY_SYSTEM_PROMPT,
    QualityCheckOutput,
)
from datasource.valuation_engine import fetch_eastmoney_risk_notices


def _load_pool_items(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
        return data.get("qualified_items") or data.get("items") or []
    except Exception:
        return []


def run_intersection_screener(
    *,
    data_root: Optional[Path] = None,
    use_llm: bool = True,
    top_llm: Optional[int] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    debug: bool = False,
) -> Dict[str, Any]:
    """
    独立执行“好公司 × 性价比”交集计算，并仅对交集标的调用 1 次买方 LLM 复核与淘汰。
    """
    if top_llm is None:
        top_llm = get_screener_top_llm()
    t0 = time.monotonic()

    if data_root is None:
        return {"updated_at": "", "prelim_count": 0, "llm_reviewed_count": 0, "count": 0, "items": []}

    td_dir = Path(data_root) / "topdown"
    q_items = _load_pool_items(td_dir / "quality_screener.json")
    v_items = _load_pool_items(td_dir / "market_screener.json")
    v_map = {str(x.get("code") or ""): x for x in v_items if x.get("code")}

    prelim: List[Dict[str, Any]] = []
    for q in q_items:
        code = str(q.get("code") or "")
        if not code:
            continue
        v = v_map.get(code)
        odds = q.get("odds") if q.get("odds") is not None else (v.get("odds") if v else None)
        tier = q.get("odds_tier") or (v.get("odds_tier") if v else None)
        value_qualified = bool(v) or (
            tier in ("HIGH_ODDS", "MEDIUM_ODDS", "BELOW_FLOOR_STABLE")
            and (odds is None or float(odds) >= 1.5 or tier == "BELOW_FLOOR_STABLE")
        )
        if not value_qualified:
            continue

        price = q.get("price") or (v.get("price") if v else None)
        floor_p = q.get("floor_price") or (v.get("floor_price") if v else None)
        mid_p = q.get("mid_price") or (v.get("mid_price") if v else None)
        grid_note = ""
        if price and floor_p:
            grid_note = f"左侧网格区间 [{floor_p} ~ {price}] · 目标中枢 {mid_p or '-'} · 跌破 {floor_p} 且环比失速时止损"

        prelim.append(
            {
                "code": code,
                "name": q.get("name") or (v.get("name") if v else ""),
                "industry": q.get("industry") or (v.get("industry") if v else ""),
                "match_type": "双池交集" if v else "好公司+高性价比",
                "in_both_pools": bool(v),
                "price": price,
                "floor_price": floor_p,
                "mid_price": mid_p,
                "odds": odds,
                "odds_tier": tier,
                "odds_label": q.get("odds_label") or (v.get("odds_label") if v else ""),
                "implied_roe_pct": q.get("implied_roe_pct"),
                "actual_roe_pct": q.get("actual_roe_pct"),
                "yoy_profit_growth_pct": q.get("yoy_profit_growth_pct"),
                "growth_decelerating": bool(q.get("growth_decelerating")),
                "growth_decel_note": q.get("growth_decel_note") or "",
                "debt_ratio": q.get("debt_ratio"),
                "quality_score": q.get("quality_score"),
                "quality_tier": q.get("quality_tier") or "",
                "moat_logic": q.get("moat_logic") or "",
                "profit_purity": q.get("profit_purity") or "",
                "value_outlook": (v.get("outlook") if v else "") or "",
                "avg_amount_20d_yi": q.get("avg_amount_20d_yi") or (v.get("avg_amount_20d_yi") if v else None),
                "vol_ratio_5_20": q.get("vol_ratio_5_20") or (v.get("vol_ratio_5_20") if v else None),
                "pe_ttm": q.get("pe_ttm") or (v.get("pe_ttm") if v else None),
                "pb": q.get("pb") or (v.get("pb") if v else None),
                "grid_note": grid_note,
            }
        )

    if debug:
        print(
            f"[DEBUG] 交集初筛: 好公司池 {len(q_items)} 只 × 性价比池 {len(v_items)} 只 -> 初步交集 {len(prelim)} 只",
            file=sys.stderr,
        )

    # 仅对初步交集标的调用 1 次买方 LLM 复核
    llm_reviewed_count = 0
    llm = llm_client or OpenAICompatibleLLMClient()
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    if use_llm and llm.available and prelim:
        targets = prelim[:top_llm]
        llm_reviewed_count = len(targets)
        ctx_list: List[Dict[str, Any]] = []
        for it in targets:
            notices = []
            try:
                notices = [f"[{n.get('date','')}] {n.get('title','')}" for n in (nf(it["code"]) or [])[:5]]
            except Exception:
                pass
            news_snips = []
            try:
                news_snips = search_global_news(f"{it['name']} 业绩 预期差 减持 风险", theme=GlobalTheme.AI_RACE, max_results=3)
            except Exception:
                pass
            ctx_list.append(
                {
                    "code": it["code"],
                    "name": it["name"],
                    "industry": it["industry"],
                    "price": it.get("price"),
                    "floor_price": it.get("floor_price"),
                    "mid_price": it.get("mid_price"),
                    "odds": it.get("odds"),
                    "odds_tier": it.get("odds_tier"),
                    "avg_amount_20d_yi": it.get("avg_amount_20d_yi"),
                    "vol_ratio_5_20": it.get("vol_ratio_5_20"),
                    "implied_roe_pct": it.get("implied_roe_pct"),
                    "actual_roe_pct": it.get("actual_roe_pct"),
                    "yoy_profit_growth_pct": it.get("yoy_profit_growth_pct"),
                    "growth_decel_note": it.get("growth_decel_note") or "",
                    "debt_ratio": it.get("debt_ratio"),
                    "pe_ttm": it.get("pe_ttm"),
                    "pb": it.get("pb"),
                    "recent_notices": notices,
                    "news_snippets": [s[:200] for s in news_snips[:3]],
                }
            )
        try:
            user_prompt = json.dumps({"candidates": ctx_list}, ensure_ascii=False, indent=2)
            if hasattr(llm, "chat_and_validate"):
                out: QualityCheckOutput = llm.chat_and_validate(
                    QUALITY_SYSTEM_PROMPT,
                    user_prompt,
                    QualityCheckOutput.model_validate_json,
                    max_retries=1,
                    tag="intersection:review",
                )
            else:
                out = QualityCheckOutput.model_validate_json(llm.chat_json(QUALITY_SYSTEM_PROMPT, user_prompt))
            out_map = {normalize_ashare_code(x.code) or x.code: x for x in out.items}
            for it in prelim:
                o = out_map.get(it["code"])
                if o:
                    it["quality_tier"] = o.quality_tier
                    it["moat_logic"] = o.moat_logic
                    it["profit_purity"] = o.profit_purity
        except Exception as exc:
            print(f"[WARN] 双优交集 AI 复核失败: {exc}", file=sys.stderr)

    # 自动剔除 AI 判定为“淘汰 / 伪增长 / 边际恶化”的标的
    final_items = [
        x
        for x in prelim
        if x.get("quality_tier") not in ("淘汰", "伪增长")
        and x.get("value_outlook") != "边际恶化"
    ]
    final_items.sort(
        key=lambda x: (
            x.get("quality_tier") == "核心优质",
            x["in_both_pools"],
            not bool(x.get("growth_decelerating")),
            float(x.get("quality_score") or 0.0),
        ),
        reverse=True,
    )

    saved_items, pool_3m, pool_6m = merge_intersection_pools(td_dir, final_items)
    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "prelim_count": len(prelim),
        "llm_reviewed_count": llm_reviewed_count,
        "pruned_count": len(prelim) - len(final_items),
        "count": len(saved_items),
        "pool_3m_count": len(pool_3m),
        "pool_6m_count": len(pool_6m),
        "items": saved_items,
        "pool_3m": pool_3m,
        "pool_6m": pool_6m,
    }
    out_path = td_dir / "screener_intersection.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
