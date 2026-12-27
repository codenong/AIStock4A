#!/usr/bin/env python3
"""行业热度: 阈值、进出状态、缺数据报错 (不联网)。"""
import os
import datetime as dt, json, pathlib, random, sys, tempfile
os.environ["STORAGE_READ"] = "files"      # 不接真实 SQLite
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import sector_heat as sh

cfg = json.loads(sh.CONFIG.read_text(encoding="utf-8"))
codes = list(cfg["etfs"])
days = [(dt.date(2025, 1, 1) + dt.timedelta(i)).isoformat() for i in range(300)]
random.seed(1)
amount = {c: {d: random.uniform(0.9, 1.1) for d in days} for c in codes}
for d in days[-8:]:
    amount[codes[0]][d] = 4.0      # 第一只最近放量
close = {c: {d: 1.0 + 0.001 * i for i, d in enumerate(days)} for c in codes + [cfg["bench"]]}
root = pathlib.Path(tempfile.mkdtemp())
r = sh.run_sector_heat(root, amount_fn=amount.get, close_fn=lambda w: close)
top = r["sectors"][0]
assert top["code"] == codes[0] and top["state"] != "未放量" and top["days_in"] >= 5, top
assert r["count"] == 1 and (root / "topdown" / "sector_heat.json").exists()
try:
    sh.run_sector_heat(root, amount_fn=lambda c: {} if c == codes[1] else amount[c], close_fn=lambda w: close)
    raise AssertionError("缺数据应报错")
except RuntimeError:
    pass
print("OK")
