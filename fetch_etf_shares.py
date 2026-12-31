#!/usr/bin/env python3
"""采集行业 ETF 的历史每日份额。在项目根目录运行:
  .venv/bin/python fetch_etf_shares.py            # 默认从 2022-10-01 起
  .venv/bin/python fetch_etf_shares.py 2025-01-01
输出 etf_shares.csv(date,code,shares)。中断后重跑会跳过已取到的日期。"""
import csv, json, sys, time
from datetime import date, timedelta
from pathlib import Path
import akshare as ak
import pandas as pd

cfg = json.load(open("backend/config/sector_etfs.json", encoding="utf-8"))
codes = [c[2:] for c in cfg["etfs"]] + [cfg["bench"][2:]]
sh = {c[2:] for c in list(cfg["etfs"]) + [cfg["bench"]] if c.startswith("sh")}
sz = set(codes) - sh
start = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date(2022, 10, 1)
end = date.today()
out = Path("etf_shares.csv")
rows = {}
if out.exists():
    for r in csv.DictReader(out.open()):
        rows[(r["date"], r["code"])] = r["shares"]

def save():
    with out.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "code", "shares"])
        w.writerows((d, c, v) for (d, c), v in sorted(rows.items()))

def add(df, day_col, wanted):
    n = 0
    for _, r in df.iterrows():
        code = str(r["基金代码"]).zfill(6)
        if code in wanted:
            rows[(str(pd.to_datetime(r[day_col]).date()), code)] = float(str(r["基金份额"]).replace(",", ""))
            n += 1
    return n

# 深交所: 按区间取，每段不超过 6 个月
d = start
while d <= end:
    e = min(d + timedelta(days=170), end)
    for attempt in range(3):
        try:
            df = ak.fund_scale_daily_szse(start_date=d.strftime("%Y%m%d"), end_date=e.strftime("%Y%m%d"), symbol="ETF")
            print("深交所", d, e, "条数", add(df, "日期", sz), flush=True)
            break
        except Exception as exc:
            print("深交所失败", d, e, type(exc).__name__, exc, flush=True)
            time.sleep(5)
    save()
    d = e + timedelta(days=1)

# 上交所: 一天一次
done = {day for day, c in rows if c in sh}
day, fails, i = start, 0, 0
while day <= end and fails < 10:
    s = day.isoformat()
    if day.weekday() < 5 and s not in done:
        try:
            add(ak.fund_etf_scale_sse(date=day.strftime("%Y%m%d")), "统计日期", sh)
            fails = 0
        except Exception as exc:          # 节假日也会走到这里
            fails += 1
            print("上交所无数据", s, type(exc).__name__, flush=True)
        i += 1
        if i % 20 == 0:
            save()
            print("上交所进度", s, flush=True)
        time.sleep(0.6)
    day += timedelta(days=1)
if fails >= 10:
    print("连续失败 10 次，已停止；检查网络后重跑")
save()
count = pd.DataFrame([(d, c) for d, c in rows], columns=["date", "code"]).groupby("code").date.agg(["count", "min", "max"])
print(count.to_string())
