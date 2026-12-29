#!/usr/bin/env python3
"""风险资讯过滤与去重 (不联网)。"""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import stock_risk_news as risk
risk.local_news = lambda *a: []
hit = {"url": "u1", "title": "贵州茅台股东拟减持", "content": "x"}
risk._tavily = lambda q: [
    {"url": "a", "title": "百元股数量达145只", "content": "收盘价最高的是贵州茅台，下跌0.23%"},
    {"url": "b", "title": "贵州茅台，遭主动ETF大幅减持", "content": "贵州茅台遭大幅减持"},
    hit, dict(hit, url="u2")]
got = risk.search_stock_risk_news("贵州茅台")
assert len(got) == 1 and "u1" in got[0], got
print("OK")
