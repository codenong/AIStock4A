"""不复权落盘 + 本地复权的离线测试(用假的 baostock)：python tools/verify_adjust.py"""
import json
import os
import sys
import tempfile
import types
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["ASTOCK_DATA_DIR"] = str(TMP)
os.environ["STORAGE_READ"] = "files"      # 不接真实 SQLite
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from datasource import adjust
from datasource import kline_store as ks
from jobs import download_klines_baostock as dl

# 01-07 10送10：昨收 20，除权参考价 10
DATA = [("2026-01-05", 20, 0), ("2026-01-06", 20, 20), ("2026-01-07", 11, 10), ("2026-01-08", 12, 11)]
upto, starts = [3], []


def query(code, fields, start_date, end_date, frequency, adjustflag):
    assert adjustflag == "3" and fields.endswith("preclose")
    starts.append(start_date)
    rows = [[d, p, p, p, p, 100000, 1e6, 5, 1, pre or ""] for d, p, pre in DATA[:upto[0]] if d >= start_date]
    it = iter(rows)
    cur = []
    rs = types.SimpleNamespace(error_code="0", get_row_data=lambda: [str(x) for x in cur[0]])
    rs.next = lambda: bool(cur.__setitem__(slice(None), [r for r in [next(it, None)] if r]) or cur)
    return rs


sys.modules["baostock"] = types.SimpleNamespace(
    login=lambda: types.SimpleNamespace(error_code="0"), logout=lambda: None,
    query_history_k_data_plus=query)

path = TMP / "topdown/kline_cache/sh600000.json"


def run():
    dl.download_all_klines(data_root=TMP, codes_filter=["sh600000"], min_age_hours=0,
                           days=750, verbose=False)
    return json.loads(path.read_text())["bars"]


# 旧的前复权缓存会被整段替换
path.parent.mkdir(parents=True)
path.write_text(json.dumps({"updated_ts": 9e9, "bars": [["2025-01-01", 1, 1, 1, 1, 1, 1, 1, 1]] * 300}))
raw = run()
assert [b[0] for b in raw] == [d for d, *_ in DATA[:3]]
assert [b[2] for b in raw] == [20, 20, 11]                  # 落盘为不复权
assert [b[10] for b in raw] == [1, 1, 2]                    # 后复权因子

assert [b[2] for b in adjust.view(raw)] == [10, 10, 11]     # 最新价=实际价，无缺口
assert [b[2] for b in adjust.view(raw, "hfq")] == [20, 20, 22]
assert [b[2] for b in adjust.view(raw, "none")] == [20, 20, 11]
assert len(adjust.view(raw)[0]) == 9
assert adjust.view(raw[1:], "hfq")[-1][2] == 22             # 裁掉旧行，后复权值不变

# 快照/腾讯临时行
assert adjust.next_weekday("2026-01-09") == "2026-01-12"
snap = {"code": "sh600000", "name": "x", "price": 12, "amount_yi": 1, "date": "2026-01-08",
        "volume_hands": 1000, "pre_close": 11}
path.write_text(json.dumps({"bars": raw * 1}))
bars = [["2025-%03d" % i, 20, 20, 20, 20, 1, 1, 1, 1, 20, 1] for i in range(60)]
dl._save_cached_kline(path, "sh600000", bars + raw)
dl.sync_daily_klines_from_tencent(data_root=TMP, snapshot_items=[snap], backfill_missing=False)
last = json.loads(path.read_text())["bars"][-1]
assert adjust.is_provisional(last) and last[2] == 12 and last[10] == 2

# 增量只从确认行往前 5 天拉取，并覆盖临时行
upto[0] = 4
starts.clear()
last = run()[-1]
assert starts == ["2026-01-02"] and not adjust.is_provisional(last) and last[10] == 2
assert ks.nodes("sh600000", TMP)[-1]["close"] == 12
print("OK")
