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
import os
import random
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
from datasource.units import tencent_hands
from datasource.valuation_engine import (
    evaluate_stock_valuation,
    fetch_eastmoney_risk_notices,
    infer_valuation_model,
)

SCREENER_SYSTEM_PROMPT = """你是A股买方投研助手。遵循“第一性原理：技术形态只是结果，真正支撑股价的是【未来1~2个季度基本面是否持续变好】与【大资金定价共识形成的合力区域（赔率底锚+流动性承接）】”。
针对定量初筛出的“高性价比候选股”，结合公告与中文新闻，严格区分“错杀待反转”与“基本面持续恶化/价值陷阱”：

【三档判定规则】
- 边际变好：出现新增产业/业绩预期差、订单/现货/产能落地，或强周期杀跌错杀后资金开始放量承接形成合力。
- 走平筑底：估值已有明显安全垫、主业现金流稳定，但短期缺乏新催化，适合在底锚附近等待。
- 边际恶化（出现任一条必须直接判为边际恶化）：
  1. 老业务自然衰减且无新爆款/新产能周期接力；
  2. 单季扣非/利润环比失速、毛利率受成本或价格压制走弱；
  3. 存在历史治理瑕疵、大股东减持压制、题材脉冲炒作缺乏长线资金合力；
  4. 地产链/集采/关税等核心逆风仍在恶化，便宜只是价值陷阱。

必须严格输出 JSON 对象（不要输出 markdown 或多余解释）：
{
  "items": [
    {
      "code": "股票代码（与输入一致，如 sh600546）",
      "outlook": "边际变好 | 走平筑底 | 边际恶化",
      "cheap_reason": "一句话说明当前便宜的原因（区分情绪错杀 vs 基本面衰减陷阱）",
      "summary": "一句话判断未来1~2个季度预期差方向、资金合力与核心观察点（买方实战口吻）"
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



def get_screener_max_candidates(default: int = 200) -> int:
    """读取环境变量 SCREENER_MAX_CANDIDATES（默认 200，范围 20~1000）。"""
    raw = os.getenv("SCREENER_MAX_CANDIDATES", "").strip()
    if not raw:
        return default
    try:
        return max(20, min(1000, int(raw)))
    except Exception:
        return default


def get_screener_top_llm(default: int = 30) -> int:
    """读取环境变量 SCREENER_TOP_LLM（默认 30，范围 1~500）。"""
    raw = os.getenv("SCREENER_TOP_LLM", "").strip()
    if not raw:
        return default
    try:
        return max(1, min(500, int(raw)))
    except Exception:
        return default



def get_screener_max_per_industry(default: int = 5) -> int:
    """读取环境变量 SCREENER_MAX_PER_INDUSTRY（默认 5；0 表示不限制，范围 0~50）。"""
    raw = os.getenv("SCREENER_MAX_PER_INDUSTRY", "").strip()
    if not raw:
        return default
    try:
        return max(0, min(50, int(raw)))
    except Exception:
        return default


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "-" or val == "":
        return None
    try:
        return float(val)
    except Exception:
        return None


_EASTMONEY_HOSTS = [
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
    "push2delay.eastmoney.com",
]

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
]


def _build_em_headers() -> Dict[str, str]:
    return {
        "User-Agent": random.choice(_USER_AGENTS),
        "Referer": "https://quote.eastmoney.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }



def fetch_universe_via_baostock(
    data_root: Optional[Path] = None,
    *,
    cache_ttl_sec: int = 7 * 86400,
) -> List[Dict[str, str]]:
    """
    通过 Baostock 仅用 1 次查询获取全市场 A 股代码与行业分类（无反爬），
    并本地缓存 7 天（data/topdown/universe_cache.json），避免重复请求。
    """
    cache_path = (Path(data_root) / "topdown" / "universe_cache.json") if data_root else None
    if cache_path and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            ts = float(cached.get("cached_ts") or 0.0)
            items = cached.get("items") or []
            if items and (time.time() - ts) < cache_ttl_sec:
                return items
        except Exception:
            pass

    try:
        import baostock as bs  # type: ignore
    except Exception:
        return []

    items: List[Dict[str, str]] = []
    lg = None
    try:
        lg = bs.login()
        if getattr(lg, "error_code", "1") != "0":
            return []
        rs = bs.query_stock_industry()
        while rs.error_code == "0" and rs.next():
            row = rs.get_row_data()
            # row: [updateDate, code(sh.600000), code_name, industry, industryClassification]
            if len(row) < 4:
                continue
            raw_code = str(row[1] or "").replace(".", "").lower()
            code = normalize_ashare_code(raw_code)
            if not code or not code.startswith(("sh60", "sh68", "sz00", "sz30")):
                continue
            items.append(
                {
                    "code": code,
                    "name": str(row[2] or "").strip(),
                    "industry": str(row[3] or "").strip(),
                }
            )
    except Exception as exc:
        print(f"[WARN] Baostock 行业基础表拉取失败: {exc}", file=sys.stderr)
    finally:
        try:
            if lg is not None:
                bs.logout()
        except Exception:
            pass

    if cache_path and len(items) >= 500:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"cached_ts": time.time(), "count": len(items), "items": items}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
    return items


def parse_tencent_batch_quotes(raw_text: str, industry_map: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """解析腾讯 qt.gtimg.cn 批量返回的 ~ 分隔行情文本。"""
    ind_map = industry_map or {}
    rows: List[Dict[str, Any]] = []
    for line in (raw_text or "").splitlines():
        line = line.strip()
        if not line or '="' not in line:
            continue
        try:
            lhs, rhs = line.split('="', 1)
            code = normalize_ashare_code(lhs.replace("v_", "").strip())
            body = rhs.rstrip('";').strip()
            parts = body.split("~")
            if len(parts) < 47 or not code:
                continue
            name = str(parts[1] or "").strip()
            price = _to_float(parts[3])
            open_p = _to_float(parts[5])
            pre_close = _to_float(parts[4])
            ts_raw = str(parts[30] or "").strip()
            trade_date = (
                f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
                if (len(ts_raw) >= 8 and ts_raw[:8].isdigit())
                else ""
            )
            high_p = _to_float(parts[33])
            low_p = _to_float(parts[34])
            vol_hands = tencent_hands(code, _to_float(parts[36]))  # 手
            amt_wan = _to_float(parts[37])  # 万元
            turnover = _to_float(parts[38]) or 0.0
            pe_ttm = _to_float(parts[39])
            total_mv_yi = _to_float(parts[45])  # 亿元
            pb = _to_float(parts[46])
            if not name or not price or price <= 0:
                continue
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "industry": ind_map.get(code, ""),
                    "date": trade_date,
                    "open": round(open_p, 2) if open_p else round(price, 2),
                    "price": round(price, 2),
                    "high": round(high_p, 2) if high_p else round(price, 2),
                    "low": round(low_p, 2) if low_p else round(price, 2),
                    "pre_close": pre_close,
                    "volume_hands": vol_hands if vol_hands is not None else 0.0,
                    "pe_ttm": pe_ttm,
                    "pb": pb,
                    "total_mv_yi": round(total_mv_yi, 2) if total_mv_yi else 0.0,
                    "amount_yi": round(amt_wan / 10000.0, 3) if amt_wan else 0.0,
                    "turnover_pct": turnover,
                }
            )
        except Exception:
            continue
    return rows


def fetch_tencent_market_snapshot_list(
    universe: List[Dict[str, str]],
    *,
    batch_size: int = 80,
    timeout: float = 8.0,
    pause_sec: float = 0.55,
) -> List[Dict[str, Any]]:
    """
    温和批量拉取：基于代码表每批 80 只拼接请求腾讯 qt.gtimg.cn，
    全市场 ~5300 只仅需 ~66 次请求，随机停顿 0.55~0.95s，极低封禁风险。
    """
    if not universe:
        return []
    ind_map = {u["code"]: u.get("industry", "") for u in universe if u.get("code")}
    codes = [u["code"] for u in universe if u.get("code")]
    rows: List[Dict[str, Any]] = []
    for i in range(0, len(codes), batch_size):
        chunk = codes[i : i + batch_size]
        url = f"https://qt.gtimg.cn/q={','.join(chunk)}"
        headers = {
            "User-Agent": random.choice(_USER_AGENTS),
            "Referer": "https://gu.qq.com/",
            "Connection": "close",
        }
        raw_text = ""
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                    raw_text = resp.read().decode("gbk", errors="ignore")
                break
            except Exception as exc:
                if attempt < 2:
                    time.sleep(1.2 * (attempt + 1) + random.uniform(0.3, 0.8))
                else:
                    print(f"[WARN] 腾讯批量行情第 {i // batch_size + 1} 批失败: {exc}", file=sys.stderr)
        if raw_text:
            rows.extend(parse_tencent_batch_quotes(raw_text, industry_map=ind_map))
        if pause_sec > 0 and (i + batch_size) < len(codes):
            time.sleep(pause_sec + random.uniform(0.15, 0.45))
    return rows


def fetch_sina_market_snapshot_list(
    *,
    max_pages: int = 35,
    page_size: int = 80,
    timeout: float = 8.0,
    pause_sec: float = 0.45,
    stop_below_amount_yi: float = 0.4,
) -> List[Dict[str, Any]]:
    """备用数据源：新浪财经全市场行情列表（按成交额降序，防东财反爬中断）。"""
    rows: List[Dict[str, Any]] = []
    headers = {
        "User-Agent": random.choice(_USER_AGENTS),
        "Referer": "https://finance.sina.com.cn/",
        "Connection": "close",
    }
    consecutive_fail = 0
    for pn in range(1, max_pages + 1):
        params = urllib.parse.urlencode(
            {
                "page": str(pn),
                "num": str(page_size),
                "sort": "amount",
                "asc": "0",
                "node": "hs_a",
            }
        )
        url = f"https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?{params}"
        raw_items = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                    raw_items = json.loads(resp.read().decode("utf-8", errors="ignore"))
                break
            except Exception as exc:
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1) + random.uniform(0.2, 0.6))
                else:
                    print(f"[WARN] 新浪全市场列表第 {pn} 页拉取失败: {exc}", file=sys.stderr)
        if raw_items is None:
            consecutive_fail += 1
            if consecutive_fail >= 2:
                break
            continue
        consecutive_fail = 0
        if not raw_items:
            break

        page_max_amt = 0.0
        for d in raw_items:
            code = normalize_ashare_code(str(d.get("symbol") or d.get("code") or ""))
            name = str(d.get("name") or "").strip()
            price = _to_float(d.get("trade"))
            amt_raw = _to_float(d.get("amount"))
            mktcap_wan = _to_float(d.get("mktcap"))  # 新浪 mktcap 单位为万元
            if not code or not name or not price or price <= 0:
                continue
            amt_yi = round(amt_raw / 1e8, 3) if amt_raw else 0.0
            if amt_yi > page_max_amt:
                page_max_amt = amt_yi
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "industry": "",
                    "price": round(price, 2),
                    "pe_ttm": _to_float(d.get("per")),
                    "pb": _to_float(d.get("pb")),
                    "total_mv_yi": round(mktcap_wan / 10000.0, 2) if mktcap_wan else 0.0,
                    "amount_yi": amt_yi,
                    "turnover_pct": _to_float(d.get("turnoverratio")) or 0.0,
                }
            )
        if stop_below_amount_yi > 0 and page_max_amt < stop_below_amount_yi:
            break
        if len(raw_items) < page_size:
            break
        if pause_sec > 0:
            time.sleep(pause_sec + random.uniform(0.1, 0.35))
    return rows


def fetch_ashare_market_snapshot_list(
    *,
    max_pages: int = 60,
    page_size: int = 100,
    timeout: float = 10.0,
    pause_sec: float = 0.55,
    stop_below_amount_yi: float = 0.4,
    max_retries_per_page: int = 3,
    enable_sina_fallback: bool = True,
) -> List[Dict[str, Any]]:
    """
    通过东财全市场列表接口分页拉取 A 股现价、PE、PB、总市值、成交额、换手率与所属行业。
    抗反爬增强：多域名轮询 + 随机UA + 断连指数退避重试 + 按成交额降序提前截断 + 新浪备源兜底。
    """
    rows: List[Dict[str, Any]] = []
    consecutive_fail = 0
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
        diff = None
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries_per_page):
            host = _EASTMONEY_HOSTS[(pn + attempt) % len(_EASTMONEY_HOSTS)]
            url = f"https://{host}/api/qt/clist/get?{params}"
            try:
                req = urllib.request.Request(url, headers=_build_em_headers())
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                diff = (raw.get("data") or {}).get("diff") or []
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < max_retries_per_page - 1:
                    backoff = (1.1 * (2 ** attempt)) + random.uniform(0.25, 0.85)
                    time.sleep(backoff)

        if last_exc is not None:
            print(f"[WARN] 东财全市场列表第 {pn} 页拉取失败(已重试{max_retries_per_page}次): {last_exc}", file=sys.stderr)
            consecutive_fail += 1
            if consecutive_fail >= 2:
                break
            continue

        consecutive_fail = 0
        if not diff:
            break

        page_max_amt = 0.0
        for d in diff:
            code = normalize_ashare_code(str(d.get("f12") or ""))
            name = str(d.get("f14") or "").strip()
            price = _to_float(d.get("f2"))
            mv_raw = _to_float(d.get("f20"))
            amt_raw = _to_float(d.get("f6"))
            if not code or not name or not price or price <= 0:
                continue
            amt_yi = round(amt_raw / 1e8, 3) if amt_raw else 0.0
            if amt_yi > page_max_amt:
                page_max_amt = amt_yi
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "industry": str(d.get("f100") or "").strip(),
                    "price": round(price, 2),
                    "pe_ttm": _to_float(d.get("f9")),
                    "pb": _to_float(d.get("f23")),
                    "total_mv_yi": round(mv_raw / 1e8, 2) if mv_raw else 0.0,
                    "amount_yi": amt_yi,
                    "turnover_pct": _to_float(d.get("f8")) or 0.0,
                }
            )
        # 因为按 f6(成交额) 降序，当整页最大成交额已低于阈值时，后续全是不达标低流动股，提前结束减少请求
        if stop_below_amount_yi > 0 and page_max_amt < stop_below_amount_yi:
            break
        if len(diff) < page_size:
            break
        if pause_sec > 0:
            time.sleep(pause_sec + random.uniform(0.15, 0.55))

    if len(rows) < 100 and enable_sina_fallback:
        print(f"[WARN] 东财全市场仅拉取到 {len(rows)} 只，自动切换新浪财经全市场列表备源...", file=sys.stderr)
        sina_rows = fetch_sina_market_snapshot_list(stop_below_amount_yi=stop_below_amount_yi)
        if len(sina_rows) > len(rows):
            return sina_rows
    return rows


_EXCLUDED_FIN_INDUSTRY_KEYWORDS = ("银行", "金融", "保险", "证券", "信托")
_EXCLUDED_FIN_NAME_KEYWORDS = ("银行", "农商行", "证券", "人寿", "太保", "新华保险", "中国人保", "中国平安", "中国太平")


def _is_excluded_financial(name: str, industry: str) -> bool:
    ind = str(industry or "").strip()
    nm = str(name or "").strip()
    if any(k in ind for k in _EXCLUDED_FIN_INDUSTRY_KEYWORDS):
        return True
    if any(k in nm for k in _EXCLUDED_FIN_NAME_KEYWORDS):
        return True
    return False



def _is_premarket_zero_volume(rows: List[Dict[str, Any]]) -> bool:
    """盘前/集合竞价时段(如北京 09:15~09:25)腾讯会将当日成交额和换手率清零，自动识别以免误杀全市场。"""
    if not rows:
        return False
    nonzero = sum(1 for r in rows if float(r.get("amount_yi") or 0.0) > 0)
    if len(rows) < 5:
        return nonzero == 0
    return nonzero < max(5, int(len(rows) * 0.05))


def prefilter_market_candidates(
    rows: List[Dict[str, Any]],
    *,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 1.0,
    min_avg_amount_20d_yi: float = 1.2,
    min_turnover_pct: float = 0.6,
    max_per_industry: int = 4,
    max_candidates: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    第一层漏斗：按大资金市值与流动性门槛过滤，按真实行业匹配估值模型，
    并在各行业内均衡挑选估值初步偏低的目标（避免单一板块挤占全部名额）。
    """
    if max_candidates is None:
        max_candidates = get_screener_max_candidates()
    premarket = _is_premarket_zero_volume(rows)
    if premarket:
        print("[INFO] 检测到盘前/非交易时段快照（当日成交额清零），一层跳过单日成交额与换手率过滤，交由二层20日均额与量比把关", file=sys.stderr)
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

    # 溢出补位时严格遵守单行业不超过 max_per_industry(默认4只)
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


