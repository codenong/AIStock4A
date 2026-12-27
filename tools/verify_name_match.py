"""股票名称与资讯匹配的离线测试：python tools/verify_name_match.py"""
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["ASTOCK_DATA_DIR"] = str(TMP)
os.environ["STORAGE_READ"] = "files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from datasource import stock_risk_news as s

titles = ["万科A收到问询函", "ST左江收到问询函", "*ST左江被立案", "无关公司公告"]
(TMP / "news").mkdir()
(TMP / "news" / f"{date.today().isoformat()}.json").write_text(
    json.dumps({"items": [{"title": t} for t in titles]}), encoding="utf-8")
s._tavily = lambda q: []

got = lambda name: s.search_stock_risk_news(name, max_results=5)
assert len(got("万 科Ａ")) == 1 and "万科A" in got("万 科Ａ")[0]
assert len(got("*ST左江")) == 2
assert got("*") == [] and got("") == []

# 在线结果走同样的归一化
s._tavily = lambda q: [{"url": "u", "title": "万 科Ａ解禁", "content": ""},
                       {"url": "v", "title": "别的公司", "content": ""}]
assert sum("解禁" in x for x in got("万科A")) == 1 and not any("别的" in x for x in got("万科A"))
print("OK")
