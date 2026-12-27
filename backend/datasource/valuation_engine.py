"""
Stage 43: 独立大资金赔率估值引擎 (Institutional Valuation & Odds Engine)
完全解耦设计：
- 本模块负责抓取/读取估值快照、结合多年收盘价分布计算“共识底价(下跌空间)、合理中枢价(上涨空间)、赔率”。
- 由独立盘后任务 jobs/valuation_daily.py 每日更新落盘至 data/topdown/valuations.json。
- topdown_daily 与看板 API 仅从本地 valuations.json 读取并挂载，不直接发起估值网络请求。
"""

from __future__ import annotations

import json
import os
import math
import threading
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from datasource import adjust
from datasource.global_market_fetcher import fetch_ashare_kline_tencent, normalize_ashare_code
from datasource.local_data_adapter import _infer_weinstein_stage



_EM_LOCK = threading.Lock()
_EM_LAST_TS = 0.0


def _em_throttle(min_interval: float = 0.15) -> None:
    global _EM_LAST_TS
    with _EM_LOCK:
        now = time.monotonic()
        wait = min_interval - (now - _EM_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _EM_LAST_TS = time.monotonic()


def _percentile(values: Sequence[float], q: float) -> float:
    """线性插值分位数 (q in [0, 1])。"""
    clean = sorted(float(v) for v in values if v is not None and float(v) > 0)
    if not clean:
        return 0.0
    if len(clean) == 1:
        return clean[0]
    pos = max(0.0, min(1.0, q)) * (len(clean) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return clean[lo]
    frac = pos - lo
    return clean[lo] * (1.0 - frac) + clean[hi] * frac


def infer_valuation_model(sector_or_theme: str = "") -> str:
    """根据行业/主题自动匹配大资金估值锚类型: dividend | cyclical | growth。"""
    text = str(sector_or_theme or "").lower()
    if any(k in text for k in ("红利", "煤炭", "银行", "公用事业", "电力", "水电", "火电", "高速")):
        return "dividend"
    if any(k in text for k in ("电池", "储能")):
        return "growth"
    if any(
        k in text
        for k in (
            "周期", "航运", "水上运输", "水运", "油运", "集运", "造船", "海工", "养殖", "生猪",
            "化工", "铜", "铝", "有色", "稀土", "锂", "钨", "锑", "钢铁", "水泥",
        )
    ):
        return "cyclical"
    return "growth"


def _to_eastmoney_secid(code: str) -> Optional[str]:
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return None
    if norm.startswith("sh"):
        return f"1.{norm[2:]}"
    if norm.startswith(("sz", "bj")):
        return f"0.{norm[2:]}"
    return None


def fetch_eastmoney_valuation_snapshot(code: str, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    """从东方财富公开接口获取单只A股实时价格、PB、PE(TTM)、股息率与总市值。"""
    secid = _to_eastmoney_secid(code)
    if not secid:
        return None
    params = urllib.parse.urlencode(
        {
            "secid": secid,
            "fields": "f43,f48,f57,f58,f116,f162,f167,f168,f171",
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
        }
    )
    url = f"https://push2.eastmoney.com/api/qt/stock/get?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://quote.eastmoney.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        d = raw.get("data") or {}
        if not d:
            return None

        def _num(val: Any, scale: float = 1.0) -> Optional[float]:
            if val is None or val == "-" or val == "":
                return None
            try:
                return round(float(val) / scale, 4)
            except Exception:
                return None

        price = _num(d.get("f43"), 100.0)
        pe_ttm = _num(d.get("f162"), 100.0)
        pb = _num(d.get("f167"), 100.0)
        total_mv_raw = _num(d.get("f116"), 1.0)
        amount_today_raw = _num(d.get("f48"), 1.0)
        turnover_pct = _num(d.get("f168"), 100.0)
        # 东方财富 f171 常见为百分比*100 或直接百分比，做安全归一化
        div_raw = _num(d.get("f171"), 1.0)
        dividend_yield_pct = None
        if div_raw is not None:
            dividend_yield_pct = round(div_raw / 100.0 if div_raw > 25 else div_raw, 2)

        if not price or price <= 0:
            return None
        return {
            "code": normalize_ashare_code(code),
            "name": str(d.get("f58") or "").strip(),
            "price": round(price, 2),
            "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
            "pb": round(pb, 2) if pb is not None else None,
                "dividend_yield_pct": dividend_yield_pct,
            "total_mv_yi": round(total_mv_raw / 1e8, 2) if total_mv_raw else None,
            "amount_today_yi": round(amount_today_raw / 1e8, 3) if amount_today_raw is not None else None,
            "turnover_pct": round(turnover_pct, 2) if turnover_pct is not None else None,
        }
    except Exception:
        return None



def fetch_tencent_valuation_snapshot(code: str, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    """优先使用腾讯 qt.gtimg.cn 获取单只 A 股实时价格、PB、PE(TTM)、成交额与总市值（低反爬风险）。"""
    norm = normalize_ashare_code(code)
    if not norm:
        return None
    url = f"https://qt.gtimg.cn/q={norm}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://gu.qq.com/",
            "Connection": "close",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("gbk", errors="ignore")
        if '="' not in raw:
            return None
        body = raw.split('="', 1)[1].rstrip('";\r\n ').strip()
        parts = body.split("~")
        if len(parts) < 47:
            return None

        def _f(idx: int) -> Optional[float]:
            val = parts[idx] if idx < len(parts) else ""
            if not val or val == "-":
                return None
            try:
                return float(val)
            except Exception:
                return None

        price = _f(3)
        if not price or price <= 0:
            return None
        amt_wan = _f(37)
        turnover_pct = _f(38)
        pe_ttm = _f(39)
        total_mv_yi = _f(45)
        pb = _f(46)
        return {
            "code": norm,
            "name": str(parts[1] or "").strip(),
            "price": round(price, 2),
            "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
            "pb": round(pb, 2) if pb is not None else None,
            "dividend_yield_pct": None,
            "total_mv_yi": round(total_mv_yi, 2) if total_mv_yi is not None else None,
            "amount_today_yi": round(amt_wan / 10000.0, 3) if amt_wan is not None else None,
            "turnover_pct": round(turnover_pct, 2) if turnover_pct is not None else None,
        }
    except Exception:
        return None


def fetch_valuation_snapshot(code: str, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    """统一估值快照入口：优先腾讯 qt.gtimg.cn，失败后兜底东财。"""
    snap = fetch_tencent_valuation_snapshot(code, timeout=timeout)
    if snap and snap.get("price"):
        return snap
    return fetch_eastmoney_valuation_snapshot(code, timeout=timeout)


def compute_institutional_odds(
    *,
    code: str,
    price: float,
    closes: Sequence[float],
    pb: Optional[float] = None,
    pe_ttm: Optional[float] = None,
    dividend_yield_pct: Optional[float] = None,
    avg_3y_dps: Optional[float] = None,
    deduct_eps_ttm: Optional[float] = None,
    weinstein_stage: Optional[int] = None,
    sector_or_theme: str = "",
    name: str = "",
    date: str = "",
    pe_series_real: Optional[Sequence[float]] = None,
    pb_series_real: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """
    大资金赔率估值核心计算：
    - 先算共识底价 floor_price (P_floor) 与下跌空间 downside_pct
    - 再算合理中枢价 mid_price (P_mid) 与上涨空间 upside_pct
    - 得出赔率 odds = upside / downside
    """
    cur_price = float(price or 0.0)
    valid_closes = [float(c) for c in closes if c is not None and float(c) > 0]
    if cur_price <= 0 and valid_closes:
        cur_price = valid_closes[-1]
    if cur_price <= 0:
        return {}

    model = infer_valuation_model(sector_or_theme)
    p15 = _percentile(valid_closes, 0.15) if valid_closes else cur_price * 0.85
    p50 = _percentile(valid_closes, 0.50) if valid_closes else cur_price * 1.15
    hi = max(valid_closes) if valid_closes else cur_price
    lo = min(valid_closes) if valid_closes else cur_price
    price_pos_pct = round(((cur_price - lo) / (hi - lo) * 100.0), 1) if hi > lo else 50.0
    drawdown_from_high_pct = round(((cur_price - hi) / hi * 100.0), 1) if hi > 0 else 0.0

    # 推算当前每股净资产(bps)、每股收益(eps_ttm/deduct_eps_ttm)、保守可持续每股分红(stable_dps)
    bps = (cur_price / pb) if (pb and pb > 0) else None
    eps_ttm = (cur_price / pe_ttm) if (pe_ttm and pe_ttm > 0) else None
    # 扣非与归母取孰低，防止一次性卖资产/补贴虚低PE
    if deduct_eps_ttm is not None:
        effective_eps = min(eps_ttm, deduct_eps_ttm) if eps_ttm is not None else deduct_eps_ttm
    else:
        effective_eps = eps_ttm

    ttm_dps = (cur_price * (dividend_yield_pct / 100.0)) if (dividend_yield_pct and dividend_yield_pct > 0) else None
    # 假红利防护1：优先取 3 年平均分红与 TTM 分红的较低值（防单年特别分红虚高）
    if avg_3y_dps is not None and avg_3y_dps > 0:
        stable_dps = min(ttm_dps, avg_3y_dps) if ttm_dps else avg_3y_dps
    else:
        stable_dps = ttm_dps

    # 假红利防护2：盈利覆盖校验（扣非或归母盈利无法覆盖分红的 90% 即透支派息 > 110%，不可持续）
    dividend_sustainable = True
    div_warn_reason = ""
    if stable_dps and stable_dps > 0:
        if effective_eps is not None and effective_eps <= 0:
            dividend_sustainable = False
            div_warn_reason = "扣非/归母亏损中分红不可持续"
        elif effective_eps is not None and stable_dps > effective_eps * 1.1:
            dividend_sustainable = False
            div_warn_reason = f"派息透支盈利(分红{stable_dps:.2f}>EPS {effective_eps:.2f})"

    floor_price = 0.0
    mid_price = 0.0
    anchor_note = ""

    if model == "dividend" and stable_dps and stable_dps > 0 and dividend_sustainable:
        # 红利型（已剔除特别分红虚高且盈利可覆盖）：5.0% 股息率作共识硬底，3.5% 作合理估值中枢
        floor_price = stable_dps / 0.05
        mid_price = stable_dps / 0.035
        stable_yield_pct = stable_dps / cur_price * 100.0
        anchor_note = f"5.0%可持续股息底 · 3.5%中枢(3年稳定股息{stable_yield_pct:.2f}%)"
    elif model == "dividend" and not dividend_sustainable and bps and bps > 0 and valid_closes:
        # 假红利退化为资产底并提示警告
        pb_series = [c / bps for c in valid_closes]
        pb_p15 = max(0.6, _percentile(pb_series, 0.15))
        pb_p50 = max(pb_p15 * 1.20, _percentile(pb_series, 0.50))
        floor_price = bps * pb_p15
        mid_price = bps * pb_p50
        anchor_note = f"⚠️ {div_warn_reason}，降级PB15%底({pb_p15:.2f}x)"
    elif model == "growth":
        # 成长制造：按扣非与归母孰低判断，严禁卖资产虚低PE及亏损降级套用重资产PB底
        eff_pe = (cur_price / effective_eps) if (effective_eps and effective_eps > 0) else None
        if not effective_eps or effective_eps <= 0 or (eff_pe is not None and eff_pe > 120):
            return {
                "code": normalize_ashare_code(code),
                "name": name,
                "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "valuation_model": model,
                "price": round(cur_price, 2),
                "pb": pb,
                "pb_percentile": None,
                "pe_ttm": pe_ttm,
                "deduct_pe_ttm": round(eff_pe, 2) if eff_pe is not None else None,
                "dividend_yield_pct": dividend_yield_pct,
                "price_pos_pct": price_pos_pct,
                "drawdown_from_high_pct": drawdown_from_high_pct,
                "floor_price": None,
                "downside_pct": None,
                "mid_price": None,
                "upside_pct": None,
                "odds": None,
                "odds_tier": "NO_FLOOR",
                "odds_label": "无扣非盈利底锚",
                "anchor_note": "成长股扣非/归母亏损或微利(PE>120/负)，谨防伪低PE与下杀",
            }
        real_pe_clean = [float(x) for x in (pe_series_real or []) if x is not None and 0 < float(x) <= 150.0]
        if len(real_pe_clean) >= 30:
            pe_series = real_pe_clean
            pe_p15_raw = max(8.0, _percentile(pe_series, 0.15))
            pe_floor = min(22.0, pe_p15_raw)
            pe_p50_raw = max(pe_floor * 1.25, _percentile(pe_series, 0.50))
            pe_mid = min(38.0, max(pe_floor * 1.25, pe_p50_raw))
            anchor_note = f"真实历史PE15%分位({pe_floor:.1f}x)作底 · 中枢({pe_mid:.1f}x)"
        else:
            pe_series = [c / effective_eps for c in valid_closes] if valid_closes else [eff_pe]
            pe_p15_raw = max(8.0, _percentile(pe_series, 0.15))
            pe_floor = min(22.0, pe_p15_raw)
            pe_p50_raw = max(pe_floor * 1.25, _percentile(pe_series, 0.50))
            pe_mid = min(38.0, max(pe_floor * 1.25, pe_p50_raw))
            anchor_note = f"扣非去泡沫盈利底(PE {pe_floor:.1f}x) · 中枢(PE {pe_mid:.1f}x)"
        floor_price = effective_eps * pe_floor
        mid_price = effective_eps * pe_mid
    elif bps and bps > 0 and valid_closes:
        # 强周期/重资产（或亏损成长股兜底）：历史 PB 15% 分位作重置成本底，50% 分位作均值回归中枢
        real_pb_clean = [float(x) for x in (pb_series_real or []) if x is not None and 0 < float(x) <= 20.0]
        if len(real_pb_clean) >= 30:
            pb_series = real_pb_clean
            pb_p15 = max(0.5, _percentile(pb_series, 0.15))
            pb_p50 = max(pb_p15 * 1.20, _percentile(pb_series, 0.50))
            anchor_note = f"真实历史PB15%分位({pb_p15:.2f}x)作底 · 中枢({pb_p50:.2f}x)"
        else:
            pb_series = [c / bps for c in valid_closes]
            pb_p15 = max(0.6, _percentile(pb_series, 0.15))
            pb_p50 = max(pb_p15 * 1.20, _percentile(pb_series, 0.50))
            anchor_note = f"PB15%分位({pb_p15:.2f}x)作底 · 中枢PB({pb_p50:.2f}x)"
        floor_price = bps * pb_p15
        mid_price = bps * pb_p50
    else:
        # 纯价格分位兜底
        floor_price = p15
        mid_price = max(p50, p15 * 1.20)
        anchor_note = "多年价格15%分位作底 · 50%分位作中枢"

    floor_price = round(max(0.01, floor_price), 2)
    mid_price = round(max(floor_price * 1.05, mid_price), 2)

    # 下跌空间 (正数表示离底价还有多少跌幅风险；<=0 表示现价已跌破共识底价)
    downside_risk_pct = round((cur_price - floor_price) / cur_price * 100.0, 1)
    # 展示口径：未破底显示 -10.4% 下跌空间；已破底时下方配合“已破底”提示
    downside_display_pct = round((floor_price - cur_price) / cur_price * 100.0, 1)
    upside_pct = round((mid_price - cur_price) / cur_price * 100.0, 1)

    inferred_stage = weinstein_stage
    if inferred_stage is None and valid_closes:
        inferred_stage = _infer_weinstein_stage(valid_closes)

    # 强周期高景气期防PB锚失真：当ROE>=15%且动态PE<=15x，但历史PB中枢显著低于现价(<0.85x)时，提示高景气PB锚失真
    eff_roe_pct: Optional[float] = None
    if pb and pb > 0 and pe_ttm and pe_ttm > 0:
        roe_ttm = (pb / pe_ttm) * 100.0
        if deduct_eps_ttm is not None and bps and bps > 0:
            roe_ded = (deduct_eps_ttm / bps) * 100.0
            eff_roe_pct = min(roe_ttm, roe_ded)
        else:
            eff_roe_pct = roe_ttm

    boom_pb_distorted = (
        model == "cyclical"
        and eff_roe_pct is not None
        and eff_roe_pct >= 15.0
        and pe_ttm is not None
        and 0 < pe_ttm <= 15.0
        and mid_price < cur_price * 0.85
    )

    below_floor = cur_price <= floor_price
    if boom_pb_distorted:
        odds = None
        odds_tier = "BOOM_PB_DISTORTED"
        odds_label = f"高景气PB锚失真(ROE~{eff_roe_pct:.0f}% · PE {pe_ttm:.1f}x)"
        rank_score = 0.8 if inferred_stage == 4 else 1.4
        anchor_note = f"⚠️ 景气高点ROE({eff_roe_pct:.1f}%)跃升导致历史PB({pb_p50:.2f}x)失真，当前动态PE {pe_ttm:.1f}x，严禁机械套用历史底价"
    elif below_floor and upside_pct > 0:
        odds = None
        if inferred_stage == 4:
            odds_tier = "BELOW_FLOOR_FALLING"
            odds_label = "破底未止跌(等第1阶段企稳)"
            rank_score = round(1.2 + min(0.29, max(0.0, upside_pct) / 1000.0), 4)
        else:
            odds_tier = "BELOW_FLOOR_STABLE"
            odds_label = "破底企稳(已入安全区)"
            rank_score = round(5.0 + min(4.9, max(0.0, upside_pct) / 100.0), 4)
    else:
        if upside_pct <= 0:
            odds = 0.0
        elif downside_risk_pct <= 1.0:
            odds = round(min(9.9, upside_pct / 1.0), 2)
        else:
            odds = round(min(9.9, upside_pct / downside_risk_pct), 2)

        rank_score = float(odds)
        if odds >= 2.5:
            odds_tier = "HIGH_ODDS"
            odds_label = "高赔率安全垫"
        elif odds >= 1.5:
            odds_tier = "MEDIUM_ODDS"
            odds_label = "赔率中等"
        else:
            odds_tier = "LOW_ODDS"
            odds_label = "赔率偏低"

    real_pe_hist = [float(x) for x in (pe_series_real or []) if x is not None and 0 < float(x) <= 150.0]
    real_pb_hist = [float(x) for x in (pb_series_real or []) if x is not None and 0 < float(x) <= 20.0]
    pe_pct = None
    if pe_ttm is not None and float(pe_ttm) > 0 and len(real_pe_hist) >= 30:
        pe_pct = round(sum(1 for x in real_pe_hist if x <= float(pe_ttm)) / len(real_pe_hist) * 100.0, 1)

    pb_pct = None
    if pb is not None and float(pb) > 0 and len(real_pb_hist) >= 30:
        pb_pct = round(sum(1 for x in real_pb_hist if x <= float(pb)) / len(real_pb_hist) * 100.0, 1)
    elif bps and bps > 0 and valid_closes and pb is not None:
        pb_vals = [c / bps for c in valid_closes]
        pb_pct = round(sum(1 for x in pb_vals if x <= pb) / len(pb_vals) * 100.0, 1)

    val_src = "baostock_real" if (len(real_pe_hist) >= 30 or len(real_pb_hist) >= 30) else "synthetic"

    return {
        "code": normalize_ashare_code(code),
        "name": name,
        "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "valuation_model": model,
        "valuation_source": val_src,
        "price": round(cur_price, 2),
        "pb": pb,
        "pb_percentile": pb_pct,
        "pe_percentile": pe_pct,
        "pe_ttm": pe_ttm,
        "dividend_yield_pct": (
            round(float(dividend_yield_pct), 2)
            if dividend_yield_pct is not None
            else (round(float(avg_3y_dps) / cur_price * 100.0, 2) if (avg_3y_dps and cur_price > 0) else None)
        ),
        "price_pos_pct": price_pos_pct,
        "drawdown_from_high_pct": drawdown_from_high_pct,
        "floor_price": floor_price,
        "downside_pct": downside_display_pct,
        "mid_price": mid_price,
        "upside_pct": upside_pct,
        "weinstein_stage": inferred_stage,
        "below_floor": below_floor,
        "odds": odds,
        "rank_score": rank_score,
        "odds_tier": odds_tier,
        "odds_label": odds_label,
        "anchor_note": anchor_note,
    }



ST_HIGH_KEYWORDS = (
    "退市风险警示",
    "其他风险警示",
    "实施退市风险",
    "可能被实施",
    "将被实施",
    "立案调查",
    "证监会立案",
    "行政处罚事先告知",
    "资金占用",
    "违规担保",
    "无法表示意见",
    "否定意见",
    "净资产为负",
)

ST_ROUTINE_EXEMPT_KEYWORDS = (
    "情况汇总表",
    "汇总表",
    "专项说明",
    "专项审核报告",
    "专项报告",
    "鉴证报告",
    "核查意见",
    "撤销退市风险警示",
    "撤销其他风险警示",
    "不适用",
)

ST_FORCE_RISK_OVERRIDE = (
    "违规",
    "责令改正",
    "未归还",
    "无法归还",
    "立案",
    "处罚",
    "警示函",
)

ST_WARN_KEYWORDS = (
    "业绩预亏",
    "大幅亏损",
    "连续亏损",
    "持续经营能力存在重大不确定性",
    "破产重整",
    "重整",
    "低于1元",
)


def fetch_eastmoney_risk_notices(code: str, page_size: int = 25, timeout: float = 6.0) -> List[Dict[str, str]]:
    """拉取东方财富个股最近公告标题与日期，用于检索审计意见/占款/立案/ST公告线索。"""
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return []
    stock_code = norm[2:]
    params = urllib.parse.urlencode(
        {
            "sr": "-1",
            "page_size": str(page_size),
            "page_index": "1",
            "ann_type": "A",
            "client_source": "web",
            "stock_list": stock_code,
        }
    )
    url = f"https://np-anotice-stock.eastmoney.com/api/security/ann?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://data.eastmoney.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = (raw.get("data") or {}).get("list") or []
        out: List[Dict[str, str]] = []
        for r in rows:
            title = str(r.get("title") or r.get("title_ch") or "").strip()
            dt = str(r.get("notice_date") or "")[:10]
            if title:
                out.append({"title": title, "date": dt})
        return out
    except Exception:
        return []


def fetch_eastmoney_financial_reports(code: str, page_size: int = 8, timeout: float = 6.0) -> List[Dict[str, Any]]:
    """优先拉取东财 RPT_F10_FINANCE_MAINFINADATA (含扣非净利润 KCFJCXSYJLR)，失败则回退 RPT_LICO_FN_CPD。"""
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return []
    stock_code = norm[2:]
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
    try:
        params = urllib.parse.urlencode(
            {
                "reportName": "RPT_F10_FINANCE_MAINFINADATA",
                "columns": "SECURITY_CODE,REPORT_DATE,TOTALOPERATEREVE,PARENTNETPROFIT,KCFJCXSYJLR,BPS,ZCFZL",
                "filter": f'(SECURITY_CODE="{stock_code}")',
                "pageSize": str(page_size),
                "sortColumns": "REPORT_DATE",
                "sortTypes": "-1",
                "source": "WEB",
                "client": "WEB",
            }
        )
        _em_throttle()
        url = f"https://datacenter-web.eastmoney.com/api/data/v1/get?{params}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = (raw.get("result") or {}).get("data") or []
        if rows:
            out: List[Dict[str, Any]] = []
            for r in rows:
                rdate = str(r.get("REPORT_DATE") or "")[:10]
                if not rdate:
                    continue
                out.append(
                    {
                        "report_date": rdate,
                        "revenue": float(r["TOTALOPERATEREVE"]) if r.get("TOTALOPERATEREVE") is not None else None,
                        "net_profit": float(r["PARENTNETPROFIT"]) if r.get("PARENTNETPROFIT") is not None else None,
                        "deduct_net_profit": float(r["KCFJCXSYJLR"]) if r.get("KCFJCXSYJLR") is not None else None,
                        "bps": float(r["BPS"]) if r.get("BPS") is not None else None,
                        "debt_ratio": float(r["ZCFZL"]) if r.get("ZCFZL") is not None else None,
                    }
                )
            if out:
                return out
    except Exception:
        pass

    try:
        params = urllib.parse.urlencode(
            {
                "reportName": "RPT_LICO_FN_CPD",
                "columns": "SECURITY_CODE,REPORTDATE,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,BPS",
                "filter": f'(SECURITY_CODE="{stock_code}")',
                "pageSize": str(page_size),
                "sortColumns": "REPORTDATE",
                "sortTypes": "-1",
                "source": "WEB",
                "client": "WEB",
            }
        )
        _em_throttle()
        url = f"https://datacenter-web.eastmoney.com/api/data/v1/get?{params}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = (raw.get("result") or {}).get("data") or []
        out = []
        for r in rows:
            rdate = str(r.get("REPORTDATE") or "")[:10]
            if not rdate:
                continue
            out.append(
                {
                    "report_date": rdate,
                    "revenue": float(r["TOTAL_OPERATE_INCOME"]) if r.get("TOTAL_OPERATE_INCOME") is not None else None,
                    "net_profit": float(r["PARENT_NETPROFIT"]) if r.get("PARENT_NETPROFIT") is not None else None,
                    "deduct_net_profit": None,
                    "bps": float(r["BPS"]) if r.get("BPS") is not None else None,
                }
            )
        return out
    except Exception:
        return []


def fetch_eastmoney_dividend_history(code: str, years: int = 3, timeout: float = 6.0) -> Optional[float]:
    """拉取东财 RPT_SHAREBONUS_DET 近 N 个年度的年均税前每股分红 (PRETAX_BONUS_RMB / 10)。"""
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return None
    stock_code = norm[2:]
    params = urllib.parse.urlencode(
        {
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "SECURITY_CODE,REPORT_DATE,EX_DIVIDEND_DATE,PRETAX_BONUS_RMB",
            "filter": f'(SECURITY_CODE="{stock_code}")',
            "pageSize": "16",
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
    )
    url = f"https://datacenter-web.eastmoney.com/api/data/v1/get?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://data.eastmoney.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = (raw.get("result") or {}).get("data") or []
        by_year: Dict[str, float] = {}
        for r in rows:
            ex_dt = str(r.get("EX_DIVIDEND_DATE") or "")[:10]
            rdate = str(r.get("REPORT_DATE") or "")[:10]
            bonus10 = r.get("PRETAX_BONUS_RMB")
            if not ex_dt or bonus10 is None:
                continue
            yr = rdate[:4] or ex_dt[:4]
            by_year[yr] = by_year.get(yr, 0.0) + float(bonus10) / 10.0
        if not by_year:
            return None
        recent_years = sorted(by_year.keys(), reverse=True)[:years]
        return round(sum(by_year[y] for y in recent_years) / len(recent_years), 4)
    except Exception:
        return None





_BS_LOCK = threading.Lock()
_BS_LOGGED_IN = False


def _to_baostock_code(code: str) -> Optional[str]:
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return None
    return f"{norm[:2]}.{norm[2:]}"


def _ensure_baostock_login():
    global _BS_LOGGED_IN
    import baostock as bs  # type: ignore
    if not _BS_LOGGED_IN:
        lg = bs.login()
        if getattr(lg, "error_code", "1") != "0":
            return None
        _BS_LOGGED_IN = True
    return bs


def fetch_baostock_financial_reports(
    code: str,
    page_size: int = 8,
    existing_reports: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """优先使用 Baostock 增量获取缺失的季度利润与资产负债数据（跳过已有完整缓存的旧季度）。"""
    global _BS_LOGGED_IN
    bs_code = _to_baostock_code(code)
    if not bs_code:
        return []
    now_dt = datetime.now(timezone.utc)
    now_year = now_dt.year
    existing_list = list(existing_reports or [])
    by_date: Dict[str, Dict[str, Any]] = {
        str(r.get("report_date") or "")[:10]: dict(r)
        for r in existing_list
        if r.get("report_date")
    }
    cached_yqs = {
        yq for dt in by_date.keys()
        if (yq := _report_date_to_yq(dt)) is not None
        and by_date[dt].get("net_profit") is not None
    }
    # 按从新到旧生成目标季度；若已有缓存则跳过已齐全季度，只查缺失的最新季度
    target_yqs: List[tuple[int, int]] = []
    for yr in (now_year, now_year - 1, now_year - 2):
        for q in (4, 3, 2, 1):
            if yr == now_year and (q - 1) * 3 >= now_dt.month:
                continue
            if (yr, q) in cached_yqs:
                continue
            target_yqs.append((yr, q))
    if not target_yqs:
        return sorted(by_date.values(), key=lambda x: x["report_date"], reverse=True)[:page_size]
    # 已有缓存时最多只补查前 2 个缺失季度，砍掉 90% 无效 RPC
    if existing_list:
        target_yqs = target_yqs[:2]

    with _BS_LOCK:
        try:
            bs = _ensure_baostock_login()
            if bs is None:
                return existing_list[:page_size]
            for yr, q in target_yqs:
                rs_p = bs.query_profit_data(code=bs_code, year=yr, quarter=q)
                if getattr(rs_p, "error_code", "") != "0":
                    continue
                while rs_p.next():
                    row = rs_p.get_row_data()
                    # [code, pubDate, statDate, roeAvg, npMargin, gpMargin, netProfit, epsTTM, MBRevenue, totalShare, liqaShare]
                    if len(row) < 9 or not row[2]:
                        continue
                    sdate = str(row[2])[:10]
                    entry = by_date.setdefault(sdate, {"report_date": sdate, "revenue": None, "net_profit": None, "deduct_net_profit": None, "bps": None, "debt_ratio": None, "roe_pct": None})
                    try:
                        if row[8]:
                            entry["revenue"] = float(row[8])
                    except Exception:
                        pass
                    try:
                        if row[6]:
                            entry["net_profit"] = float(row[6])
                    except Exception:
                        pass
                    try:
                        if row[3]:
                            rval = float(row[3])
                            entry["roe_pct"] = round(rval * 100.0 if abs(rval) <= 1.5 else rval, 2)
                    except Exception:
                        pass

                rs_b = bs.query_balance_data(code=bs_code, year=yr, quarter=q)
                if getattr(rs_b, "error_code", "") == "0":
                    while rs_b.next():
                        row = rs_b.get_row_data()
                        # [code, pubDate, statDate, currentRatio, quickRatio, cashRatio, YOYLiability, liabilityToAsset, assetToEquity]
                        if len(row) < 8 or not row[2]:
                            continue
                        sdate = str(row[2])[:10]
                        entry = by_date.setdefault(sdate, {"report_date": sdate, "revenue": None, "net_profit": None, "deduct_net_profit": None, "bps": None, "debt_ratio": None, "roe_pct": None})
                        try:
                            if row[7]:
                                # Baostock liabilityToAsset 为小数(如 0.65 -> 65.0%)
                                val = float(row[7])
                                entry["debt_ratio"] = round(val * 100.0 if val <= 1.5 else val, 2)
                        except Exception:
                            pass
            if not by_date:
                return []
            out = sorted(by_date.values(), key=lambda x: x["report_date"], reverse=True)
            return out[:page_size]
        except Exception:
            _BS_LOGGED_IN = False
            return []




_RAW_KLINES_CACHE: Dict[str, Any] = {"path": "", "mtime": 0.0, "data": {}}


def _load_raw_klines_cached(raw_path: Path) -> Dict[str, Any]:
    if not raw_path.exists():
        return {}
    try:
        mt = raw_path.stat().st_mtime
        p_str = str(raw_path)
        if _RAW_KLINES_CACHE["path"] == p_str and _RAW_KLINES_CACHE["mtime"] == mt:
            return _RAW_KLINES_CACHE["data"]
        data = json.loads(raw_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _RAW_KLINES_CACHE["path"] = p_str
            _RAW_KLINES_CACHE["mtime"] = mt
            _RAW_KLINES_CACHE["data"] = data
            return data
    except Exception:
        pass
    return {}


def _normalize_local_bars(series: Any) -> List[list]:
    if isinstance(series, dict):
        series = series.get("nodes") or series.get("bars") or series.get("klines") or []
    if not isinstance(series, list):
        return []
    out: List[list] = []
    for row in series:
        if isinstance(row, list) and len(row) >= 6:
            out.append(row)
        elif isinstance(row, dict):
            dt = str(row.get("date") or row.get("dt") or "")
            o = float(row.get("open") or 0.0)
            c = float(row.get("close") or 0.0)
            h = float(row.get("high") or 0.0)
            l = float(row.get("low") or 0.0)
            v = float(row.get("volume") or row.get("vol") or 0.0)
            amt = float(row.get("amount") or 0.0)
            if dt and c > 0:
                out.append([dt, o, c, h, l, v, amt] if amt > 0 else [dt, o, c, h, l, v])
    return out


def load_cached_kline(code: str, lookback: int = 750) -> List[list]:
    """
    优先读取本地 K 线数据（零网络请求）：
    1. data/topdown/kline_cache/<code>.json（Baostock 全市场离线缓存）
    2. data/raw/klines.json（主项目 EOD 落盘的 K 线库，按 mtime 内存缓存）
    """
    norm = normalize_ashare_code(code)
    if not norm:
        return []
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    root = Path(env_dir) if env_dir else (Path(__file__).resolve().parents[1] / "data")

    p = root / "topdown" / "kline_cache" / f"{norm}.json"
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            bars = data.get("bars") or []
            if isinstance(bars, list) and bars:
                return adjust.view(bars)[-lookback:]
        except Exception:
            pass

    from datasource.kline_store import is_stock
    if is_stock(norm):
        return []          # 个股只认 kline_cache
    raw_data = _load_raw_klines_cached(root / "raw" / "klines.json")
    series = raw_data.get(norm) or raw_data.get(norm[2:])
    if series:
        norm_bars = _normalize_local_bars(series)
        if norm_bars:
            return norm_bars[-lookback:]
    return []


def fetch_baostock_kline(code: str, lookback: int = 750) -> List[list]:
    """备用 K 线源：使用已登录的 Baostock 会话拉取前复权日线 [date, open, close, high, low, volume(手), amount(元)]。"""
    global _BS_LOGGED_IN
    bs_code = _to_baostock_code(code)
    if not bs_code:
        return []
    end_dt = datetime.now(timezone.utc)
    # 交易日约占自然日 67%，按 lookback * 1.65 回溯确保足够
    start_dt = end_dt - timedelta(days=max(120, int(lookback * 1.65)))
    with _BS_LOCK:
        try:
            bs = _ensure_baostock_login()
            if bs is None:
                return []
            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,open,close,high,low,volume,amount",
                start_date=start_dt.strftime("%Y-%m-%d"),
                end_date=end_dt.strftime("%Y-%m-%d"),
                frequency="d",
                adjustflag="2",
            )
            if getattr(rs, "error_code", "") != "0":
                return []
            out: List[list] = []
            while rs.next():
                row = rs.get_row_data()
                if len(row) < 7 or not row[0]:
                    continue
                try:
                    dt = str(row[0])
                    o = float(row[1]) if row[1] else 0.0
                    c = float(row[2]) if row[2] else 0.0
                    h = float(row[3]) if row[3] else 0.0
                    l = float(row[4]) if row[4] else 0.0
                    vol_shares = float(row[5]) if row[5] else 0.0
                    amt_rmb = float(row[6]) if row[6] else 0.0
                    if c > 0:
                        out.append([dt, o, c, h, l, vol_shares / 100.0, amt_rmb])
                except Exception:
                    continue
            return out[-lookback:]
        except Exception:
            _BS_LOGGED_IN = False
            return []



def _resolve_ve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (Path(__file__).resolve().parents[1] / "data")


def _financial_cache_ttl_sec(now: Optional[datetime] = None) -> int:
    """只在本地缺应披露的报告期时才用到。披露季(1/4/8/10月) 7 天，其余 30 天。"""
    month = (now or datetime.now()).month
    if month in (1, 4, 8, 10):
        return 7 * 86400
    return 30 * 86400


def _expected_latest_report_date(now: Optional[datetime] = None) -> str:
    """按 A 股法定披露节奏返回当前理应已齐备的最新报告期 YYYY-MM-DD。"""
    dt = now or datetime.now()
    y, m = dt.year, dt.month
    if 5 <= m <= 8:
        return f"{y}-03-31"
    if 9 <= m <= 10:
        return f"{y}-06-30"
    if 11 <= m <= 12:
        return f"{y}-09-30"
    # 1~4 月（年报与一季报披露窗口结束前）
    return f"{y - 1}-09-30"


def _read_disk_cache_raw(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _report_date_to_yq(report_date: str) -> Optional[tuple[int, int]]:
    rd = str(report_date or "")[:10]
    if len(rd) < 10:
        return None
    try:
        yr = int(rd[:4])
        mmdd = rd[5:10]
        if mmdd == "03-31":
            return yr, 1
        if mmdd == "06-30":
            return yr, 2
        if mmdd == "09-30":
            return yr, 3
        if mmdd == "12-31":
            return yr, 4
    except Exception:
        pass
    return None


def _dividend_cache_ttl_sec(now: Optional[datetime] = None) -> int:
    """分红派息集中期（4~8月）缓存 30 天，其余月份缓存 90 天。"""
    month = (now or datetime.now()).month
    if month in (4, 5, 6, 7, 8):
        return 30 * 86400
    return 90 * 86400


def _read_disk_cache(path: Path, ttl_sec: int) -> Any:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ts = float(raw.get("cached_ts") or 0.0)
        if (time.time() - ts) >= ttl_sec:
            return None
        return raw.get("data")
    except Exception:
        return None


def _write_disk_cache(path: Path, code: str, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"code": code, "cached_ts": time.time(), "data": data}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        pass


def fetch_sina_financial_abstract(code: str) -> Dict[str, Dict[str, float]]:
    """新浪关键指标(经 akshare)，返回 {报告期: {bps, equity, deduct_net_profit}}。"""
    import akshare as ak  # 延迟导入，未安装时只影响补数

    norm = normalize_ashare_code(code)
    time.sleep(0.3)  # 限速
    df = ak.stock_financial_abstract(symbol=norm[2:])
    fields = {"每股净资产": "bps", "股东权益合计(净资产)": "equity", "扣非净利润": "deduct_net_profit"}
    out: Dict[str, Dict[str, float]] = {}
    for name, key in fields.items():
        rows = df[df["指标"] == name]
        if rows.empty:
            continue
        for col, val in rows.iloc[0].items():
            col = str(col)
            if len(col) == 8 and col.isdigit() and val == val and val is not None:  # 排除 NaN
                out.setdefault(f"{col[:4]}-{col[4:6]}-{col[6:]}", {})[key] = float(val)
    return out


def _fill_bps_deduct(reports: List[Dict[str, Any]], code: str, cache_path: Optional[Path]) -> List[Dict[str, Any]]:
    """Baostock 不提供 BPS、净资产总额和扣非净利润，用新浪按报告期补齐；补不到则 7 天内不重试。"""
    if not reports or (reports[0].get("equity") is not None and reports[0].get("bps") is not None):
        return reports
    if time.time() - max(float(r.get("sina_checked") or 0.0) for r in reports) < 7 * 86400:
        return reports
    try:
        src_map = fetch_sina_financial_abstract(code)
    except Exception as exc:
        print(f"[WARN] 新浪财务指标 {code} 失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        src_map = {}
    now = time.time()
    for r in reports:
        src = src_map.get(str(r.get("report_date") or "")[:10]) or {}
        for k, v in src.items():
            if r.get(k) is None:
                r[k] = v
        r["sina_checked"] = now
    if cache_path is not None:
        old = _read_disk_cache_raw(cache_path)
        if old:  # 保留原 cached_ts，不影响 Baostock 的刷新周期
            old["data"] = reports
            cache_path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    return reports


def fetch_financial_reports(code: str, page_size: int = 8, use_cache: bool = True) -> List[Dict[str, Any]]:
    """
    统一财报入口（零多余网络请求版）：
    1. 若本地缓存已达到当前法定应披露的最新报告期（如 11~4月已有 YYYY-09-30），直接跳过联网；
    2. 否则仅在 TTL 到期时向 Baostock 增量补查缺失的 1~2 个最新季度并合并落盘；
    3. Baostock 无数据时兜底东财。
    """
    norm = normalize_ashare_code(code)
    cache_path = (_resolve_ve_data_root() / "topdown" / "financial_cache" / f"{norm}.json") if norm else None
    existing: List[Dict[str, Any]] = []
    if use_cache and cache_path is not None:
        raw_cache = _read_disk_cache_raw(cache_path)
        if raw_cache and isinstance(raw_cache.get("data"), list) and raw_cache["data"]:
            existing = raw_cache["data"]
            latest_rd = str(existing[0].get("report_date") or "")[:10]
            expected_rd = _expected_latest_report_date()
            # 规则1：最新报告期已齐备且至少有 2 期历史（满足同比校验），永久免重拉直到下个财报季
            if latest_rd >= expected_rd and len(existing) >= 2:
                return _fill_bps_deduct(existing, code, cache_path)[:page_size]
            # 未齐备但 TTL 未到期，仍直接复用缓存避免频繁空查
            ts = float(raw_cache.get("cached_ts") or 0.0)
            if (time.time() - ts) < _financial_cache_ttl_sec():
                return _fill_bps_deduct(existing, code, cache_path)[:page_size]

    # 规则2：增量只补查缺失的 1~2 个最新季度
    reps = fetch_baostock_financial_reports(code, page_size=max(page_size, 8), existing_reports=existing or None)
    if not reps:
        reps = fetch_eastmoney_financial_reports(code, page_size=page_size)
    if reps and use_cache and cache_path is not None:
        _write_disk_cache(cache_path, norm, reps)
    return _fill_bps_deduct(reps, code, cache_path if use_cache else None)[:page_size]


def fetch_baostock_dividend_history(code: str, years: int = 3) -> Optional[float]:
    """优先使用 Baostock 获取近 N 年年均税前每股分红。"""
    global _BS_LOGGED_IN
    bs_code = _to_baostock_code(code)
    if not bs_code:
        return None
    now_year = datetime.now(timezone.utc).year
    with _BS_LOCK:
        try:
            bs = _ensure_baostock_login()
            if bs is None:
                return None
            by_year: Dict[str, float] = {}
            for yr in range(now_year, now_year - years - 2, -1):
                rs = bs.query_dividend_data(code=bs_code, year=str(yr), yearType="report")
                if getattr(rs, "error_code", "") != "0":
                    continue
                fields = list(getattr(rs, "fields", []) or [])
                idx_div = fields.index("dividCashPsBeforeTax") if "dividCashPsBeforeTax" in fields else -1
                if idx_div < 0:
                    continue
                while rs.next():
                    row = rs.get_row_data()
                    if len(row) <= idx_div or not row[idx_div]:
                        continue
                    try:
                        cash = float(row[idx_div])
                        if cash > 0:
                            by_year[str(yr)] = by_year.get(str(yr), 0.0) + cash
                    except Exception:
                        pass
            if not by_year:
                return None
            recent = sorted(by_year.keys(), reverse=True)[:years]
            return round(sum(by_year[y] for y in recent) / len(recent), 4)
        except Exception:
            _BS_LOGGED_IN = False
            return None


def fetch_dividend_history(code: str, years: int = 3, use_cache: bool = True) -> Optional[float]:
    """统一分红入口：本地缓存(4~8月14天/其余30天) -> Baostock -> 东财兜底。"""
    norm = normalize_ashare_code(code)
    cache_path = (_resolve_ve_data_root() / "topdown" / "dividend_cache" / f"{norm}.json") if norm else None
    if use_cache and cache_path is not None:
        cached = _read_disk_cache(cache_path, _dividend_cache_ttl_sec())
        if isinstance(cached, (int, float)):
            if cached >= 0:
                return float(cached)
            # -1 表示没查到(可能是接口故障)，只缓存 7 天
            if _read_disk_cache(cache_path, 7 * 86400) is not None:
                return None

    div = fetch_baostock_dividend_history(code, years=years)
    if div is None:
        div = fetch_eastmoney_dividend_history(code, years=years)
    if use_cache and cache_path is not None:
        _write_disk_cache(cache_path, norm, -1.0 if div is None else div)
    return div


def fetch_eastmoney_upcoming_unlocks(
    code: str,
    *,
    days_ahead: int = 60,
    today: Optional[str] = None,
    timeout: float = 6.0,
    raise_errors: bool = False,
) -> List[Dict[str, Any]]:
    """拉取东财 RPT_LIFT_STAGE 未来 N 天内的限售股解禁记录。"""
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return []
    stock_code = norm[2:]
    start_dt = today or datetime.now().strftime("%Y-%m-%d")
    end_dt = (datetime.strptime(start_dt, "%Y-%m-%d") + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    params = urllib.parse.urlencode(
        {
            "reportName": "RPT_LIFT_STAGE",
            "columns": "SECURITY_CODE,FREE_DATE,FREE_SHARES,FREE_RATIO",
            "filter": f'(SECURITY_CODE="{stock_code}")' + f"(FREE_DATE>='{start_dt}')(FREE_DATE<='{end_dt}')",
            "pageSize": "10",
            "sortColumns": "FREE_DATE",
            "sortTypes": "1",
            "source": "WEB",
            "client": "WEB",
        }
    )
    url = f"https://datacenter-web.eastmoney.com/api/data/v1/get?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://data.eastmoney.com/",
        },
    )
    try:
        _em_throttle()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        rows = (raw.get("result") or {}).get("data") or []
        out: List[Dict[str, Any]] = []
        for r in rows:
            fdt = str(r.get("FREE_DATE") or "")[:10]
            ratio = float(r.get("FREE_RATIO") or 0.0)
            if fdt:
                out.append({"free_date": fdt, "free_ratio_pct": round(ratio, 2)})
        return out
    except Exception:
        if raise_errors:
            raise
        return []


_UNLOCK_FAILS = {"count": 0, "since": 0.0}
UNLOCK_TTL_SEC, UNLOCK_MAX_FAILS = 7 * 86400, 5


def fetch_upcoming_unlocks_cached(code: str, *, days_ahead: int = 60) -> List[Dict[str, Any]]:
    """本地缓存 7 天；请求失败用旧缓存；连续失败 5 次后一小时内不再请求。"""
    norm = normalize_ashare_code(code)
    if not norm:
        return []
    path = _resolve_ve_data_root() / "topdown" / "unlock_cache" / f"{norm}.json"
    today = datetime.now().strftime("%Y-%m-%d")
    end = (datetime.now() + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    def window(rows):
        return [r for r in rows or [] if today <= r.get("free_date", "") <= end]

    fresh = _read_disk_cache(path, UNLOCK_TTL_SEC)
    if fresh is not None:
        return window(fresh)
    stale = (_read_disk_cache_raw(path) or {}).get("data")
    if _UNLOCK_FAILS["count"] >= UNLOCK_MAX_FAILS:
        if time.time() - _UNLOCK_FAILS["since"] < 3600:
            return window(stale)
        _UNLOCK_FAILS["count"] = 0
    try:
        # 多取 30 天，缓存期内窗口仍然完整
        rows = fetch_eastmoney_upcoming_unlocks(norm, days_ahead=days_ahead + 30, raise_errors=True)
    except Exception as exc:
        _UNLOCK_FAILS["count"] += 1
        _UNLOCK_FAILS["since"] = time.time()
        if _UNLOCK_FAILS["count"] == UNLOCK_MAX_FAILS:
            print(f"[WARN] 解禁接口连续失败({type(exc).__name__})，一小时内跳过；无缓存的股票未做解禁排雷",
                  file=sys.stderr, flush=True)
        return window(stale)
    _UNLOCK_FAILS["count"] = 0
    _write_disk_cache(path, norm, rows)
    return window(rows)


def _annualize_revenue(revenue: Optional[float], report_date: str) -> Optional[float]:
    if revenue is None:
        return None
    mmdd = report_date[5:10]
    factor_map = {"03-31": 4.0, "06-30": 2.0, "09-30": 4.0 / 3.0, "12-31": 1.0}
    return revenue * factor_map.get(mmdd, 1.0)


def _compute_qoq_profit_warning(reports: Sequence[Dict[str, Any]]) -> Optional[str]:
    """从累计季报拆解单季净利润（优先扣非，缺省归母），检测最近一季环比失速(<= -40%)或转亏。"""
    if not reports:
        return None
    by_year: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in reports:
        rd = str(r.get("report_date") or "")[:10]
        if len(rd) != 10:
            continue
        by_year.setdefault(rd[:4], {})[rd[5:10]] = r

    def _pick(rep: Optional[Dict[str, Any]], key: str) -> Optional[float]:
        if not rep or rep.get(key) is None:
            return None
        return float(rep[key])

    q_list: List[Dict[str, Any]] = []
    q_order = [("03-31", None, "Q1"), ("06-30", "03-31", "Q2"), ("09-30", "06-30", "Q3"), ("12-31", "09-30", "Q4")]
    for yr in sorted(by_year.keys(), reverse=True):
        ymap = by_year[yr]
        for mmdd, prev_mmdd, qname in reversed(q_order):
            cur = ymap.get(mmdd)
            if not cur:
                continue
            prev = ymap.get(prev_mmdd) if prev_mmdd else None
            if prev_mmdd and not prev:
                continue
            # 优先使用扣非净利润，若任一季缺失则回退归母净利润
            cur_ded, prev_ded = _pick(cur, "deduct_net_profit"), (_pick(prev, "deduct_net_profit") if prev else 0.0)
            cur_np, prev_np = _pick(cur, "net_profit"), (_pick(prev, "net_profit") if prev else 0.0)
            val: Optional[float] = None
            if cur_ded is not None and (prev is None or prev_ded is not None):
                val = cur_ded - (prev_ded or 0.0)
            elif cur_np is not None and (prev is None or prev_np is not None):
                val = cur_np - (prev_np or 0.0)
            if val is not None:
                q_list.append({"report_date": f"{yr}-{mmdd}", "label": f"{yr}{qname}", "val": val})

    if len(q_list) < 2:
        return None
    latest_q, prev_q = q_list[0], q_list[1]
    prev_val = float(prev_q["val"])
    cur_val = float(latest_q["val"])
    if prev_val <= 0:
        return None
    if cur_val < 0:
        return f"单季盈利转亏({latest_q['label']} {cur_val/1e8:.2f}亿 vs 上季{prev_val/1e8:.2f}亿)"
    qoq_pct = (cur_val - prev_val) / prev_val * 100.0
    if qoq_pct <= -40.0:
        return f"单季盈利环比失速({latest_q['label']}环比{qoq_pct:.0f}%)"
    return None


def check_pre_st_risk(
    code: str,
    *,
    name: str = "",
    price: Optional[float] = None,
    pb: Optional[float] = None,
    total_mv_yi: Optional[float] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    financial_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    严格按沪深交易所现行退市与 ST/*ST 规则提前排雷:
    1. 财务类 *ST 红线: 亏损 + 年化营收 < 3亿(主板) / 1亿(创业板/科创板), 或期末净资产为负;
    2. 交易类退市红线: 面值逼近 1 元(<1.25高危/<1.50预警) 或 总市值逼近 5亿(主板)/3亿(双创);
    3. 规范/审计/立案风险: 结合公司最新公告标题检索占款/担保/非标审计意见/立案调查。
    """
    norm = normalize_ashare_code(code) or str(code)
    stock_num = norm[2:] if len(norm) == 8 else norm
    is_dual = stock_num.startswith(("30", "68"))
    rev_threshold_yi = 1.0 if is_dual else 3.0
    mv_threshold_yi = 3.0 if is_dual else 5.0

    reasons: List[str] = []
    high_hit = False
    warn_hit = False

    upper_name = str(name or "").upper()
    if "ST" in upper_name or "退" in upper_name:
        high_hit = True
        reasons.append(f"名称已含ST/退市标识({name})")

    # 1. 交易类面值与总市值红线
    if price is not None and price > 0:
        if price < 1.25:
            high_hit = True
            reasons.append(f"面值退市高危: 现价 {price:.2f} 元逼近1元红线")
        elif price < 1.50:
            warn_hit = True
            reasons.append(f"低价警示: 现价 {price:.2f} 元(<1.50)")

    if total_mv_yi is not None and total_mv_yi > 0:
        if total_mv_yi < mv_threshold_yi * 1.2:
            high_hit = True
            reasons.append(f"市值退市高危: 总市值 {total_mv_yi:.2f} 亿(红线{mv_threshold_yi:.0f}亿)")
        elif total_mv_yi < mv_threshold_yi * 1.6:
            warn_hit = True
            reasons.append(f"小市值警示: 总市值 {total_mv_yi:.2f} 亿")

    # 2. 财务类 *ST 红线 (净资产为负 + 亏损且营收低于3亿/1亿)
    if pb is not None and pb <= 0:
        high_hit = True
        reasons.append(f"净资产为负(PB={pb})")

    ff = financial_fetcher or fetch_financial_reports
    reports = ff(norm) or []
    if reports:
        latest = reports[0]
        latest_bps = latest.get("bps")
        if latest_bps is not None and latest_bps <= 0:
            high_hit = True
            reasons.append(f"财报净资产为负({latest['report_date']} BPS={latest_bps:.2f})")

        # 检查最新季报(年化)及最近一个完整年报(-12-31)
        annual_reports = [r for r in reports if str(r.get("report_date") or "").endswith("-12-31")]
        check_targets = [latest]
        if annual_reports and annual_reports[0] is not latest:
            check_targets.append(annual_reports[0])

        for rep in check_targets:
            np_val = rep.get("net_profit")
            ded_val = rep.get("deduct_net_profit")
            if np_val is not None and ded_val is not None:
                min_profit = min(np_val, ded_val)
            else:
                min_profit = ded_val if ded_val is not None else np_val
            rev_ann = _annualize_revenue(rep.get("revenue"), rep["report_date"])
            if min_profit is not None and rev_ann is not None:
                rev_ann_yi = rev_ann / 1e8
                if min_profit < 0 and rev_ann_yi < rev_threshold_yi:
                    high_hit = True
                    reasons.append(
                        f"触及*ST财务红线({rep['report_date']} 归母/扣非孰低{min_profit/1e8:.2f}亿 且 年化营收{rev_ann_yi:.2f}亿<{rev_threshold_yi:.0f}亿)"
                    )
                    break
                elif min_profit < 0 and rev_ann_yi < rev_threshold_yi * 1.25:
                    warn_hit = True
                    reasons.append(
                        f"逼近*ST营收红线({rep['report_date']} 归母/扣非孰低亏损 且 年化营收{rev_ann_yi:.2f}亿)"
                    )

    # 3. 规范类/审计意见/立案公告扫描
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    notices = nf(norm) or []
    for n in notices:
        title = str(n.get("title") or "")
        dt = str(n.get("date") or "")
        prefix = f"[{dt}] " if dt else ""
        if any(ex in title for ex in ST_ROUTINE_EXEMPT_KEYWORDS) and not any(ov in title for ov in ST_FORCE_RISK_OVERRIDE):
            continue
        if any(kw in title for kw in ST_HIGH_KEYWORDS):
            high_hit = True
            reasons.append(f"高危公告: {prefix}{title}")
        elif any(kw in title for kw in ST_WARN_KEYWORDS):
            warn_hit = True
            reasons.append(f"警示公告: {prefix}{title}")

    level = "HIGH" if high_hit else ("WARN" if warn_hit else "SAFE")
    return {
        "st_risk_level": level,
        "st_risk_reasons": reasons[:4],
    }


def evaluate_stock_valuation(
    code: str,
    *,
    sector_or_theme: str = "",
    name: str = "",
    closes: Optional[Sequence[float]] = None,
    date: str = "",
    snapshot_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    kline_fetcher: Optional[Callable[[str, int], List[Any]]] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    financial_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    dividend_fetcher: Optional[Callable[[str], Optional[float]]] = None,
    unlock_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """拉取单只标的估值快照与多年收盘价，输出大资金赔率估值字典。"""
    norm = normalize_ashare_code(code)
    if not norm:
        return None

    snap_fn = snapshot_fetcher or fetch_valuation_snapshot
    snap = snap_fn(norm) or {}

    bars: List[Any] = []
    close_list: List[float] = [float(c) for c in (closes or []) if c is not None and float(c) > 0]
    if len(close_list) < 60:
        kf = kline_fetcher or fetch_ashare_kline_tencent
        try:
            bars = load_cached_kline(norm, 750) if kline_fetcher is None else []
            if not bars:
                bars = kf(norm, 750) or []
            if not bars and kline_fetcher is None:
                bars = fetch_baostock_kline(norm, 750) or []
            fetched = [float(b[2]) for b in bars if len(b) >= 3 and float(b[2] or 0) > 0]
            if len(fetched) > len(close_list):
                close_list = fetched
        except Exception:
            pass

    avg_amount_20d_yi: Optional[float] = None
    avg_amount_5d_yi: Optional[float] = None
    vol_ratio_5_20: Optional[float] = None
    if bars:
        amt_20d: List[float] = []
        for b in bars[-20:]:
            if len(b) >= 7 and b[6] is not None and float(b[6] or 0) > 0:
                amt_20d.append(float(b[6]) / 1e8)
            elif len(b) >= 6:
                c_val = float(b[2] or 0)
                v_hand = float(b[5] or 0)
                if c_val > 0 and v_hand >= 0:
                    amt_20d.append(c_val * v_hand * 100.0 / 1e8)
        if amt_20d:
            avg_amount_20d_yi = round(sum(amt_20d) / len(amt_20d), 2)
            amt_5d = amt_20d[-5:]
            if amt_5d:
                avg_amount_5d_yi = round(sum(amt_5d) / len(amt_5d), 2)
                if avg_amount_20d_yi > 0:
                    vol_ratio_5_20 = round(avg_amount_5d_yi / avg_amount_20d_yi, 2)
    if avg_amount_20d_yi is None and snap.get("amount_today_yi") is not None:
        avg_amount_20d_yi = round(float(snap["amount_today_yi"]), 2)

    price = float(snap.get("price") or (close_list[-1] if close_list else 0.0))
    if price <= 0:
        return None

    ff = financial_fetcher or fetch_eastmoney_financial_reports
    reports = ff(norm) or []

    deduct_eps_ttm = None
    total_mv_yi = snap.get("total_mv_yi")
    if reports and total_mv_yi and total_mv_yi > 0 and price > 0:
        latest_rep = reports[0]
        ded_np = latest_rep.get("deduct_net_profit")
        if ded_np is not None:
            ann_ded = _annualize_revenue(ded_np, latest_rep["report_date"])
            shares = (float(total_mv_yi) * 1e8) / price
            if ann_ded is not None and shares > 0:
                deduct_eps_ttm = ann_ded / shares

    avg_3y_dps = None
    if infer_valuation_model(sector_or_theme) == "dividend":
        df = dividend_fetcher or fetch_dividend_history
        avg_3y_dps = df(norm)

    res = compute_institutional_odds(
        code=norm,
        price=price,
        closes=close_list,
        pb=snap.get("pb"),
        pe_ttm=snap.get("pe_ttm"),
        dividend_yield_pct=snap.get("dividend_yield_pct"),
        avg_3y_dps=avg_3y_dps,
        deduct_eps_ttm=deduct_eps_ttm,
        sector_or_theme=sector_or_theme,
        name=name or str(snap.get("name") or ""),
        date=date,
        pe_series_real=[b[7] for b in bars if len(b) >= 8 and b[7] is not None] if bars else None,
        pb_series_real=[b[8] for b in bars if len(b) >= 9 and b[8] is not None] if bars else None,
    )
    if res:
        if snap.get("total_mv_yi") is not None:
            res["total_mv_yi"] = snap["total_mv_yi"]
        risk = check_pre_st_risk(
            norm,
            name=name or str(snap.get("name") or ""),
            price=price,
            pb=snap.get("pb"),
            total_mv_yi=snap.get("total_mv_yi"),
            notice_fetcher=notice_fetcher,
            financial_fetcher=(lambda _c: reports) if reports else financial_fetcher,
        )
        res["st_risk_level"] = risk["st_risk_level"]
        res["st_risk_reasons"] = risk["st_risk_reasons"]

        # 财报质量与筹码雷区警示（高负债 / 净资产缩水 / 未来60天巨额解禁）
        warnings: List[str] = []
        if reports:
            debt = reports[0].get("debt_ratio")
            if debt is not None and debt >= 75.0 and "银行" not in str(sector_or_theme):
                warnings.append(f"高负债率{debt:.1f}%(防资产减值塌方)")
            qoq_warn = _compute_qoq_profit_warning(reports)
            if qoq_warn:
                warnings.append(qoq_warn)
            # 优先比净资产总额(送转股不会误判)，没有时才比每股净资产
            key = "equity" if reports[0].get("equity") is not None else "bps"
            vals = [float(r[key]) for r in reports if r.get(key) is not None and float(r[key]) > 0]
            if len(vals) >= 2 and reports[0].get(key) is not None:
                peak = max(vals)
                if float(reports[0][key]) < peak * 0.75:
                    shrink_pct = (1.0 - float(reports[0][key]) / peak) * 100.0
                    warnings.append(f"净资产较2年内高点缩水{shrink_pct:.0f}%(历史PB分位失真)")

        uf = unlock_fetcher or fetch_upcoming_unlocks_cached
        unlocks = uf(norm) or []
        for u in unlocks:
            ratio = float(u.get("free_ratio_pct") or 0.0)
            if ratio >= 10.0:
                warnings.append(f"近期巨额解禁({u['free_date']} 解禁{ratio:.1f}%)")
                break
        turnover_pct = snap.get("turnover_pct")
        liquidity_tier: Optional[str] = None
        if (avg_amount_20d_yi is not None and avg_amount_20d_yi < 0.5) or (
            turnover_pct is not None and float(turnover_pct) > 0 and float(turnover_pct) < 0.3
        ):
            liquidity_tier = "LOW"
            amt_part = f"20日均额{avg_amount_20d_yi:.2f}亿" if avg_amount_20d_yi is not None else ""
            turn_part = f"换手{float(turnover_pct):.2f}%" if turnover_pct is not None else ""
            detail = "/".join(p for p in (amt_part, turn_part) if p)
            warnings.append(f"低流动性({detail}，大资金进出困难)")
        elif avg_amount_20d_yi is not None and avg_amount_20d_yi < 1.5:
            liquidity_tier = "MEDIUM"
        elif avg_amount_20d_yi is not None or turnover_pct is not None:
            liquidity_tier = "HIGH"

        if avg_amount_20d_yi is not None:
            res["avg_amount_20d_yi"] = avg_amount_20d_yi
        if avg_amount_5d_yi is not None:
            res["avg_amount_5d_yi"] = avg_amount_5d_yi
        if vol_ratio_5_20 is not None:
            res["vol_ratio_5_20"] = vol_ratio_5_20
        if len(close_list) >= 30:
            c120 = close_list[-120:]
            rets = [(c120[i] / c120[i - 1] - 1.0) for i in range(1, len(c120)) if c120[i - 1] > 0]
            if len(rets) >= 20:
                mu = sum(rets) / len(rets)
                var = sum((r - mu) ** 2 for r in rets) / len(rets)
                res["vol_120d_pct"] = round(math.sqrt(var) * math.sqrt(252.0) * 100.0, 2)
        if turnover_pct is not None:
            res["turnover_pct"] = round(float(turnover_pct), 2)
        if liquidity_tier is not None:
            res["liquidity_tier"] = liquidity_tier

        res["risk_warnings"] = warnings
        if risk["st_risk_level"] == "HIGH":
            res["odds"] = 0.0
            res["rank_score"] = -999.0
            res["odds_tier"] = "ST_RISK"
            res["odds_label"] = "疑似ST风险(排除)"
            res["anchor_note"] = "；".join(risk["st_risk_reasons"]) or "触发ST/退市风险红线"
    return res


class ValuationStore:
    """负责 data/topdown/valuations.json 的落盘读写。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"updated_at": "", "date": "", "items": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
                return raw
        except Exception:
            pass
        return {"updated_at": "", "date": "", "items": {}}

    def save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_valuations_map(valuations_path: Path) -> Dict[str, Dict[str, Any]]:
    return ValuationStore(valuations_path).load().get("items", {})


def enrich_cyclical_with_valuations(
    cyc_rows: List[Dict[str, Any]],
    valuations_map: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """纯本地将 valuations.json 的估值赔率挂载到强周期标的，并按赔率降序排列。"""
    if not cyc_rows or not valuations_map:
        return cyc_rows
    for row in cyc_rows:
        stocks = row.get("watch_stocks") or []
        for st in stocks:
            code = normalize_ashare_code(str(st.get("code") or ""))
            if code and code in valuations_map:
                st["valuation"] = valuations_map[code]
        stocks.sort(
            key=lambda s: (-999.0 if (s.get("valuation") or {}).get("st_risk_level") == "HIGH" else float((s.get("valuation") or {}).get("rank_score") if (s.get("valuation") or {}).get("rank_score") is not None else ((s.get("valuation") or {}).get("odds") if (s.get("valuation") or {}).get("odds") is not None else -1.0))),
            reverse=True,
        )
    return cyc_rows


def enrich_pool_with_valuations(
    pool_dict: Dict[str, Any],
    valuations_map: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """纯本地将 valuations.json 挂载到 auto_pool 各分组条目中。"""
    if not pool_dict or not valuations_map:
        return pool_dict
    for key in ("focus_waiting", "held_protected"):
        for item in pool_dict.get(key) or []:
            code = normalize_ashare_code(str(item.get("code") or ""))
            if code and code in valuations_map:
                item["valuation"] = valuations_map[code]
    by_h = pool_dict.get("watchlist_by_horizon") or {}
    for tier_items in by_h.values():
        for item in tier_items or []:
            code = normalize_ashare_code(str(item.get("code") or ""))
            if code and code in valuations_map:
                item["valuation"] = valuations_map[code]
    return pool_dict
