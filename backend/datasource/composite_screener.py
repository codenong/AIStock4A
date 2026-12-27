"""
Stage 91: 三赛道连续打分 + 偏科惩罚均衡选股引擎 (Composite Screener)
彻底替代脆弱的布尔硬门槛，实现“红利安全垫 / 质量成长 / 周期反转”三赛道公平竞争：
1. 硬排雷红线（只留 6 类绝不妥协的真雷）：
   - ST / 退市高危
   - 银行 / 金融 / 保险 / 证券 / 信托
   - 极低流动性（20日均额 < 0.3 亿）
   - 单季盈利环比暴雷（<= -40%）或转亏
   - 未来 60 天巨额解禁（>= 10%）
   - 近 2 年净资产（BPS）大幅缩水（> 25%）
2. 连续 0~100 三维打分：
   - quality_score (Q): 按赛道自适应（growth / dividend / cyclical）
   - value_score   (V): 优先采用 Baostock 真实历史 peTTM / pbMRQ 分位 + 赔率 + 股息安全垫
   - flow_score    (F): 20日均额 + 换手率 + 5/20日量比（低换手适当扣分但不杀头）
3. 均衡综合分（偏科惩罚）：
   total_score = 0.45 * Q + 0.40 * V + 0.15 * F - 0.15 * |Q - V|
4. 唯一 1 次买方 LLM 复核：按 total_score 取 Top SCREENER_TOP_LLM（默认 30）送审，
   剔除 `淘汰 / 伪增长`，结果落盘至 data/topdown/screener_intersection.json。
"""

from __future__ import annotations

import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from datasource.global_market_fetcher import OpenAICompatibleLLMClient, normalize_ashare_code
from datasource.stock_risk_news import search_stock_risk_news
from datasource.market_screener import (
    _is_excluded_financial,
    _is_premarket_zero_volume,
    _load_or_fetch_snapshot_list,
    _to_float,
    get_screener_max_per_industry,
    get_screener_top_llm,
)
from datasource.quality_screener import (
    QUALITY_SYSTEM_PROMPT,
    QualityCheckOutput,
    _annualize_roe_pct,
    _detect_growth_deceleration,
    _yoy_for_report_date,
)
from datasource.valuation_engine import (
    evaluate_stock_valuation,
    fetch_dividend_history,
    fetch_eastmoney_risk_notices,
    fetch_financial_reports,
    infer_valuation_model,
)

_HARD_WARN_KEYWORDS = (
    "单季盈利环比失速",
    "单季盈利转亏",
    "近期巨额解禁",
    "净资产较2年内高点缩水",
)


def _lin(x: Optional[float], lo: float, hi: float) -> float:
    """线性归一化至 [0, 1]，lo 以下为 0，hi 以上为 1。"""
    if x is None or hi <= lo:
        return 0.0
    v = float(x)
    if v <= lo:
        return 0.0
    if v >= hi:
        return 1.0
    return (v - lo) / (hi - lo)


def _classify_track(row: Dict[str, Any]) -> str:
    ind = str(row.get("industry") or "")
    model = infer_valuation_model(ind)
    if model in ("dividend", "cyclical"):
        return model
    pb = _to_float(row.get("pb"))
    pe = _to_float(row.get("pe_ttm"))
    # 低 PB 且低 PE 的传统制造现金牛（如华域汽车）也归入红利赛道评分
    if pb is not None and 0 < pb <= 1.05 and pe is not None and 0 < pe <= 12.0:
        return "dividend"
    return "growth"


