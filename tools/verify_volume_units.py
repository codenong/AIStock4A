"""成交量单位与动态股票池成交额的离线测试：python tools/verify_volume_units.py"""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from datasource import global_market_fetcher as gmf
from datasource import tencent
from datasource.market_screener import parse_tencent_batch_quotes
from datasource.units import is_star_board
from engines.auto_universe import build_auto_universe_from_sectors as build

assert is_star_board("sh688981") and is_star_board("689009")
assert not any(map(is_star_board, ["sh000688", "sh588000", "sh600519", "sz300750"]))

# 腾讯 K 线：主板原样，科创板 股→手
row = lambda v: ["2026-12-25", "10", "10", "10", "10", str(v)]
assert tencent._bars([row(1000000)], "sh600000")[0]["volume"] == 1000000
assert tencent._bars([row(100000000)], "sh688981")[0]["volume"] == 1000000

# 新浪 K 线：股→手
tencent.nethttp.http_text = lambda *a, **k: 'var x=([{"day":"2026-12-25","open":"10","high":"10","low":"10","close":"10","volume":"100000000"}]);'
assert tencent._sina_kline("sh600000", 1)[0]["volume"] == 1000000

# 腾讯批量行情
def quote(code, vol):
    p = ["0"] * 50
    p[1], p[3], p[30], p[36] = "测试", "10", "20261225150000", str(vol)
    return f'v_{code}="{"~".join(p)}";'
assert parse_tencent_batch_quotes(quote("sh688981", 100000000))[0]["volume_hands"] == 1000000

# 动态股票池用的腾讯 K 线
payload = json.dumps({"data": {"sh688981": {"qfqday": [row(100000000)] * 20}}}).encode()
gmf._build_direct_opener = lambda: NS(open=lambda *a, **k: io.BytesIO(payload))
rows = gmf.fetch_ashare_kline_tencent("sh688981")

# 10 元 × 100 万手 = 10 亿元 = 100000 万元
m = NS(code="sh688981", name="测试", sub_sectors=[], is_st=False,
       theme_revenue_ratio=1.0, overseas_revenue_ratio=0.0)
assert build([m], {"sh688981": rows})[0].avg_turnover_20d_wan == 100000.0
print("OK")
