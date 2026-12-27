"""A 股交易日历(Baostock)，缓存到 data/raw/trade_calendar.json。"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path


def _fetch(start: str, end: str) -> list[str]:
    import baostock as bs

    bs.login()  # 不主动 logout，避免打断同进程里其他模块的会话
    rs = bs.query_trade_dates(start_date=start, end_date=end)
    days = []
    while rs.error_code == "0" and rs.next():
        day, is_trading = rs.get_row_data()[:2]
        if is_trading == "1":
            days.append(day)
    return days


def prev_trade_date(day: str, root: Path) -> str | None:
    """day 之前最近的交易日；day 不在日历里或日历拿不到时返回 None。"""
    path = Path(root) / "raw" / "trade_calendar.json"
    try:
        days = json.loads(path.read_text(encoding="utf-8"))["days"]
    except (OSError, ValueError, KeyError):
        days = []
    if day not in days:
        try:
            d = date.fromisoformat(day)
            fetched = _fetch((d - timedelta(days=40)).isoformat(), day)
        except Exception as exc:
            print(f"[WARN] 交易日历获取失败: {type(exc).__name__}: {exc}", flush=True)
            return None
        days = sorted(set(days) | set(fetched))
        if fetched:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"days": days}), encoding="utf-8")
    if day not in days:
        return None
    i = days.index(day)
    return days[i - 1] if i > 0 else None
