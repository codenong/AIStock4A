"""
Stage 72: 全市场好公司筛选器与双优交集引擎 (Quality Screener & Intersection)
独立模块，与 market_screener（性价比扫雷）互补，交叉筛选出“好公司 × 性价比”交集标的用于左侧网格观察：
1. 第一层（复用全市场快照缓存）：过滤 ST、银行金融保险、微盘与低流动性，按隐含 ROE (PB/PE >= 12%) 初筛 Top 60；
2. 第二层（财报质地硬核验）：校验 ROE >= 12%、最新季度利润同比 >= 10%、资产负债率 < 60%、无严重排雷预警，并同步精算赔率；
3. 第三层（AI 商业模式与真假增长拆账）：对 Top 10 拆分核心主业现金流 vs 投资收益/周期波动，输出 `核心优质 / 周期干扰 / 伪增长`；
4. 双优交集（compute_screener_intersection）：交叉 quality_screener 与 market_screener，给出左侧网格参考区间。
"""

from __future__ import annotations

import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field

from datasource.global_market_fetcher import OpenAICompatibleLLMClient, normalize_ashare_code
from datasource.global_signals import GlobalTheme, search_global_news
from datasource.market_screener import _is_excluded_financial, _is_premarket_zero_volume, _load_or_fetch_snapshot_list, _to_float, get_screener_max_candidates, get_screener_top_llm
from datasource.valuation_engine import (
    evaluate_stock_valuation,
    fetch_eastmoney_risk_notices,
    fetch_financial_reports,
)

QUALITY_SYSTEM_PROMPT = """你是A股买方投研助手。遵循“第一性原理：支撑股价的唯一核心是【未来1~2个季度基本面是否持续变好】+【大资金定价共识形成的合力区域】”。
针对通过定量初筛的“好公司候选”，结合其财报指标（重点看真实年化ROE actual_roe_pct、净利同比、负债率、流动性与赔率）、近期公告与中文新闻，做买方排雷与定级：

【四档定级与强制否决规则】
1. 核心优质：主业壁垒深厚、现金流扎实、真实年化ROE高、未来1~2季度预期差仍在向上扩散、无重大治理或减持压制，且大资金流动性承接良好。
2. 周期干扰：主业确实优秀，但利润中有较大比例受参股投资收益/大宗商品周期波动（如碳酸锂/运价等）干扰，或刚经历高位宽幅换手/定增解禁需等消化。
3. 观察等待：质地尚可但当前估值赔率偏低、增速放缓，或处于缺乏新催化的盘整期，暂不急于左侧网格。
4. 淘汰（命中任一条必须直接判为淘汰，不得折中）：
   - 老业务/老产品自然衰减且缺乏明确新爆款或新产能接力（如缺少新产品周期的老游戏公司）；
   - 真实年化ROE偏低（actual_roe_pct < 10%），或纯靠题材脉冲、游资接力、无大资金长线合力；
   - 存在历史治理瑕疵/商誉或应收账款风险、非经常性损益掩盖主业下滑、单季盈利环比失速；
   - 存在大股东明显减持压制、或受集采/地产链/关税等未出清逆风持续挤压。

必须严格输出 JSON 对象（不要输出 markdown 或多余解释）：
{
  "items": [
    {
      "code": "股票代码（与输入一致，如 sh603871）",
      "quality_tier": "核心优质 | 周期干扰 | 观察等待 | 淘汰",
      "moat_logic": "一句话点出核心壁垒或淘汰的决定性硬伤（买方视角，简洁犀利）",
      "profit_purity": "一句话拆出核心主业现金流增长 vs 投资收益/周期波动/一次性收益/减持风险"
    }
  ]
}"""


class QualityCheckItem(BaseModel):
    code: str
    quality_tier: str
    moat_logic: str = ""
    profit_purity: str = ""


class QualityCheckOutput(BaseModel):
    items: List[QualityCheckItem] = Field(default_factory=list)


