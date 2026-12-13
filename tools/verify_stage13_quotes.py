import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import (
    MultiSourceQuoteProvider,
    parse_sina_futures_jsonp,
    parse_sina_fx_jsonp,
    parse_sina_us_kline_json,
    parse_stooq_csv,
    parse_tencent_kline_json,
)
from datasource.global_signals import DailyBar


def test_parsers():
    tc_raw = json.dumps({
        "code": 0,
        "data": {"usXLE": {"day": [["2026-12-10", "90.0", "91.0", "91.5", "89.8", "10000"], ["2026-12-11", "91.2", "94.5", "95.0", "91.0", "25000"]]}},
    })
    tc_bars = parse_tencent_kline_json(tc_raw)
    assert len(tc_bars) == 2 and tc_bars[-1].close == 94.5 and tc_bars[-1].volume == 25000.0

    sina_us = json.dumps([
        {"d": "2026-12-10", "o": "100", "h": "102", "l": "99", "c": "101", "v": "5000"},
        {"d": "2026-12-11", "o": "101", "h": "105", "l": "100.5", "c": "104.2", "v": "9000"},
    ])
    su_bars = parse_sina_us_kline_json(sina_us)
    assert len(su_bars) == 2 and su_bars[-1].close == 104.2

    sina_fut = 'var _d=([{"date":"2026-12-10","open":"72.0","high":"73.1","low":"71.5","close":"72.8","volume":"12000"},{"date":"2026-12-11","open":"72.9","high":"76.2","low":"72.7","close":"75.8","volume":"30000"}]);'
    sf_bars = parse_sina_futures_jsonp(sina_fut)
    assert len(sf_bars) == 2 and sf_bars[-1].close == 75.8

    sina_fx = 'var _fx=("2026-12-10,3.60,3.59,3.62,3.61|2026-12-11,3.61,3.60,3.68,3.67");'
    fx_bars = parse_sina_fx_jsonp(sina_fx)
    assert len(fx_bars) == 2 and fx_bars[-1].close == 3.67

    stooq_csv = "Date,Open,High,Low,Close,Volume\n2026-12-10,14.0,15.0,13.8,14.5,0\n2026-12-11,14.6,18.0,14.5,17.8,0\n"
    sq_bars = parse_stooq_csv(stooq_csv)
    assert len(sq_bars) == 2 and sq_bars[-1].close == 17.8


def test_cache_fallback():
    with tempfile.TemporaryDirectory() as tmp:
        cache_file = Path(tmp) / "global_quotes_cache.json"
        prov = MultiSourceQuoteProvider(cache_path=cache_file)
        sample = [DailyBar(date=f"2026-12-0{i}", open=10.0, high=11.0, low=9.5, close=10.5, volume=100.0) for i in range(1, 8)]
        prov._save_cache("XLE", "tencent", sample)
        loaded = prov._load_cache("XLE", 25)
        assert len(loaded) == 7 and loaded[-1].date == "2026-12-07"


if __name__ == "__main__":
    test_parsers()
    test_cache_fallback()
    print("ALL STAGE 13 MULTI-SOURCE QUOTE TESTS PASSED!")
