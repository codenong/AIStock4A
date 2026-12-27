"""K 线统一来源的离线测试：python tools/verify_kline_store.py (不联网，只写临时目录)"""
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["ASTOCK_DATA_DIR"] = str(TMP)
os.environ["STORAGE_READ"] = "files"      # 不接真实 SQLite
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from datasource import kline_store as ks
from datasource import valuation_engine as ve
from engines import periods
from jobs import download_klines_baostock as dl

assert ks.is_stock("sh600519") and ks.is_stock("sz300750") and ks.is_stock("sh688981")
assert not any(map(ks.is_stock, ["sh000300", "sz399001", "pt01801081", "sh510300", "bj430047"]))

node = {"date": "2026-01-01", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
(TMP / "raw").mkdir()
(TMP / "raw/klines.json").write_text(json.dumps(
    {c: {"nodes": [node]} for c in ["sh600000", "sh600001", "sh000300", "pt01801081"]}))
cache = TMP / "topdown/kline_cache"
cache.mkdir(parents=True)
rows = [["2026-12-24", 10, 11, 12, 9, 100, 110000, 5.0, 1.0]]
(cache / "sh600000.json").write_text(json.dumps({"bars": rows}))

store = ks.load_store(TMP)
assert store["sh600000"]["nodes"][0]["close"] == 11          # 个股来自 kline_cache
assert "sh600001" not in store                               # 不再回退旧数据
assert {"sh000300", "pt01801081"} <= set(store)
assert ve.load_cached_kline("sh600000")[-1][2] == 11
assert ve.load_cached_kline("sh600001") == []
assert periods._candidates("sh600000")[0][0][-1]["close"] == 11
assert "sh600001" in ks.pool(TMP)                            # 股池不丢

# 腾讯补当日
ks.top_up(["sh600000"], "2026-12-25", lambda c, limit: {"sh600000": [
    dict(node, date="2026-12-25", close=13), dict(node, date="2026-12-26")]}, TMP)
assert [b["date"] for b in ks.nodes("sh600000", TMP)] == ["2026-12-24", "2026-12-25"]

# fetch_kline：缺失的个股先同步；指数走原数据源
calls = []
def fake_download(**kw):
    calls.extend(kw["codes_filter"])
    dl._save_cached_kline(cache / "sz000001.json", "sz000001", rows)
    return {}
dl.download_all_klines = fake_download
got = ks.fetch_kline(["sz000001", "sh000300"], 5, lambda c, limit: {x: ["online"] for x in c})
assert calls == ["sz000001"] and got["sh000300"] == ["online"] and got["sz000001"][-1]["close"] == 11

# fetch_daily 端到端：个股从 klines.json 移出，指数/板块保留
from jobs import fetch_daily as fd

class Src:
    def fetch_kline(self, codes, limit=0):
        assert not any(map(ks.is_stock, codes)), "个股不应走旧抓取"
        return {c: [dict(node, date="2026-12-25")] for c in codes}
    def close(self):
        pass

fd.RAW, fd.LOG_DIR = str(TMP / "raw"), str(TMP / "logs")
fd.KLINE_FILE = str(TMP / "raw/klines.json")
fd.get_source = lambda: Src()
dl.download_all_klines = lambda **kw: {}
from jobs import backfill_turnover as bt
bt.fetch_latest_turnover = lambda codes: {"sh600000": 3.5}
fd.main(["--only", "sh600000", "--no-sentiment"])
left = json.loads((TMP / "raw/klines.json").read_text())
assert "sh600000" not in left and "pt01801081" in left and "sh000300" in left
assert "sh600001" in left                                    # 尚无缓存的旧数据不删
assert ks.nodes("sh600000", TMP)[-1]["turnover"] == 3.5
print("OK")