def _load_or_fetch_snapshot_list(
    data_root: Optional[Path],
    snapshot_list_fetcher: Optional[Callable[[], List[Dict[str, Any]]]],
    cache_ttl_sec: int = 14400,
    force_refresh: bool = False,
    min_amount_yi: float = 1.0,
    min_avg_amount_20d_yi: float = 1.2,
    min_turnover_pct: float = 0.6,
    min_vol_ratio_5_20: float = 0.65,
) -> List[Dict[str, Any]]:
    if snapshot_list_fetcher is not None:
        return snapshot_list_fetcher()
    cache_path = (Path(data_root) / "topdown" / "market_snapshot_cache.json") if data_root else None
    if cache_path and not force_refresh and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            ts = float(cached.get("cached_ts") or 0.0)
            items = cached.get("items") or []
            if items and (time.time() - ts) < cache_ttl_sec:
                return items
        except Exception:
            pass

    items: List[Dict[str, Any]] = []
    # 优先方案：Baostock 代码与行业底座（7天缓存）+ 腾讯批量行情（温和停顿，极低反爬风险）
    universe = fetch_universe_via_baostock(data_root=data_root)
    if len(universe) >= 500:
        items = fetch_tencent_market_snapshot_list(universe)

    # 次选兜底：新浪财经全市场列表（温和限速 + 提前截断，避免东财被封）
    if len(items) < 100:
        items = fetch_sina_market_snapshot_list(
            pause_sec=0.85,
            stop_below_amount_yi=max(0.3, min_amount_yi * 0.5),
        )

    # 最后兜底：仅当腾讯+新浪均失败时才温和尝试东财（且限制最多 20 页）
    if len(items) < 100:
        items = fetch_ashare_market_snapshot_list(
            max_pages=20,
            pause_sec=1.0,
            stop_below_amount_yi=max(0.3, min_amount_yi * 0.5),
            enable_sina_fallback=False,
        )

    fresh_is_premarket = _is_premarket_zero_volume(items)
    if fresh_is_premarket and cache_path and cache_path.exists():
        # 盘前/集合竞价期间实时成交额被清零：优先复用上一收盘日的有效缓存，不覆盖旧快照
        try:
            old_cached = json.loads(cache_path.read_text(encoding="utf-8"))
            old_items = old_cached.get("items") or []
            if len(old_items) >= 100 and not _is_premarket_zero_volume(old_items):
                print("[INFO] 当前为盘前清零时段，保留并复用上一收盘日有效快照缓存", file=sys.stderr)
                return old_items
        except Exception:
            pass

    if cache_path and len(items) >= 100 and not fresh_is_premarket:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"cached_ts": time.time(), "count": len(items), "items": items}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
    return items


