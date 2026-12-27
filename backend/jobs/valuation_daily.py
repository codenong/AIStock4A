"""
Stage 43: 独立每日估值与赔率计算任务 (Daily Valuation Job)
用法:
  python -m jobs.valuation_daily [--date YYYY-MM-DD] [--codes sh601600,sz000807] [--offline]
职责:
  每天盘后独立运行一次，收集强周期监控标的、auto_pool 标的及 klines.json 标的，
  计算大资金共识底价、合理中枢与赔率，落盘至 data/topdown/valuations.json。
  topdown_daily 与看板 API 仅消费该文件，实现完全解耦。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import normalize_ashare_code
from datasource.valuation_engine import ValuationStore, evaluate_stock_valuation
from datasource import kline_store

load_dotenv_safe()


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _collect_targets(
    data_dir: Path,
    extra_codes: Optional[List[str]] = None,
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[float]]]:
    """收集待估值标的及其行业/名称元数据，同时读取本地 klines.json 收盘价。"""
    targets: Dict[str, Dict[str, str]] = {}
    local_closes: Dict[str, List[float]] = {}

    topdown_dir = data_dir / "topdown"
    cyc_rows = _read_json(topdown_dir / "cyclical_status.json", [])
    if isinstance(cyc_rows, list):
        for row in cyc_rows:
            sec = str(row.get("sub_sector") or "")
            for st in row.get("watch_stocks") or []:
                code = normalize_ashare_code(str(st.get("code") or ""))
                if code:
                    targets[code] = {"name": str(st.get("name") or ""), "sector": sec}

    pool = _read_json(topdown_dir / "auto_pool.json", {})
    if isinstance(pool, dict):
        pool_items: List[Dict[str, Any]] = []
        pool_items.extend(pool.get("focus_waiting") or [])
        pool_items.extend(pool.get("held_protected") or [])
        for arr in (pool.get("watchlist_by_horizon") or {}).values():
            if isinstance(arr, list):
                pool_items.extend(arr)
        for item in pool_items:
            code = normalize_ashare_code(str(item.get("code") or ""))
            if code and code not in targets:
                targets[code] = {
                    "name": str(item.get("name") or ""),
                    "sector": f"{item.get('sub_sector', '')} {item.get('theme', '')}".strip(),
                }

    klines = kline_store.load_store(data_dir)
    if isinstance(klines, dict):
        for raw_code, series in klines.items():
            code = normalize_ashare_code(str(raw_code))
            if not code:
                continue
            if isinstance(series, dict):
                series = series.get("nodes") or series.get("bars") or series.get("klines") or []
            closes: List[float] = []
            if isinstance(series, list):
                for r in series:
                    try:
                        c = float(r["close"] if isinstance(r, dict) else r[2])
                        if c > 0:
                            closes.append(c)
                    except Exception:
                        continue
            if closes:
                local_closes[code] = closes
            if code not in targets:
                targets[code] = {"name": "", "sector": ""}

    for c in extra_codes or []:
        code = normalize_ashare_code(c)
        if code and code not in targets:
            targets[code] = {"name": "", "sector": ""}

    return targets, local_closes


def run_valuation_daily(
    *,
    data_dir: Optional[Path] = None,
    date: Optional[str] = None,
    codes: Optional[List[str]] = None,
    offline: bool = False,
    incremental_only: bool = False,
    debug: bool = False,
    snapshot_fetcher=None,
    kline_fetcher=None,
    notice_fetcher=None,
    financial_fetcher=None,
    dividend_fetcher=None,
    unlock_fetcher=None,
) -> Dict[str, Any]:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    root_data = Path(data_dir) if data_dir else (Path(env_dir) if env_dir else (BACKEND_DIR / "data"))
    run_date = date or datetime.now().strftime("%Y-%m-%d")
    store = ValuationStore(root_data / "topdown" / "valuations.json")
    existing = store.load()
    items: Dict[str, Any] = dict(existing.get("items") or {})

    targets, local_closes = _collect_targets(root_data, extra_codes=codes)
    if offline and snapshot_fetcher is None:
        snapshot_fetcher = lambda _c: None
    if offline and kline_fetcher is None:
        kline_fetcher = lambda _c, _n=750: []
    if offline and notice_fetcher is None:
        notice_fetcher = lambda _c: []
    if offline and financial_fetcher is None:
        financial_fetcher = lambda _c: []
    if offline and dividend_fetcher is None:
        dividend_fetcher = lambda _c: None
    if offline and unlock_fetcher is None:
        unlock_fetcher = lambda _c: []

    updated = 0
    skipped = 0
    for code, meta in targets.items():
        if incremental_only:
            prev_item = items.get(code)
            if isinstance(prev_item, dict) and prev_item.get("date") == run_date:
                skipped += 1
                continue
        val = evaluate_stock_valuation(
            code,
            sector_or_theme=meta.get("sector", ""),
            name=meta.get("name", ""),
            closes=local_closes.get(code),
            date=run_date,
            snapshot_fetcher=snapshot_fetcher,
            kline_fetcher=kline_fetcher,
            notice_fetcher=notice_fetcher,
            financial_fetcher=financial_fetcher,
            dividend_fetcher=dividend_fetcher,
            unlock_fetcher=unlock_fetcher,
        )
        if val:
            items[code] = val
            updated += 1

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": run_date,
        "count": len(items),
        "items": items,
    }
    store.save(payload)
    if debug:
        print(f"[DEBUG] data_dir={root_data} | 估值更新完成: 目标 {len(targets)} 只, 增量更新 {updated} 只, 复用今日缓存 {skipped} 只", file=sys.stderr)
    return payload


def main(argv: Optional[List[str]] = None) -> Dict[str, Any]:
    parser = argparse.ArgumentParser(description="Run daily institutional valuation & odds job")
    parser.add_argument("--date", default=None, help="Run date YYYY-MM-DD")
    parser.add_argument("--codes", default="", help="Comma-separated A-share codes")
    parser.add_argument("--data-dir", default=None, help="Data directory path")
    parser.add_argument("--offline", action="store_true", help="Use local klines.json only without network calls")
    parser.add_argument("--debug", action="store_true", help="Print debug logs")
    args = parser.parse_args(argv)

    extra = [c.strip() for c in args.codes.split(",") if c.strip()]
    res = run_valuation_daily(
        data_dir=Path(args.data_dir) if args.data_dir else None,
        date=args.date,
        codes=extra or None,
        offline=args.offline,
        debug=args.debug,
    )
    print(json.dumps({"date": res["date"], "count": res["count"], "updated_at": res["updated_at"]}, ensure_ascii=False))
    return res


if __name__ == "__main__":
    main()
