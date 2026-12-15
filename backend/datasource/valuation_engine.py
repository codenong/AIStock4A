"""
Stage 43: 独立大资金赔率估值引擎 (Institutional Valuation & Odds Engine)
完全解耦设计：
- 本模块负责抓取/读取估值快照、结合多年收盘价分布计算“共识底价(下跌空间)、合理中枢价(上涨空间)、赔率”。
- 由独立盘后任务 jobs/valuation_daily.py 每日更新落盘至 data/topdown/valuations.json。
- topdown_daily 与看板 API 仅从本地 valuations.json 读取并挂载，不直接发起估值网络请求。
"""

from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from datasource.global_market_fetcher import fetch_ashare_kline_tencent, normalize_ashare_code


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
    if any(
        k in text
        for k in (
            "周期", "航运", "油运", "集运", "造船", "海工", "养殖", "生猪",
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
            "fields": "f43,f57,f58,f116,f162,f167,f171",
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
        }
    except Exception:
        return None


def compute_institutional_odds(
    *,
    code: str,
    price: float,
    closes: Sequence[float],
    pb: Optional[float] = None,
    pe_ttm: Optional[float] = None,
    dividend_yield_pct: Optional[float] = None,
    sector_or_theme: str = "",
    name: str = "",
    date: str = "",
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

    # 推算当前每股净资产(bps)、每股收益(eps_ttm)、每股分红(dps)
    bps = (cur_price / pb) if (pb and pb > 0) else None
    eps_ttm = (cur_price / pe_ttm) if (pe_ttm and pe_ttm > 0) else None
    dps = (cur_price * (dividend_yield_pct / 100.0)) if (dividend_yield_pct and dividend_yield_pct > 0) else None

    floor_price = 0.0
    mid_price = 0.0
    anchor_note = ""

    if model == "dividend" and dps and dps > 0:
        # 红利型：5.0% 股息率作共识硬底，3.5% 作合理估值中枢
        floor_price = dps / 0.05
        mid_price = dps / 0.035
        anchor_note = f"5.0%股息率底 · 3.5%中枢(当前股息{dividend_yield_pct:.2f}%)"
    elif model == "growth":
        # 成长制造：严禁亏损/微利时降级套用重资产 PB 底；且对历史 PE 施加去泡沫上限约束
        if not eps_ttm or eps_ttm <= 0 or (pe_ttm is not None and pe_ttm > 120):
            return {
                "code": normalize_ashare_code(code),
                "name": name,
                "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "valuation_model": model,
                "price": round(cur_price, 2),
                "pb": pb,
                "pb_percentile": None,
                "pe_ttm": pe_ttm,
                "dividend_yield_pct": dividend_yield_pct,
                "price_pos_pct": price_pos_pct,
                "drawdown_from_high_pct": drawdown_from_high_pct,
                "floor_price": None,
                "downside_pct": None,
                "mid_price": None,
                "upside_pct": None,
                "odds": None,
                "odds_tier": "NO_FLOOR",
                "odds_label": "无盈利底锚",
                "anchor_note": "成长股当前亏损或微利(PE>120/负)，无大资金盈利底锚，谨防下杀",
            }
        pe_series = [c / eps_ttm for c in valid_closes] if valid_closes else [pe_ttm]
        pe_p15_raw = max(8.0, _percentile(pe_series, 0.15))
        pe_floor = min(22.0, pe_p15_raw)
        pe_p50_raw = max(pe_floor * 1.25, _percentile(pe_series, 0.50))
        pe_mid = min(38.0, max(pe_floor * 1.25, pe_p50_raw))
        floor_price = eps_ttm * pe_floor
        mid_price = eps_ttm * pe_mid
        anchor_note = f"去泡沫盈利底(PE {pe_floor:.1f}x) · 合理中枢(PE {pe_mid:.1f}x)"
    elif bps and bps > 0 and valid_closes:
        # 强周期/重资产（或亏损成长股兜底）：历史 PB 15% 分位作重置成本底，50% 分位作均值回归中枢
        pb_series = [c / bps for c in valid_closes]
        pb_p15 = max(0.6, _percentile(pb_series, 0.15))
        pb_p50 = max(pb_p15 * 1.20, _percentile(pb_series, 0.50))
        floor_price = bps * pb_p15
        mid_price = bps * pb_p50
        anchor_note = f"PB15%分位({pb_p15:.2f}x)作底 · 中枢PB({pb_p50:.2f}x)"
    else:
        # 纯价格分位兜底
        floor_price = p15
        mid_price = max(p50, p15 * 1.20)
        anchor_note = "多年价格15%分位作底 · 50%分位作中枢"

    floor_price = round(max(0.01, floor_price), 2)
    mid_price = round(max(floor_price * 1.05, mid_price), 2)

    # 下跌空间 (正数表示离底价还有多少跌幅风险；负数表示已跌破底价具有安全垫)
    downside_risk_pct = round((cur_price - floor_price) / cur_price * 100.0, 1)
    # 展示口径：下跌空间写成 -10.4% (若现价已低于底价则为 +x% 安全垫)
    downside_display_pct = round((floor_price - cur_price) / cur_price * 100.0, 1)
    upside_pct = round((mid_price - cur_price) / cur_price * 100.0, 1)

    if upside_pct <= 0:
        odds = 0.0
    elif downside_risk_pct <= 1.0:
        # 现价已经贴近或低于共识底价
        odds = 9.9
    else:
        odds = round(min(9.9, upside_pct / downside_risk_pct), 2)

    if odds >= 2.5:
        odds_tier = "HIGH_ODDS"
        odds_label = "高赔率安全垫"
    elif odds >= 1.5:
        odds_tier = "MEDIUM_ODDS"
        odds_label = "赔率中等"
    else:
        odds_tier = "LOW_ODDS"
        odds_label = "赔率偏低"

    pb_pct = None
    if bps and bps > 0 and valid_closes and pb is not None:
        pb_vals = [c / bps for c in valid_closes]
        pb_pct = round(sum(1 for x in pb_vals if x <= pb) / len(pb_vals) * 100.0, 1)

    return {
        "code": normalize_ashare_code(code),
        "name": name,
        "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "valuation_model": model,
        "price": round(cur_price, 2),
        "pb": pb,
        "pb_percentile": pb_pct,
        "pe_ttm": pe_ttm,
        "dividend_yield_pct": dividend_yield_pct,
        "price_pos_pct": price_pos_pct,
        "drawdown_from_high_pct": drawdown_from_high_pct,
        "floor_price": floor_price,
        "downside_pct": downside_display_pct,
        "mid_price": mid_price,
        "upside_pct": upside_pct,
        "odds": odds,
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
    """拉取东方财富业绩报表 (RPT_LICO_FN_CPD) 最近多期财报营收、归母净利润与 BPS。"""
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return []
    stock_code = norm[2:]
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
        out: List[Dict[str, Any]] = []
        for r in rows:
            rdate = str(r.get("REPORTDATE") or "")[:10]
            if not rdate:
                continue
            out.append(
                {
                    "report_date": rdate,
                    "revenue": float(r["TOTAL_OPERATE_INCOME"]) if r.get("TOTAL_OPERATE_INCOME") is not None else None,
                    "net_profit": float(r["PARENT_NETPROFIT"]) if r.get("PARENT_NETPROFIT") is not None else None,
                    "bps": float(r["BPS"]) if r.get("BPS") is not None else None,
                }
            )
        return out
    except Exception:
        return []


def _annualize_revenue(revenue: Optional[float], report_date: str) -> Optional[float]:
    if revenue is None:
        return None
    mmdd = report_date[5:10]
    factor_map = {"03-31": 4.0, "06-30": 2.0, "09-30": 4.0 / 3.0, "12-31": 1.0}
    return revenue * factor_map.get(mmdd, 1.0)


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

    ff = financial_fetcher or fetch_eastmoney_financial_reports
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
            rev_ann = _annualize_revenue(rep.get("revenue"), rep["report_date"])
            if np_val is not None and rev_ann is not None:
                rev_ann_yi = rev_ann / 1e8
                if np_val < 0 and rev_ann_yi < rev_threshold_yi:
                    high_hit = True
                    reasons.append(
                        f"触及*ST财务红线({rep['report_date']} 亏损{np_val/1e8:.2f}亿 且 年化营收{rev_ann_yi:.2f}亿<{rev_threshold_yi:.0f}亿)"
                    )
                    break
                elif np_val < 0 and rev_ann_yi < rev_threshold_yi * 1.25:
                    warn_hit = True
                    reasons.append(
                        f"逼近*ST营收红线({rep['report_date']} 亏损 且 年化营收{rev_ann_yi:.2f}亿)"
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
) -> Optional[Dict[str, Any]]:
    """拉取单只标的估值快照与多年收盘价，输出大资金赔率估值字典。"""
    norm = normalize_ashare_code(code)
    if not norm:
        return None

    snap_fn = snapshot_fetcher or fetch_eastmoney_valuation_snapshot
    snap = snap_fn(norm) or {}

    close_list: List[float] = [float(c) for c in (closes or []) if c is not None and float(c) > 0]
    if len(close_list) < 60:
        kf = kline_fetcher or fetch_ashare_kline_tencent
        try:
            bars = kf(norm, 750)
            fetched = [float(b[2]) for b in bars if len(b) >= 3 and float(b[2] or 0) > 0]
            if len(fetched) > len(close_list):
                close_list = fetched
        except Exception:
            pass

    price = float(snap.get("price") or (close_list[-1] if close_list else 0.0))
    if price <= 0:
        return None

    res = compute_institutional_odds(
        code=norm,
        price=price,
        closes=close_list,
        pb=snap.get("pb"),
        pe_ttm=snap.get("pe_ttm"),
        dividend_yield_pct=snap.get("dividend_yield_pct"),
        sector_or_theme=sector_or_theme,
        name=name or str(snap.get("name") or ""),
        date=date,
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
            financial_fetcher=financial_fetcher,
        )
        res["st_risk_level"] = risk["st_risk_level"]
        res["st_risk_reasons"] = risk["st_risk_reasons"]
        if risk["st_risk_level"] == "HIGH":
            res["odds"] = 0.0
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
            key=lambda s: (-999.0 if (s.get("valuation") or {}).get("st_risk_level") == "HIGH" else (float((s.get("valuation") or {}).get("odds")) if (s.get("valuation") or {}).get("odds") is not None else -1.0)),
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