def prefilter_three_tracks(
    rows: List[Dict[str, Any]],
    *,
    min_mv_yi: float = 40.0,
    min_amount_yi: float = 0.3,
    per_track_limit: int = 80,
) -> List[Dict[str, Any]]:
    """
    第一层：三赛道并行初筛（无脆弱换手率/高ROE悬崖），
    每条赛道各取最值得精算的前 per_track_limit 只后去重合并。
    """
    premarket = _is_premarket_zero_volume(rows)
    div_pool: List[Tuple[float, Dict[str, Any]]] = []
    gro_pool: List[Tuple[float, Dict[str, Any]]] = []
    cyc_pool: List[Tuple[float, Dict[str, Any]]] = []

    for r in rows:
        name = str(r.get("name") or "")
        if "ST" in name.upper() or "退" in name:
            continue
        ind = str(r.get("industry") or "")
        if _is_excluded_financial(name, ind):
            continue
        mv = float(r.get("total_mv_yi") or 0.0)
        if mv < min_mv_yi:
            continue
        if not premarket and float(r.get("amount_yi") or 0.0) < min_amount_yi:
            continue

        pb = _to_float(r.get("pb"))
        pe = _to_float(r.get("pe_ttm"))
        if pb is None or pb <= 0:
            continue
        track = _classify_track(r)

        item = dict(r)
        item["track"] = track
        implied_roe = (pb / pe * 100.0) if (pe and pe > 0) else 0.0
        item["implied_roe_pct"] = round(implied_roe, 2)

        if track == "dividend":
            if pe is None or pe <= 0 or pe > 22.0:
                continue
            # 盈利收益率(1/PE) + 低 PB 优先
            s = (15.0 / max(3.5, pe)) * 55.0 + (1.5 / max(0.35, pb)) * 45.0
            div_pool.append((s, item))
        elif track == "cyclical":
            if pb > 4.5:
                continue
            s = (2.2 / max(0.35, pb)) * 65.0 + (15.0 if (pe and 0 < pe <= 16.0) else 0.0) + min(20.0, implied_roe)
            cyc_pool.append((s, item))
        else:
            if pe is None or pe <= 0 or pe > 42.0:
                continue
            # 高 ROE 性价比（隐含 ROE 越高、PE 越低分越高）
            s = min(35.0, max(0.0, implied_roe)) * 2.2 + (25.0 / max(6.0, pe)) * 25.0
            gro_pool.append((s, item))

    div_pool.sort(key=lambda x: x[0], reverse=True)
    gro_pool.sort(key=lambda x: x[0], reverse=True)
    cyc_pool.sort(key=lambda x: x[0], reverse=True)

    merged: Dict[str, Dict[str, Any]] = {}
    for pool in (div_pool[:per_track_limit], gro_pool[:per_track_limit], cyc_pool[:per_track_limit]):
        for _, it in pool:
            merged[it["code"]] = it
    return list(merged.values())


def compute_quality_score(
    track: str,
    *,
    actual_roe_pct: Optional[float],
    yoy_pct: Optional[float],
    is_decel: bool,
    debt_ratio: Optional[float],
    dividend_yield_pct: Optional[float],
    pe_ttm: Optional[float],
    vol_120d_pct: Optional[float],
    reports: List[Dict[str, Any]],
) -> float:
    """赛道自适应质地分 (0~100)。"""
    # 检查近 4 季是否有亏损季度
    recent_4 = (reports or [])[:4]
    loss_quarters = sum(
        1 for r in recent_4
        if r.get("net_profit") is not None and float(r["net_profit"]) <= 0
    )

    if track == "dividend":
        eff_div = dividend_yield_pct
        if eff_div is None and pe_ttm and float(pe_ttm) > 0:
            # 无实时股息率时按 45% 分红率估算盈利收益率作为温和兜底
            eff_div = (100.0 / float(pe_ttm)) * 0.45
        s_div = 40.0 * _lin(eff_div, 1.5, 6.5)
        s_vol = 25.0 * _lin((45.0 - float(vol_120d_pct)) if vol_120d_pct is not None else 15.0, 0.0, 30.0)
        s_roe = 20.0 * _lin(actual_roe_pct, 5.0, 16.0)
        s_debt = 15.0 * _lin((80.0 - float(debt_ratio)) if debt_ratio is not None else 30.0, 0.0, 50.0)
        return round(s_div + s_vol + s_roe + s_debt, 2)

    if track == "cyclical":
        s_yoy = 35.0 * _lin(yoy_pct, -10.0, 40.0)
        if is_decel:
            s_yoy *= 0.75
        s_roe = 25.0 * _lin(actual_roe_pct, 4.0, 18.0)
        s_debt = 25.0 * _lin((80.0 - float(debt_ratio)) if debt_ratio is not None else 30.0, 0.0, 50.0)
        s_resil = 15.0 if loss_quarters == 0 else 5.0
        return round(s_yoy + s_roe + s_debt + s_resil, 2)

    # growth
    s_roe = 35.0 * _lin(actual_roe_pct, 5.0, 22.0)
    s_yoy = 30.0 * _lin(yoy_pct, -5.0, 35.0)
    if is_decel:
        s_yoy *= 0.75
    s_debt = 20.0 * _lin((75.0 - float(debt_ratio)) if debt_ratio is not None else 30.0, 0.0, 50.0)
    s_stab = 15.0 if loss_quarters == 0 else (8.0 if loss_quarters == 1 else 0.0)
    return round(s_roe + s_yoy + s_debt + s_stab, 2)


