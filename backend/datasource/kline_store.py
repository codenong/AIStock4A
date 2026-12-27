"""K 线唯一访问层。

个股(沪深 A 股) : data/topdown/kline_cache/<code>.json (TopDown 缓存：不复权落盘，读取时复权，见 adjust.py)
板块/指数/ETF/北交所 : data/raw/klines.json (TopDown 没有这些数据)
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from datasource import adjust

_STOCK = re.compile(r"^(sh6[08]\d{4}|sz[03]0\d{4})$")
_LOCK = threading.RLock()
MAX_AGE_HOURS = 16.0
DAYS = 750
_TRIED: dict[str, float] = {}      # 在线读取触发同步的冷却


def is_stock(code: str) -> bool:
    return bool(_STOCK.match(str(code or "").lower()))


def _root(root=None) -> Path:
    if root:
        return Path(root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env) if env else Path(__file__).resolve().parents[1] / "data"


def _read(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _path(code: str, root=None) -> Path:
    return _root(root) / "topdown" / "kline_cache" / f"{code.lower()}.json"


def nodes(code: str, root=None) -> list[dict]:
    """个股日 K (升序 dict)，换手率从 raw/turnover.json 合并。没有缓存返回 []。"""
    turns = _read(_root(root) / "raw" / "turnover.json").get(code) or {}
    out = []
    for b in adjust.view(_read(_path(code, root)).get("bars") or []):
        if len(b) < 6:
            continue
        out.append({
            "date": b[0], "open": b[1], "close": b[2], "last": b[2], "high": b[3], "low": b[4],
            "volume": b[5], "amount": b[6] if len(b) > 6 and b[6] else None,
            "turnover": turns.get(b[0]),
        })
    return out


def pool(root=None) -> list[str]:
    """需要跟踪的个股清单(含旧 klines.json 里出现过的个股，保证信号股池不丢)。"""
    raw = _root(root) / "raw"
    saved = _read(raw / "stock_pool.json").get("codes") or []
    legacy = [c for c in _read(raw / "klines.json") if is_stock(c)]
    return sorted(set(saved) | set(legacy))


def register(codes, root=None) -> None:
    merged = sorted(set(pool(root)) | {c for c in codes if is_stock(c)})
    _write(_root(root) / "raw" / "stock_pool.json", {"codes": merged})


def load_store(root=None) -> dict:
    """与旧 klines.json 同结构 {code: {"nodes": [...]}}；个股只来自 kline_cache。"""
    store = {c: v for c, v in _read(_root(root) / "raw" / "klines.json").items() if not is_stock(c)}
    codes = set(pool(root))
    try:
        from config import universe
        codes |= {c for c in universe.all_codes(include_pool=False) if is_stock(c)}
    except ImportError:
        pass
    for code in sorted(codes):
        bars = nodes(code, root)
        if bars:
            store[code] = {"nodes": bars}
    return store


def sync(codes, root=None) -> None:
    """经 TopDown 下载器增量同步(新股票和旧格式缓存整段下载)。失败时保留原缓存。"""
    codes = [c for c in codes if is_stock(c)]
    if not codes:
        return
    with _LOCK:
        try:
            from jobs.download_klines_baostock import download_all_klines
            stats = download_all_klines(data_root=_root(root), codes_filter=codes, days=DAYS,
                                        min_age_hours=0, verbose=False)
            if stats.get("failed"):
                print(f"[kline] {stats['failed']}/{len(codes)} 只下载失败，保留原缓存", flush=True)
        except Exception as e:
            print(f"[kline] Baostock 同步失败: {type(e).__name__}: {e}", flush=True)
        finally:
            # download_all_klines 会登出，让估值模块下次重新登录
            from datasource import valuation_engine as ve
            ve._BS_LOGGED_IN = False


def top_up(codes, until: str, source_fn, root=None) -> None:
    """Baostock 当日数据未出时，用腾讯补缺的交易日(次日同步时会被覆盖)。"""
    from jobs.download_klines_baostock import _save_cached_kline
    stale = {}
    for c in codes:
        bars = _read(_path(c, root)).get("bars") or []
        if bars and str(bars[-1][0]) < until:
            stale[c] = bars
    if not stale:
        return
    got = source_fn(list(stale), limit=10) or {}
    for code, bars in stale.items():
        new = [[n["date"], n["open"], n.get("close") or n.get("last"), n["high"], n["low"],
                n["volume"], 0.0, None, None]
               + ([None, None, 1] if adjust.is_raw(bars) else [])
               for n in got.get(code) or [] if str(bars[-1][0]) < n["date"] <= until]
        if new:
            _save_cached_kline(_path(code, root), code, bars + sorted(new))


def fetch_kline(codes, limit: int, fallback) -> dict:
    """与数据源 fetch_kline 同签名：个股走 kline_cache(缺失/过期先同步)，其余走 fallback。"""
    stocks = [c for c in codes if is_stock(c)]
    others = [c for c in codes if not is_stock(c)]
    old = [c for c in stocks if not _path(c).exists()
           or time.time() - _path(c).stat().st_mtime > MAX_AGE_HOURS * 3600]
    old = [c for c in old if time.time() - _TRIED.get(c, 0) > 600]
    _TRIED.update({c: time.time() for c in old})
    sync(old)
    out = dict(fallback(others, limit=limit) or {}) if others else {}
    for c in stocks:
        bars = nodes(c)
        if bars:
            out[c] = bars[-limit:]
    return out