def prefilter_quality_candidates(
    rows: List[Dict[str, Any]],
    *,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 1.0,
    min_turnover_pct: float = 0.6,
    min_roe_pct: float = 12.0,
    max_pe_ttm: float = 35.0,
    max_per_industry: int = 4,
    max_candidates: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """第一层：利用 PB/PE 隐含 ROE (PB / PE_TTM) 在全市场筛选高赚钱效率的好公司候选。"""
    if max_candidates is None:
        max_candidates = get_screener_max_candidates()
    premarket = _is_premarket_zero_volume(rows)
    if premarket:
        print("[INFO] 检测到盘前/非交易时段快照（当日成交额清零），好公司一层跳过单日成交额与换手率过滤，交由二层20日均额与量比把关", file=sys.stderr)
    scored: List[Dict[str, Any]] = []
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
        if not premarket:
            amt = float(r.get("amount_yi") or 0.0)
            if amt < min_amount_yi:
                continue
            raw_turn = r.get("turnover_pct")
            if raw_turn is not None and float(raw_turn) < min_turnover_pct:
                continue

        pb = _to_float(r.get("pb"))
        pe = _to_float(r.get("pe_ttm"))
        if pb is None or pb <= 0 or pe is None or pe <= 0 or pe > max_pe_ttm:
            continue

        implied_roe = round((pb / pe) * 100.0, 2)
        if implied_roe < min_roe_pct or implied_roe > 80.0:
            continue

        # 质量性价比初筛分：高ROE为主，兼顾估值不过热
        q_prelim = round(implied_roe * (1.0 + min(0.5, 15.0 / max(8.0, pe))), 2)
        item = dict(r)
        item["implied_roe_pct"] = implied_roe
        item["quality_prelim_score"] = q_prelim
        scored.append(item)

    scored.sort(key=lambda x: x["quality_prelim_score"], reverse=True)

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
        ind_key = item.get("industry") or ""
        if ind_key and by_ind_count.get(ind_key, 0) >= max_per_industry:
            continue
        selected.append(item)
        if ind_key:
            by_ind_count[ind_key] = by_ind_count.get(ind_key, 0) + 1
    return selected


def _compute_yoy_profit_growth_pct(reports: List[Dict[str, Any]]) -> Optional[float]:
    """根据财报列表同报告期（如 09-30 对比去年 09-30）计算净利润同比增速。"""
    if not reports or len(reports) < 2:
        return None
    latest = reports[0]
    rdate = str(latest.get("report_date") or "")
    if len(rdate) < 10:
        return None
    cur_np = latest.get("deduct_net_profit") if latest.get("deduct_net_profit") is not None else latest.get("net_profit")
    if cur_np is None:
        return None
    try:
        cur_year = int(rdate[:4])
        target_prev_date = f"{cur_year - 1}{rdate[4:10]}"
    except Exception:
        return None

    for rep in reports[1:]:
        if str(rep.get("report_date") or "")[:10] == target_prev_date:
            prev_np = rep.get("deduct_net_profit") if rep.get("deduct_net_profit") is not None else rep.get("net_profit")
            if prev_np is None or float(prev_np) <= 0:
                return None
            return round((float(cur_np) - float(prev_np)) / float(prev_np) * 100.0, 2)
    return None




def _annualize_roe_pct(roe_pct: Optional[float], report_date: str) -> Optional[float]:
    """将累计季度 ROE 年化（Q1 *4, H1 *2, Q3 *4/3, 年报 *1）。"""
    if roe_pct is None:
        return None
    r = float(roe_pct)
    rd = str(report_date or "")
    if rd.endswith("-03-31"):
        return round(r * 4.0, 2)
    if rd.endswith("-06-30"):
        return round(r * 2.0, 2)
    if rd.endswith("-09-30"):
        return round(r * (4.0 / 3.0), 2)
    return round(r, 2)




def _report_period_label(report_date: str) -> str:
    rd = str(report_date or "")
    if rd.endswith("-03-31"):
        return f"{rd[:4]}一季报"
    if rd.endswith("-06-30"):
        return f"{rd[:4]}中报"
    if rd.endswith("-09-30"):
        return f"{rd[:4]}三季报"
    if rd.endswith("-12-31"):
        return f"{rd[:4]}年报"
    return rd[:10]


def _yoy_for_report_date(reports: List[Dict[str, Any]], target_date: str) -> Optional[float]:
    if not reports or len(target_date) < 10:
        return None
    cur_rep = None
    for r in reports:
        if str(r.get("report_date") or "")[:10] == target_date:
            cur_rep = r
            break
    if cur_rep is None:
        return None
    cur_np = cur_rep.get("deduct_net_profit") if cur_rep.get("deduct_net_profit") is not None else cur_rep.get("net_profit")
    if cur_np is None:
        return None
    try:
        prev_date = f"{int(target_date[:4]) - 1}{target_date[4:10]}"
    except Exception:
        return None
    for r in reports:
        if str(r.get("report_date") or "")[:10] == prev_date:
            prev_np = r.get("deduct_net_profit") if r.get("deduct_net_profit") is not None else r.get("net_profit")
            if prev_np is None or float(prev_np) <= 0:
                return None
            return round((float(cur_np) - float(prev_np)) / float(prev_np) * 100.0, 2)
    return None


def _detect_growth_deceleration(reports: List[Dict[str, Any]]) -> tuple[bool, str, Optional[float]]:
    """
    对比最新报告期与上一报告期的累计利润同比增速，识别正增长但明显降档的情况
    （如 H1 +20.7% -> Q3 +10.2%，降幅 >= 8 个百分点，或降幅 >= 5 个百分点且低于上期 70%）。
    """
    if not reports or len(reports) < 3:
        return False, "", None
    cur_date = str(reports[0].get("report_date") or "")[:10]
    prev_date = str(reports[1].get("report_date") or "")[:10]
    if not cur_date or not prev_date:
        return False, "", None
    yoy_now = _yoy_for_report_date(reports, cur_date)
    yoy_prev = _yoy_for_report_date(reports, prev_date)
    if yoy_now is None or yoy_prev is None or yoy_prev <= 0:
        return False, "", yoy_prev
    drop = yoy_prev - yoy_now
    if drop >= 8.0 or (drop >= 5.0 and yoy_now < yoy_prev * 0.7):
        cur_lbl = _report_period_label(cur_date)
        prev_lbl = _report_period_label(prev_date)
        note = f"增速降档({prev_lbl} {yoy_prev:+.1f}% → {cur_lbl} {yoy_now:+.1f}%)"
        return True, note, yoy_prev
    return False, "", yoy_prev


def compute_screener_intersection(data_root: Optional[Path]) -> Dict[str, Any]:
    """
    交叉好公司池（quality_screener.json）与性价比池（market_screener.json），
    输出适合左侧分批网格观察的双优交集（data/topdown/screener_intersection.json）。
    """
    if data_root is None:
        return {"updated_at": "", "count": 0, "items": []}
    td_dir = Path(data_root) / "topdown"
    q_path = td_dir / "quality_screener.json"
    v_path = td_dir / "market_screener.json"

    q_items: List[Dict[str, Any]] = []
    v_items: List[Dict[str, Any]] = []
    if q_path.exists():
        try:
            q_data = json.loads(q_path.read_text(encoding="utf-8")) or {}
            q_items = q_data.get("qualified_items") or q_data.get("items") or []
        except Exception:
            q_items = []
    if v_path.exists():
        try:
            v_data = json.loads(v_path.read_text(encoding="utf-8")) or {}
            v_items = v_data.get("qualified_items") or v_data.get("items") or []
        except Exception:
            v_items = []

    v_map = {str(x.get("code") or ""): x for x in v_items if x.get("code")}
    merged: List[Dict[str, Any]] = []

    for q in q_items:
        code = str(q.get("code") or "")
        if not code:
            continue
        v = v_map.get(code)
        # 第三层 AI 复核淘汰：剔除“伪增长”及“边际恶化”标的，确保交集高纯度
        if q.get("quality_tier") in ("淘汰", "伪增长"):
            continue
        if v and v.get("outlook") == "边际恶化":
            continue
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

        merged.append(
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
                "avg_amount_20d_yi": q.get("avg_amount_20d_yi") or (v.get("avg_amount_20d_yi") if v else None),
                "vol_ratio_5_20": q.get("vol_ratio_5_20") or (v.get("vol_ratio_5_20") if v else None),
                "pe_ttm": q.get("pe_ttm") or (v.get("pe_ttm") if v else None),
                "pb": q.get("pb") or (v.get("pb") if v else None),
                "grid_note": grid_note,
            }
        )

    merged.sort(
        key=lambda x: (
            x.get("quality_tier") == "核心优质",
            x["in_both_pools"],
            not bool(x.get("growth_decelerating")),
            float(x.get("quality_score") or 0.0),
        ),
        reverse=True,
    )
    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(merged),
        "items": merged,
    }
    out_path = td_dir / "screener_intersection.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def run_quality_screener(
    *,
    data_root: Optional[Path] = None,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 1.0,
    min_avg_amount_20d_yi: float = 1.2,
    min_turnover_pct: float = 0.6,
    min_vol_ratio_5_20: float = 0.65,
    min_roe_pct: float = 12.0,
    min_actual_roe_pct: float = 10.0,
    min_yoy_growth_pct: float = 10.0,
    max_debt_ratio: float = 60.0,
    max_candidates: Optional[int] = None,
    top_n: int = 25,
    max_per_industry_final: int = 4,
    top_llm: Optional[int] = None,
    llm_only_intersection: bool = True,
    use_llm: bool = True,
    force_refresh: bool = False,
    eval_pause_sec: float = 1.0,
    snapshot_list_fetcher: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    financial_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    evaluator_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    debug: bool = False,
) -> Dict[str, Any]:
    """执行全市场好公司三层筛选，落盘 quality_screener.json 并自动刷新交集池。"""
    if max_candidates is None:
        max_candidates = get_screener_max_candidates()
    if top_llm is None:
        top_llm = get_screener_top_llm()
    t0 = time.monotonic()
    raw_list = _load_or_fetch_snapshot_list(
        data_root=data_root,
        snapshot_list_fetcher=snapshot_list_fetcher,
        force_refresh=force_refresh,
        min_amount_yi=min_amount_yi,
    )
    prefiltered = prefilter_quality_candidates(
        raw_list,
        min_mv_yi=min_mv_yi,
        min_amount_yi=min_amount_yi,
        min_turnover_pct=min_turnover_pct,
        min_roe_pct=min_roe_pct,
        max_candidates=max_candidates,
    )
    if debug:
        print(f"[DEBUG] 好公司初筛完成: 全市场 {len(raw_list)} 只 -> 候选 {len(prefiltered)} 只", file=sys.stderr)

    ff = financial_fetcher or fetch_financial_reports
    eval_fn = evaluator_fn or evaluate_stock_valuation
    passed: List[Dict[str, Any]] = []
    stats = {"eval_none": 0, "low_liq": 0, "zombie_shrink": 0, "high_debt": 0, "low_growth": 0, "severe_warn": 0}

    for cand in prefiltered:
        try:
            reports = ff(cand["code"]) or []
            yoy_pct = _compute_yoy_profit_growth_pct(reports)
            debt_ratio = reports[0].get("debt_ratio") if reports else None
            if debt_ratio is not None and float(debt_ratio) >= max_debt_ratio:
                stats["high_debt"] += 1
                continue
            # 必须明确算出利润同比 >= min_yoy_growth_pct，缺失同期数据的不再放行
            if yoy_pct is None or yoy_pct < min_yoy_growth_pct:
                stats["low_growth"] += 1
                continue
            # 校验财报真实加权 ROE（按季度年化），拦截如整体 ROE 仅 5% 的虚高标的
            actual_roe = _annualize_roe_pct(reports[0].get("roe_pct"), reports[0].get("report_date", "")) if reports else None
            if actual_roe is not None and actual_roe < min_actual_roe_pct:
                stats["low_roe"] = stats.get("low_roe", 0) + 1
                continue
            is_decel, decel_note, prev_yoy_pct = _detect_growth_deceleration(reports)
            if is_decel:
                stats["growth_decel"] = stats.get("growth_decel", 0) + 1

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
            if not val or val.get("st_risk_level") == "HIGH":
                stats["eval_none"] += 1
                continue

            avg20 = val.get("avg_amount_20d_yi")
            turn_v = val.get("turnover_pct") if val.get("turnover_pct") is not None else cand.get("turnover_pct")
            vr520 = val.get("vol_ratio_5_20")
            if (
                val.get("liquidity_tier") == "LOW"
                or (avg20 is not None and float(avg20) < min_avg_amount_20d_yi)
                or (turn_v is not None and float(turn_v) > 0 and float(turn_v) < min_turnover_pct)
            ):
                stats["low_liq"] += 1
                continue
            if vr520 is not None and float(vr520) < min_vol_ratio_5_20:
                stats["zombie_shrink"] += 1
                continue

            warnings = val.get("risk_warnings") or []
            has_severe = any(
                k in w for w in warnings for k in ("单季盈利环比失速", "单季盈利转亏", "近期巨额解禁", "净资产较2年内高点缩水")
            )
            if has_severe:
                stats["severe_warn"] += 1
                continue

            roe_v = float(cand.get("implied_roe_pct") or 0.0)
            eff_roe = float(actual_roe) if actual_roe is not None else roe_v
            growth_bonus = min(40.0, max(0.0, float(yoy_pct if yoy_pct is not None else 10.0))) * 0.35
            debt_bonus = max(0.0, 60.0 - float(debt_ratio if debt_ratio is not None else 45.0)) * 0.2
            q_score = round(eff_roe * 0.55 + growth_bonus + debt_bonus, 2)

            passed.append(
                {
                    "code": val["code"],
                    "name": val.get("name") or cand["name"],
                    "industry": cand.get("industry") or "",
                    "total_mv_yi": val.get("total_mv_yi") or cand.get("total_mv_yi"),
                    "avg_amount_20d_yi": avg20 or cand.get("amount_yi"),
                    "vol_ratio_5_20": vr520,
                    "turnover_pct": turn_v,
                    "price": val.get("price"),
                    "floor_price": val.get("floor_price"),
                    "mid_price": val.get("mid_price"),
                    "odds": val.get("odds"),
                    "odds_tier": val.get("odds_tier"),
                    "odds_label": val.get("odds_label"),
                    "pe_ttm": val.get("pe_ttm"),
                    "pb": val.get("pb"),
                    "implied_roe_pct": roe_v,
                    "actual_roe_pct": actual_roe,
                    "yoy_profit_growth_pct": yoy_pct,
                    "prev_yoy_profit_growth_pct": prev_yoy_pct,
                    "growth_decelerating": is_decel,
                    "growth_decel_note": decel_note,
                    "debt_ratio": debt_ratio,
                    "quality_score": q_score,
                    "quality_tier": "",
                    "moat_logic": "",
                    "profit_purity": "",
                }
            )
        except Exception as exc:
            if debug:
                print(f"[WARN] 好公司精算 {cand.get('code')} 失败: {exc}", file=sys.stderr)
        if evaluator_fn is None and eval_pause_sec > 0:
            time.sleep(eval_pause_sec + random.uniform(0.05, 0.25))

    if debug:
        print(f"[DEBUG] 好公司二层过滤统计: {json.dumps(stats, ensure_ascii=False)}", file=sys.stderr)

    passed.sort(key=lambda x: x["quality_score"], reverse=True)
    top_items: List[Dict[str, Any]] = []
    ind_cnt: Dict[str, int] = {}
    overflow: List[Dict[str, Any]] = []
    for it in passed:
        ik = str(it.get("industry") or "").strip()
        if ik and ik != "其他" and max_per_industry_final > 0:
            if ind_cnt.get(ik, 0) >= max_per_industry_final:
                overflow.append(it)
                continue
            ind_cnt[ik] = ind_cnt.get(ik, 0) + 1
        top_items.append(it)
        if len(top_items) >= top_n:
            break
    if len(top_items) < top_n:
        for it in overflow:
            if len(top_items) >= top_n:
                break
            top_items.append(it)

    # 第三层：AI 商业模式与真假增长拆账
    llm = llm_client or OpenAICompatibleLLMClient()
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    llm_targets: List[Dict[str, Any]] = []
    if use_llm and llm.available and passed:
        if llm_only_intersection and data_root is not None:
            v_path = Path(data_root) / "topdown" / "market_screener.json"
            v_codes: set[str] = set()
            if v_path.exists():
                try:
                    v_data = json.loads(v_path.read_text(encoding="utf-8")) or {}
                    v_list = v_data.get("qualified_items") or v_data.get("items") or []
                    v_codes = {str(x.get("code") or "") for x in v_list if x.get("code")}
                except Exception:
                    v_codes = set()
            for it in passed:
                odds = it.get("odds")
                tier = it.get("odds_tier")
                value_ok = (it["code"] in v_codes) or (
                    tier in ("HIGH_ODDS", "MEDIUM_ODDS", "BELOW_FLOOR_STABLE")
                    and (odds is None or float(odds) >= 1.5 or tier == "BELOW_FLOOR_STABLE")
                )
                if value_ok:
                    llm_targets.append(it)
                    if len(llm_targets) >= top_llm:
                        break
            if debug or llm_targets:
                print(
                    f"[INFO] 好公司筛选 LLM 复核（仅交集模式）: 合格池 {len(passed)} 只 -> 命中初步交集 {len(llm_targets)} 只 (上限 {top_llm})",
                    file=sys.stderr,
                )
        else:
            llm_targets = top_items[:top_llm]
    if use_llm and llm.available and llm_targets:
        ctx_list: List[Dict[str, Any]] = []
        for it in llm_targets:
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
                    "implied_roe_pct": it["implied_roe_pct"],
                    "actual_roe_pct": it.get("actual_roe_pct"),
                    "yoy_profit_growth_pct": it["yoy_profit_growth_pct"],
                    "growth_decel_note": it.get("growth_decel_note") or "",
                    "debt_ratio": it["debt_ratio"],
                    "pe_ttm": it["pe_ttm"],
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
                    tag="quality:check",
                )
            else:
                out = QualityCheckOutput.model_validate_json(llm.chat_json(QUALITY_SYSTEM_PROMPT, user_prompt))
            out_map = {normalize_ashare_code(x.code) or x.code: x for x in out.items}
            for it in passed:
                o = out_map.get(it["code"])
                if o:
                    it["quality_tier"] = o.quality_tier
                    it["moat_logic"] = o.moat_logic
                    it["profit_purity"] = o.profit_purity
        except Exception as exc:
            print(f"[WARN] 好公司 AI 质地复核失败: {exc}", file=sys.stderr)

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "scanned_total": len(raw_list),
        "prefiltered_count": len(prefiltered),
        "qualified_count": len(passed),
        "items": top_items,
        "qualified_items": passed[:120],
    }
    if data_root is not None:
        out_path = Path(data_root) / "topdown" / "quality_screener.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        inter = compute_screener_intersection(data_root)
        payload["intersection_count"] = inter.get("count", 0)
    return payload
