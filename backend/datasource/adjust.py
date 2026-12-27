"""不复权落盘，读取时本地复权。

缓存行: [date, open, close, high, low, volume(手), amount, peTTM, pbMRQ,
         preclose, hfq_factor, (provisional)]
preclose 在除权除息日是除权参考价，所以 factor[t] = factor[t-1] * close[t-1] / preclose[t]。
只有 9 列及以下的旧缓存本身是前复权价，原样返回。
"""
from __future__ import annotations

from datetime import date, timedelta


def is_raw(bars: list) -> bool:
    return bool(bars) and len(bars[0]) >= 10


def is_provisional(row: list) -> bool:
    """盘后快照/腾讯补的临时行，下次 Baostock 同步会覆盖。"""
    return len(row) > 11 and bool(row[11])


def next_weekday(d: str) -> str:
    day = date.fromisoformat(d[:10]) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day.isoformat()


def chain(bars: list) -> list:
    """补齐/重算每行后复权因子。首行沿用已存因子，裁掉旧数据后数值仍稳定。"""
    out, factor, prev = [], None, None
    for row in bars:
        r = list(row) + [None] * (11 - len(row))
        if factor is None:
            factor = r[10] or 1.0
        elif r[9] and prev:
            factor *= prev / r[9]
        r[10] = factor
        prev = r[2]
        out.append(r)
    return out


def view(bars: list, mode: str = "current") -> list:
    """返回 9 列行。current: 最新价=实际价(等于后复权/最新因子)；hfq: 后复权；none: 不复权。"""
    if not is_raw(bars):
        return bars
    rows = chain(bars)
    base = rows[-1][10] if mode == "current" else 1.0
    out = []
    for r in rows:
        k = 1.0 if mode == "none" else r[10] / base
        out.append([r[0], *(round(r[i] * k, 4) for i in (1, 2, 3, 4)), *r[5:9]])
    return out