def run_market_screener(
    *,
    data_root: Optional[Path] = None,
    min_mv_yi: float = 50.0,
    min_amount_yi: float = 1.0,
    min_avg_amount_20d_yi: float = 1.2,
    min_turnover_pct: float = 0.6,
    min_vol_ratio_5_20: float = 0.65,
    max_candidates: Optional[int] = None,
    top_n: int = 25,
    max_per_industry_final: int = 4,
    top_llm: Optional[int] = None,
    llm_only_intersection: bool = True,
    use_llm: bool = False,
    force_refresh: bool = False,
    eval_pause_sec: float = 1.2,
    snapshot_list_fetcher: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    evaluator_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    notice_fetcher: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    debug: bool = False,
) -> Dict[str, Any]:
    """执行三层全市场性价比扫描并落盘至 data/topdown/market_screener.json。"""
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
    prefiltered = prefilter_market_candidates(
        raw_list,
        min_mv_yi=min_mv_yi,
        min_amount_yi=min_amount_yi,
        min_turnover_pct=min_turnover_pct,
        max_candidates=max_candidates,
    )
    if debug:
        print(
            f"[DEBUG] 全市场初筛完成: 全市场 {len(raw_list)} 只 -> 候选 {len(prefiltered)} 只",
            file=sys.stderr,
        )

    eval_fn = evaluator_fn or evaluate_stock_valuation
    passed: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {"eval_none": 0, "st_high": 0, "low_liq": 0, "zombie_shrink": 0, "no_floor": 0, "tier_counts": {}}
    for idx, cand in enumerate(prefiltered):
        try:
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
            tier = str(val.get("odds_tier") or "UNKNOWN")
            stats["tier_counts"][tier] = stats["tier_counts"].get(tier, 0) + 1
            if val.get("st_risk_level") == "HIGH":
                stats["st_high"] += 1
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
            if tier == "NO_FLOOR":
                stats["no_floor"] += 1
                continue

            warnings = val.get("risk_warnings") or []
            has_severe_warn = any(
                k in w for w in warnings for k in ("单季盈利环比失速", "单季盈利转亏", "近期巨额解禁", "净资产较2年内高点缩水")
            )
            odds = val.get("odds")
            upside = float(val.get("upside_pct") or 0.0)
            qualifies = (
                (tier in ("HIGH_ODDS", "MEDIUM_ODDS", "BELOW_FLOOR_STABLE", "BOOM_PB_DISTORTED")
                 and (odds is None or float(odds) >= 1.5 or tier in ("BELOW_FLOOR_STABLE", "BOOM_PB_DISTORTED")))
                or (tier == "BELOW_FLOOR_FALLING" and upside >= 20.0)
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
                    "avg_amount_5d_yi": val.get("avg_amount_5d_yi"),
                    "vol_ratio_5_20": vr520,
                    "turnover_pct": turn_v,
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
        if evaluator_fn is None and eval_pause_sec > 0:
            time.sleep(eval_pause_sec + random.uniform(0.05, 0.25))

    if debug:
        print(f"[DEBUG] 二层精算过滤统计: {json.dumps(stats, ensure_ascii=False)}", file=sys.stderr)

    # 无严重财务预警的排在前面，组内按 rank_score 降序
    passed.sort(key=lambda x: (not x["has_severe_warn"], x["rank_score"]), reverse=True)
    # 终选按行业限额（默认每行业最多 4 只），避免单一板块霸榜
    top_items: List[Dict[str, Any]] = []
    final_ind_counts: Dict[str, int] = {}
    final_overflow: List[Dict[str, Any]] = []
    for it in passed:
        ind_k = str(it.get("industry") or "").strip()
        if ind_k and ind_k != "其他" and max_per_industry_final > 0:
            if final_ind_counts.get(ind_k, 0) >= max_per_industry_final:
                final_overflow.append(it)
                continue
            final_ind_counts[ind_k] = final_ind_counts.get(ind_k, 0) + 1
        top_items.append(it)
        if len(top_items) >= top_n:
            break
    if len(top_items) < top_n:
        for it in final_overflow:
            if len(top_items) >= top_n:
                break
            top_items.append(it)

    # 第三层：对 Top N 洁净标的做“未来是否在变好” AI 验证
    llm = llm_client or OpenAICompatibleLLMClient()
    nf = notice_fetcher or fetch_eastmoney_risk_notices
    llm_targets: List[Dict[str, Any]] = []
    if use_llm and llm.available and passed:
        if llm_only_intersection and data_root is not None:
            q_path = Path(data_root) / "topdown" / "quality_screener.json"
            q_codes: set[str] = set()
            if q_path.exists():
                try:
                    q_data = json.loads(q_path.read_text(encoding="utf-8")) or {}
                    q_list = q_data.get("qualified_items") or q_data.get("items") or []
                    q_codes = {str(x.get("code") or "") for x in q_list if x.get("code")}
                except Exception:
                    q_codes = set()
            llm_targets = [it for it in passed if it["code"] in q_codes][:top_llm]
            if debug or llm_targets:
                print(
                    f"[INFO] 性价比扫雷 LLM 复核（仅交集模式）: 好公司池 {len(q_codes)} 只 -> 命中交集 {len(llm_targets)} 只 (上限 {top_llm})",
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
                    "price": it["price"],
                    "odds": it["odds"],
                    "odds_label": it["odds_label"],
                    "pe_ttm": it["pe_ttm"],
                    "pb": it["pb"],
                    "dividend_yield_pct": it["dividend_yield_pct"],
                    "avg_amount_20d_yi": it.get("avg_amount_20d_yi"),
                    "vol_ratio_5_20": it.get("vol_ratio_5_20"),
                    "risk_warnings": it["risk_warnings"],
                    "recent_notices": notices,
                    "news_snippets": [s[:200] for s in news_snips[:3]],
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
            for it in passed:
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
        "qualified_items": passed[:120],
    }
    if data_root is not None:
        out_path = Path(data_root) / "topdown" / "market_screener.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # Stage 86: 交集筛选与统一 LLM 复核已拆分至 jobs.intersection_job
    return payload
