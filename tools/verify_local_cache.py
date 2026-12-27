#!/usr/bin/env python3
"""解禁缓存与熔断、无分红缓存 (不联网)。"""
import datetime as dt, os, pathlib, sys, tempfile
os.environ["ASTOCK_DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import valuation_engine as ve

soon = (dt.date.today() + dt.timedelta(10)).isoformat()
calls = []
ve.fetch_eastmoney_upcoming_unlocks = lambda c, **k: calls.append(c) or [{"free_date": soon, "free_ratio_pct": 20.0}]
assert ve.fetch_upcoming_unlocks_cached("sh600000") == ve.fetch_upcoming_unlocks_cached("sh600000")
assert len(calls) == 1
def bad(c, **k):
    calls.append(c)
    raise TimeoutError()
ve.fetch_eastmoney_upcoming_unlocks = bad
calls.clear()
for i in range(20):
    ve.fetch_upcoming_unlocks_cached(f"sh6001{i:02d}")
assert len(calls) == 5, calls
ve.fetch_baostock_dividend_history = lambda c, years=3: calls.append(c)
ve.fetch_eastmoney_dividend_history = lambda c, years=3: None
calls.clear()
assert ve.fetch_dividend_history("sh600000") is None and ve.fetch_dividend_history("sh600000") is None
assert len(calls) == 1, calls
print("OK")
