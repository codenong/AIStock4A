#!/usr/bin/env python3
"""节后除权 + 个股中文风险资讯 (不联网)。"""
import os
import datetime as dt, json, pathlib, sys, tempfile
os.environ["STORAGE_READ"] = "files"      # 不接真实 SQLite
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import adjust, trade_calendar, stock_risk_news as risk
from jobs.download_klines_baostock import sync_daily_klines_from_tencent as sync

days = [(dt.date(2026, 7, 1) + dt.timedelta(i)).isoformat() for i in range(92)]
days = [x for x in days if dt.date.fromisoformat(x).weekday() < 5][-60:]
trade_calendar._fetch = lambda a, b: days + ["2026-10-08"]
root = pathlib.Path(tempfile.mkdtemp())
cache = root / "topdown" / "kline_cache" / "sh600000.json"
cache.parent.mkdir(parents=True)
cache.write_text(json.dumps({"code": "sh600000", "bars": [[x, 20, 20, 20, 20, 100, 1e8, 10, 1, 20, 1.0] for x in days]}))
sync(data_root=root, backfill_missing=False, snapshot_items=[
    {"code": "sh600000", "name": "x", "price": 10, "pre_close": 10, "amount_yi": 5, "volume_hands": 1, "date": "2026-10-08"}])
view = adjust.view(json.loads(cache.read_text())["bars"])
assert view[-2][2] == view[-1][2] == 10, view[-2:]

risk.local_news = lambda *a: []
risk._tavily = lambda q: [{"url": "u1", "title": "万科A 股东减持", "content": "x"},
                          {"url": "u2", "title": "别的公司", "content": "y"}]
got = risk.search_stock_risk_news("万 科A")
assert len(got) == 1 and "u1" in got[0], got
print("OK")
