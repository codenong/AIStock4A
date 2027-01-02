"""按需直连查询商品期货主连日线（无落盘建库，仅进程内 4 小时 TTL 缓存）。

用于在分析商品强相关候选主题（锂电池 LC0 / 铜 CU0 / 钢铁 RB0 / 煤炭 JM0 等）时，
提供客观、无软文、零滞后的价格位置与 5d/20d 斜率作为基本面裁决硬数字。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple

_TTL_SEC = 4 * 3600
_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _to_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _default_futures_fetcher(symbol: str) -> Any:
    import akshare as ak  # type: ignore

    return ak.futures_zh_daily_sina(symbol=symbol)


def summarize_futures_df(symbol: str, name: str, df: Any) -> Dict[str, Any]:
    """从新浪期货主连日线 DataFrame 提取价格位置与边际方向。"""
    if df is None or getattr(df, "empty", True):
        return {"symbol": symbol, "name": name, "ok": False, "error": "空数据"}
    cols = [str(c) for c in list(df.columns)]
    c_date = "date" if "date" in cols else ("日期" if "日期" in cols else cols[0])
    c_close = "close" if "close" in cols else ("收盘" if "收盘" in cols else cols[-1])

    rows: List[Tuple[str, float]] = []
    for _, r in df.iterrows():
        d = str(r[c_date] or "").strip()[:10]
        cl = _to_float(r[c_close])
        if d and cl is not None and cl > 0:
            rows.append((d, cl))
    if len(rows) < 6:
        return {"symbol": symbol, "name": name, "ok": False, "error": f"历史不足({len(rows)}根)"}
    rows.sort(key=lambda x: x[0])
    tail60 = rows[-60:]
    last_d, last_cl = tail60[-1]
    ret_5d = (last_cl / rows[-6][1] - 1.0) * 100.0
    ret_20d = (last_cl / rows[-21][1] - 1.0) * 100.0 if len(rows) >= 21 else None
    hi60 = max(x[1] for x in tail60)
    lo60 = min(x[1] for x in tail60)
    dd60 = (last_cl / hi60 - 1.0) * 100.0
    above_lo60 = (last_cl / lo60 - 1.0) * 100.0

    # 简单客观趋势标签
    if ret_20d is not None and ret_20d > 3.0 and ret_5d > 0:
        trend = "上行强势"
    elif ret_20d is not None and ret_20d < -3.0 and ret_5d < 0:
        trend = "下行探底"
    elif ret_5d > 1.5 and above_lo60 <= 8.0:
        trend = "低位企稳反弹"
    elif ret_5d < -1.5 and dd60 >= -5.0:
        trend = "高位回落"
    else:
        trend = "震荡整理"

    return {
        "symbol": symbol,
        "name": name,
        "ok": True,
        "date": last_d,
        "close": round(last_cl, 2),
        "ret_5d_pct": round(ret_5d, 2),
        "ret_20d_pct": round(ret_20d, 2) if ret_20d is not None else None,
        "dd60_pct": round(dd60, 1),
        "above_lo60_pct": round(above_lo60, 1),
        "trend": trend,
    }


def fetch_futures_summary(
    symbol: str,
    name: str = "",
    *,
    fetcher: Optional[Callable[[str], Any]] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """按需获取单个期货主连摘要（失败返回 ok=False，不抛异常中断流程）。"""
    sym = str(symbol or "").strip().upper()
    now = time.time()
    if use_cache and fetcher is None and sym in _CACHE:
        ts, val = _CACHE[sym]
        if now - ts < _TTL_SEC:
            return val
    try:
        df = (fetcher or _default_futures_fetcher)(sym)
        res = summarize_futures_df(sym, name or sym, df)
    except Exception as exc:
        res = {"symbol": sym, "name": name or sym, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    if use_cache and fetcher is None and res.get("ok"):
        _CACHE[sym] = (now, res)
    return res
