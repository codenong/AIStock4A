#!/usr/bin/env python3
"""只补“临时行且昨收为空”的股票 (不联网)。"""
import json, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from jobs import download_klines_baostock as dl

root = pathlib.Path(tempfile.mkdtemp())
cache = root / "topdown" / "kline_cache"
cache.mkdir(parents=True)
def write(code, *rows):
    (cache / f"{code}.json").write_text(json.dumps({"code": code, "bars": list(rows)}))
ok = ["2026-12-24", 1, 1, 1, 1, 1, 1, 1, 1, 1, 1.0]
write("sh600000", ok, ["2026-12-25", 1, 1, 1, 1, 1, 1, 1, 1, 1, None, 1])   # 相邻临时行
write("sh600001", ok, ["2026-12-28", 1, 1, 1, 1, 1, 1, 1, 1, None, None, 1])  # 缺日
write("sh600002", ok)
asked = []
def fake(**kw):
    asked.append((kw["codes_filter"], kw["min_age_hours"]))
    write("sh600001", ok)
dl.download_all_klines = fake
assert dl.repair_provisional(root) == {"need_repair": 1, "unrepaired": 0}
assert asked == [(["sh600001"], 0)], asked
assert dl.repair_provisional(root)["need_repair"] == 0 and len(asked) == 1
print("OK")