def compute_value_score(
    track: str,
    *,
    pe_percentile: Optional[float],
    pb_percentile: Optional[float],
    odds: Optional[float],
    odds_tier: str,
    dividend_yield_pct: Optional[float],
) -> float:
    """性价比分 (0~100)：真实历史估值分位 + 赔率 + 股息安全垫。"""
    pct: Optional[float]
    if track == "growth" or odds_tier == "BOOM_PB_DISTORTED":
        pct = pe_percentile if pe_percentile is not None else pb_percentile
    elif track == "cyclical" and pe_percentile is not None and pb_percentile is not None:
        # 周期股当期有正盈利时，取 PE/PB 历史分位均值（防高ROE盈利修复被纯PB分位误杀，也防纯PE追景气顶）
        pct = 0.5 * float(pe_percentile) + 0.5 * float(pb_percentile)
    else:
        pct = pb_percentile if pb_percentile is not None else pe_percentile

    s_pct = 50.0 * _lin((80.0 - float(pct)) if pct is not None else 30.0, 0.0, 75.0)

    if odds_tier == "BELOW_FLOOR_STABLE":
        s_odds = 32.0
    elif odds_tier == "BELOW_FLOOR_FALLING":
        s_odds = min(15.0, 35.0 * _lin(odds, 0.5, 4.0))
    else:
        s_odds = 35.0 * _lin(odds, 0.5, 4.0)

    s_div = 15.0 * _lin(dividend_yield_pct, 0.0, 6.0)
    return round(s_pct + s_odds + s_div, 2)


def compute_flow_score(
    *,
    avg_amount_20d_yi: Optional[float],
    turnover_pct: Optional[float],
    vol_ratio_5_20: Optional[float],
) -> float:
    """流动性 / 合力雏形分 (0~100)：低换手扣分但不杀头。"""
    s_amt = 45.0 * _lin(avg_amount_20d_yi, 0.3, 5.0)
    turn_val = float(turnover_pct) if (turnover_pct is not None and float(turnover_pct) > 0) else 0.8
    s_turn = 25.0 * _lin(turn_val, 0.25, 2.5)
    s_vr = 30.0 * _lin(vol_ratio_5_20 if vol_ratio_5_20 is not None else 1.0, 0.55, 1.35)
    return round(s_amt + s_turn + s_vr, 2)


def compute_total_score(q: float, v: float, f: float) -> float:
    """均衡综合分：偏科惩罚 |Q - V| 自然实现“双优交集”。"""
    raw = 0.45 * q + 0.40 * v + 0.15 * f - 0.15 * abs(q - v)
    return round(max(0.0, min(100.0, raw)), 2)




