#!/usr/bin/env python3
"""采集中证行业/主题指数的历史成交额。在项目根目录运行:
  .venv/bin/python fetch_theme_indices.py           # 只取有跟踪产品的(推荐)
  .venv/bin/python fetch_theme_indices.py --all     # 全部行业/主题指数
输出 theme_index_daily.csv.gz 和 theme_index_list.csv。中断后重跑会接着取。"""
import sys, time
from datetime import date
from pathlib import Path
import akshare as ak
import pandas as pd
import requests

START = "20230101"
URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
INTERVAL, WAITS = 10, (30, 120)          # 请求间隔；被拦后的退避秒数
session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://www.csindex.com.cn/", "Accept": "application/json, text/plain, */*"})


class Blocked(RuntimeError):
    pass


def hist(code):
    """直接请求中证接口；返回的不是 JSON 时退避重试。"""
    params = {"indexCode": code, "startDate": START, "endDate": date.today().strftime("%Y%m%d")}
    for wait in (*WAITS, None):
        r = session.get(URL, params=params, timeout=30)
        try:
            rows = r.json().get("data") or []
            break
        except ValueError:
            info = f"HTTP {r.status_code}，返回开头: {r.text[:120]!r}"
            if wait is None:
                raise Blocked(info)
            print(f"  被拦截({info})，{wait} 秒后重试", flush=True)
            time.sleep(wait)
    d = pd.DataFrame(rows)
    if d.empty:
        return d
    d = d.rename(columns={"tradeDate": "date", "tradingValue": "amount"})
    d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
    return d[["date", "close", "amount"]]


lst = (getattr(ak, "index_all_csindex", None) or ak.index_csindex_all)()   # 1.20.44 起改名
print("清单列名:", list(lst.columns), "总数", len(lst))
need = {"指数代码", "指数简称"}
if not need <= set(lst.columns):
    sys.exit("清单列名与预期不符，请把上面的列名发给我")
for col, words in (("资产类别", "股票"), ("指数类别", "行业|主题")):
    if col in lst.columns:
        print(col, "取值:", lst[col].astype(str).value_counts().head(8).to_dict())
        lst = lst[lst[col].astype(str).str.contains(words)]
if "--all" not in sys.argv and "跟踪产品" in lst.columns:
    lst = lst[lst["跟踪产品"].astype(str).str.strip().isin(["是", "Y", "True", "1"])]
lst.to_csv("theme_index_list.csv", index=False, encoding="utf-8-sig")
print("要采集", len(lst), "个")

parts = Path("theme_index_parts")
parts.mkdir(exist_ok=True)
fails = 0
for i, (code, name) in enumerate(zip(lst["指数代码"].astype(str), lst["指数简称"]), 1):
    code = code.zfill(6) if code.isdigit() else code
    print(f'fetch {code}')
    f = parts / f"{code}.csv"
    if f.exists():
        continue
    try:
        d = hist(code)
        if len(d):
            d.insert(0, "name", name)
            d.insert(0, "code", code)
            d.to_csv(f, index=False)
        else:
            print("无数据", code, name, flush=True)
        fails = 0
    except Exception as exc:
        fails += 1
        print("失败", code, name, type(exc).__name__, str(exc)[:200], flush=True)
        if fails >= 3:
            print("连续失败 3 个，停止。等半小时再重跑，已取到的不会重复请求")
            break
    if i % 20 == 0:
        print(f"进度 {i}/{len(lst)}", flush=True)
    time.sleep(INTERVAL)

files = sorted(parts.glob("*.csv"))
if files:
    out = pd.concat([pd.read_csv(f, dtype={"code": str}) for f in files])
    out.to_csv("theme_index_daily.csv.gz", index=False)
    print("完成", out.code.nunique(), "个指数", out.date.min(), "~", out.date.max(), "行数", len(out))