def summarize_data_integrity(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """统计关键字段完整性覆盖率（百分比），第一时间暴露上游数据缺口。"""
    n = len(items)
    if n == 0:
        return {"total": 0, "coverage_pct": {}, "missing_fields": []}
    fields = (
        "price",
        "pe_ttm",
        "pb",
        "pe_percentile",
        "pb_percentile",
        "dividend_yield_pct",
        "avg_amount_20d_yi",
        "vol_ratio_5_20",
        "actual_roe_pct",
        "yoy_profit_growth_pct",
        "debt_ratio",
    )
    cov: Dict[str, float] = {}
    missing: List[str] = []
    for f in fields:
        present = sum(1 for it in items if it.get(f) is not None)
        pct = round(present / n * 100.0, 1)
        cov[f] = pct
        if pct < 80.0:
            missing.append(f"{f}({pct}%)")
    real_val = sum(1 for it in items if it.get("valuation_source") == "baostock_real")
    cov["baostock_real_pepb"] = round(real_val / n * 100.0, 1)
    return {"total": n, "coverage_pct": cov, "missing_fields": missing}




def merge_intersection_pools(
    td_dir: Path,
    fresh_items: List[Dict[str, Any]],
    *,
    today: Optional[str] = None,
    days_3m: int = 90,
    days_6m: int = 180,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    合并历史双优交集到两个持久观察池，防止新一轮运行覆盖旧标的：
    - items   (本期命中): 仅当天最新命中 (第 1 天)
    - pool_3m (3个月池): 不含本期命中，last_seen_date 距今第 2 ~ 90 天
    - pool_6m (6个月池): last_seen_date 距今 91 ~ 180 天
    - 超过 180 天未再出现则自然过期
    返回 (latest_fresh_items, pool_3m, pool_6m)
    """
    today_str = today or datetime.now().strftime("%Y-%m-%d")
    today_dt = datetime.strptime(today_str, "%Y-%m-%d")

    prev_map: Dict[str, Dict[str, Any]] = {}
    out_path = Path(td_dir) / "screener_intersection.json"
    if out_path.exists():
        try:
            old_payload = json.loads(out_path.read_text(encoding="utf-8")) or {}
            for key in ("pool_6m", "pool_3m", "items"):
                for it in (old_payload.get(key) or []):
                    c = str(it.get("code") or "")
                    if c:
                        prev_map[c] = dict(it)
        except Exception:
            pass

    fresh_codes = set()
    fresh_out: List[Dict[str, Any]] = []
    for raw in fresh_items:
        code = str(raw.get("code") or "")
        if not code:
            continue
        fresh_codes.add(code)
        item = dict(raw)
        old = prev_map.get(code)
        if old:
            item["first_seen_date"] = old.get("first_seen_date") or today_str
            # 同一天重复跑不重复累加 seen_count
            if old.get("last_seen_date") == today_str:
                item["seen_count"] = max(1, int(old.get("seen_count") or 1))
            else:
                item["seen_count"] = int(old.get("seen_count") or 1) + 1
        else:
            item["first_seen_date"] = today_str
            item["seen_count"] = 1
        item["last_seen_date"] = today_str
        item["days_since_last_seen"] = 0
        item["is_fresh"] = True
        fresh_out.append(item)

    pool_3m: List[Dict[str, Any]] = []
    pool_6m: List[Dict[str, Any]] = []

    for code, old in prev_map.items():
        if code in fresh_codes:
            continue
        last_str = str(old.get("last_seen_date") or old.get("first_seen_date") or today_str)[:10]
        try:
            age_days = max(0, (today_dt - datetime.strptime(last_str, "%Y-%m-%d")).days)
        except Exception:
            age_days = 0
        item = dict(old)
        item["first_seen_date"] = old.get("first_seen_date") or last_str
        item["last_seen_date"] = last_str
        item["seen_count"] = max(1, int(old.get("seen_count") or 1))
        item["days_since_last_seen"] = age_days
        item["is_fresh"] = False
        if age_days <= days_3m:
            pool_3m.append(item)
        elif age_days <= days_6m:
            pool_6m.append(item)

    def _sort_key(x: Dict[str, Any]):
        return (
            bool(x.get("is_fresh")),
            x.get("quality_tier") == "核心优质",
            not bool(x.get("growth_decelerating")),
            float(x.get("total_score") if x.get("total_score") is not None else (x.get("quality_score") or 0.0)),
        )

    pool_3m.sort(key=_sort_key, reverse=True)
    pool_6m.sort(
        key=lambda x: (
            -int(x.get("days_since_last_seen") or 0),
            float(x.get("total_score") if x.get("total_score") is not None else (x.get("quality_score") or 0.0)),
        ),
        reverse=True,
    )
    return fresh_out, pool_3m, pool_6m


def run_composite_screener(
    *,
    data_root: Optional[Path] = None,
    min_mv_yi: float = 40.0,
    per_track_limit: int = 80,
    top_llm: Optional[int] = None,
    max_per_industry: Optional[int] = None,
    use_llm: bool = True,
    force_refresh: bool = False,
    eval_pause_sec: float = 0.0,
    snapshot_list_fetcher: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    financial_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    evaluator_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    debug: bool = False,
    prefilter_fn: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """执行三赛道连续打分 + 偏科惩罚选股，并对 Top SCREENER_TOP_LLM 发起唯一 1 次买方 LLM 复核。"""
    if top_llm is None:
        top_llm = get_screener_top_llm(default=30)
    if max_per_industry is None:
        max_per_industry = get_screener_max_per_industry(default=5)
    t0 = time.monotonic()

    raw_list = _load_or_fetch_snapshot_list(
        data_root=data_root,
        snapshot_list_fetcher=snapshot_list_fetcher,
        force_refresh=force_refresh,
        min_amount_yi=0.3,
    )
    if prefilter_fn is not None:
        candidates = prefilter_fn(raw_list)
    else:
        candidates = prefilter_three_tracks(raw_list, min_mv_yi=min_mv_yi, per_track_limit=per_track_limit)
    if debug:
        print(f"[DEBUG] 三赛道初筛完成: 全市场 {len(raw_list)} 只 -> 合并候选 {len(candidates)} 只", file=sys.stderr)

    ff = financial_fetcher or fetch_financial_reports
    eval_fn = evaluator_fn or evaluate_stock_valuation
    stats = {"eval_none": 0, "st_high": 0, "ultra_low_liq": 0, "hard_warn": 0}
    scored_items: List[Dict[str, Any]] = []

    for cand in candidates:
        try:
            reports = ff(cand["code"]) or []
            if evaluator_fn is None:
                cand_snap = {
                    "code": cand["code"],
                    "name": cand.get("name") or "",
                    "price": cand.get("price"),
                    "pb": cand.get("pb"),
                    "pe_ttm": cand.get("pe_ttm"),
                    "total_mv_yi": cand.get("total_mv_yi"),
                    "amount_today_yi": cand.get("amount_yi"),
                    "turnover_pct": cand.get("turnover_pct"),
                }
                val = eval_fn(
                    cand["code"],
                    sector_or_theme=cand.get("industry") or "",
                    name=cand.get("name") or "",
                    snapshot_fetcher=(lambda _c, _s=cand_snap: _s),
                    financial_fetcher=(lambda _c, _r=reports: _r),
                )
            else:
                val = eval_fn(
                    cand["code"],
                    sector_or_theme=cand.get("industry") or "",
                    name=cand.get("name") or "",
                )
            if not val:
                stats["eval_none"] += 1
                continue
            if val.get("st_risk_level") == "HIGH":
                stats["st_high"] += 1
                continue
            avg20 = val.get("avg_amount_20d_yi")
            if avg20 is not None and float(avg20) < 0.3:
                stats["ultra_low_liq"] += 1
                continue
            warnings = val.get("risk_warnings") or []
            if any(k in w for w in warnings for k in _HARD_WARN_KEYWORDS):
                stats["hard_warn"] += 1
                continue

            cur_rd = str(reports[0].get("report_date") or "")[:10] if reports else ""
            yoy_pct = _yoy_for_report_date(reports, cur_rd) if cur_rd else None
            is_decel, decel_note, _ = _detect_growth_deceleration(reports)
            debt_ratio = reports[0].get("debt_ratio") if reports else None
            actual_roe = _annualize_roe_pct(reports[0].get("roe_pct"), cur_rd) if reports else None
            eff_roe = actual_roe if actual_roe is not None else cand.get("implied_roe_pct")
            track = cand.get("track") or "growth"
            div_y = val.get("dividend_yield_pct")
            if div_y is None and evaluator_fn is None and val.get("price") and float(val["price"]) > 0:
                try:
                    dps3 = fetch_dividend_history(val["code"])
                    if dps3 is not None and float(dps3) > 0:
                        div_y = round(float(dps3) / float(val["price"]) * 100.0, 2)
                        val["dividend_yield_pct"] = div_y
                except Exception:
                    pass
            turn_v = val.get("turnover_pct") if val.get("turnover_pct") is not None else cand.get("turnover_pct")
            vr520 = val.get("vol_ratio_5_20")

            q_score = compute_quality_score(
                track,
                actual_roe_pct=eff_roe,
                yoy_pct=yoy_pct,
                is_decel=is_decel,
                debt_ratio=debt_ratio,
                dividend_yield_pct=div_y,
                pe_ttm=val.get("pe_ttm"),
                vol_120d_pct=val.get("vol_120d_pct"),
                reports=reports,
            )
            v_score = compute_value_score(
                track,
                pe_percentile=val.get("pe_percentile"),
                pb_percentile=val.get("pb_percentile"),
                odds=val.get("odds"),
                odds_tier=str(val.get("odds_tier") or ""),
                dividend_yield_pct=div_y,
            )
            f_score = compute_flow_score(
                avg_amount_20d_yi=avg20,
                turnover_pct=turn_v,
                vol_ratio_5_20=vr520,
            )
            total_s = compute_total_score(q_score, v_score, f_score)

            price = val.get("price")
            floor_p = val.get("floor_price")
            mid_p = val.get("mid_price")
            grid_note = (
                f"左侧网格区间 [{floor_p} ~ {price}] · 目标中枢 {mid_p or '-'} · 跌破 {floor_p} 且环比失速时止损"
                if (price and floor_p)
                else ""
            )
            track_lbl = {"dividend": "红利安全垫", "cyclical": "周期反转", "growth": "质量成长"}.get(track, track)
            scored_items.append(
                {
                    "code": val["code"],
                    "name": val.get("name") or cand["name"],
                    "industry": cand.get("industry") or "",
                    "track": track,
                    "match_type": f"均衡·{track_lbl}",
                    "in_both_pools": True,
                    "price": price,
                    "floor_price": floor_p,
                    "mid_price": mid_p,
                    "odds": val.get("odds"),
                    "odds_tier": val.get("odds_tier"),
                    "odds_label": val.get("odds_label"),
                    "pe_ttm": val.get("pe_ttm"),
                    "pb": val.get("pb"),
                    "pe_percentile": val.get("pe_percentile"),
                    "pb_percentile": val.get("pb_percentile"),
                    "valuation_source": val.get("valuation_source"),
                    "dividend_yield_pct": div_y,
                    "implied_roe_pct": cand.get("implied_roe_pct"),
                    "actual_roe_pct": actual_roe,
                    "yoy_profit_growth_pct": yoy_pct,
                    "growth_decelerating": is_decel,
                    "growth_decel_note": decel_note,
                    "debt_ratio": debt_ratio,
                    "avg_amount_20d_yi": avg20,
                    "vol_ratio_5_20": vr520,
                    "turnover_pct": turn_v,
                    "vol_120d_pct": val.get("vol_120d_pct"),
                    "quality_score": q_score,
                    "value_score": v_score,
                    "flow_score": f_score,
                    "total_score": total_s,
                    "quality_tier": "",
                    "moat_logic": "",
                    "profit_purity": "",
                    "grid_note": grid_note,
                }
            )
        except Exception as exc:
            if debug:
                print(f"[WARN] 综合评分 {cand.get('code')} 失败: {exc}", file=sys.stderr)
        if evaluator_fn is None and eval_pause_sec > 0:
            time.sleep(eval_pause_sec + random.uniform(0.0, 0.1))

    integrity = summarize_data_integrity(scored_items)
    if debug:
        print(f"[DEBUG] 硬排雷过滤统计: {json.dumps(stats, ensure_ascii=False)}", file=sys.stderr)
        print(f"[DEBUG] 数据完整性体检: {json.dumps(integrity, ensure_ascii=False)}", file=sys.stderr)
        if integrity["missing_fields"]:
            print(f"[WARN] 以下核心字段覆盖率 < 80%: {', '.join(integrity['missing_fields'])}", file=sys.stderr)

    scored_items.sort(key=lambda x: x["total_score"], reverse=True)
    if max_per_industry and max_per_industry > 0:
        top_targets: List[Dict[str, Any]] = []
        ind_counts: Dict[str, int] = {}
        overflow: List[Dict[str, Any]] = []
        for it in scored_items:
            ik = str(it.get("industry") or "").strip()
            if ik and ik != "其他" and ind_counts.get(ik, 0) >= max_per_industry:
                overflow.append(it)
                continue
            top_targets.append(it)
            if ik and ik != "其他":
                ind_counts[ik] = ind_counts.get(ik, 0) + 1
            if len(top_targets) >= top_llm:
                break
        if len(top_targets) < top_llm:
            for it in overflow:
                if len(top_targets) >= top_llm:
                    break
                top_targets.append(it)
    else:
        top_targets = scored_items[:top_llm]

    # 唯一 1 次买方 LLM 复核（仅审 Top SCREENER_TOP_LLM）
    llm_reviewed_count = 0
    warning = ""
    llm = llm_client or OpenAICompatibleLLMClient()
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    if use_llm and llm.available and top_targets:
        ctx_list: List[Dict[str, Any]] = []
        for it in top_targets:
            notices = []
            try:
                notices = [f"[{n.get('date','')}] {n.get('title','')}" for n in (nf(it["code"]) or [])[:5]]
            except Exception:
                pass
            news_snips = []
            try:
                news_snips = search_stock_risk_news(it['name'], max_results=3)
            except Exception:
                pass
            ctx_list.append(
                {
                    "code": it["code"],
                    "name": it["name"],
                    "industry": it["industry"],
                    "track": it["track"],
                    "total_score": it["total_score"],
                    "quality_score": it["quality_score"],
                    "value_score": it["value_score"],
                    "flow_score": it["flow_score"],
                    "price": it["price"],
                    "floor_price": it["floor_price"],
                    "mid_price": it["mid_price"],
                    "odds": it["odds"],
                    "pe_ttm": it["pe_ttm"],
                    "pb": it["pb"],
                    "pe_percentile": it.get("pe_percentile"),
                    "pb_percentile": it.get("pb_percentile"),
                    "actual_roe_pct": it.get("actual_roe_pct"),
                    "implied_roe_pct": it.get("implied_roe_pct"),
                    "yoy_profit_growth_pct": it.get("yoy_profit_growth_pct"),
                    "growth_decel_note": it.get("growth_decel_note") or "",
                    "debt_ratio": it.get("debt_ratio"),
                    "avg_amount_20d_yi": it.get("avg_amount_20d_yi"),
                    "vol_ratio_5_20": it.get("vol_ratio_5_20"),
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
                    tag="composite:review",
                )
            else:
                out = QualityCheckOutput.model_validate_json(llm.chat_json(QUALITY_SYSTEM_PROMPT, user_prompt))
            out_map = {normalize_ashare_code(x.code) or x.code: x for x in out.items}
            for it in top_targets:
                o = out_map.get(it["code"])
                if o:
                    it["quality_tier"] = o.quality_tier
                    it["moat_logic"] = o.moat_logic
                    it["profit_purity"] = o.profit_purity
                    llm_reviewed_count += 1
            if llm_reviewed_count < len(top_targets):
                warning = f"AI仅复核 {llm_reviewed_count}/{len(top_targets)} 只"
        except Exception as exc:
            warning = f"AI复核失败: {str(exc)[:120]}"
            print(f"[WARN] 均衡综合选股 AI 复核失败: {exc}", file=sys.stderr)
    elif use_llm and top_targets:
        warning = "未配置 LLM_API_KEY，未经AI复核"

    final_items = [x for x in top_targets if x.get("quality_tier") not in ("淘汰", "伪增长")]
    final_items.sort(
        key=lambda x: (
            x.get("quality_tier") == "核心优质",
            not bool(x.get("growth_decelerating")),
            float(x.get("total_score") or 0.0),
        ),
        reverse=True,
    )

    pool_3m: List[Dict[str, Any]] = []
    pool_6m: List[Dict[str, Any]] = []
    saved_items = final_items
    if data_root is not None:
        td_dir = Path(data_root) / "topdown"
        saved_items, pool_3m, pool_6m = merge_intersection_pools(td_dir, final_items)

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "mode": "composite_3track",
        "scanned_total": len(raw_list),
        "prefiltered_count": len(candidates),
        "qualified_count": len(scored_items),
        "prelim_count": len(top_targets),
        "llm_reviewed_count": llm_reviewed_count,
        "warning": warning,
        "pruned_count": len(top_targets) - len(final_items),
        "count": len(saved_items),
        "pool_3m_count": len(pool_3m),
        "pool_6m_count": len(pool_6m),
        "data_integrity": integrity,
        "items": saved_items,
        "pool_3m": pool_3m,
        "pool_6m": pool_6m,
    }
    if data_root is not None:
        out_path = Path(data_root) / "topdown" / "screener_intersection.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
