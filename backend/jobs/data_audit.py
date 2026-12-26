"""
Stage 93: 统一数据完整性体检与补全工具 (backend/jobs/data_audit.py)
一次性审计全部 4 层本地缓存（拒绝“缺哪补哪、带着 None 静默打分”）：
1. 底座层 (universe_cache.json): code / name / industry (排除退市黑名单)
2. 截面层 (market_snapshot_cache.json): price>0 / total_mv_yi>0 / amount_yi>0 / turnover_pct>0 / pe_ttm / pb
3. 日线层 (kline_cache/<code>.json): >=60 bar / real amount / real peTTM / real pbMRQ / 最新日期
4. 财报与分红层 (financial_cache/ + dividend_cache/): 法定最新报告期 / 同期去年报告期(算同比) / revenue / net_profit / debt_ratio / roe_pct / 股息缓存

用法：
  # 体检三赛道候选池（推荐，快速精准）
  PYTHONPATH=backend .venv/bin/python -m jobs.data_audit --scope candidates

  # 体检全市场（剔除大金融与黑名单）
  PYTHONPATH=backend .venv/bin/python -m jobs.data_audit --scope all

  # 体检并自动补齐缺失的 K线/peTTM·pbMRQ、财报与分红
  PYTHONPATH=backend .venv/bin/python -m jobs.data_audit --scope candidates --fix
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import normalize_ashare_code
from datasource.market_screener import _is_excluded_financial, _is_premarket_zero_volume
from datasource.valuation_engine import (
    _expected_latest_report_date,
    fetch_dividend_history,
    fetch_financial_reports,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _has_yoy_pair(reports: List[Dict[str, Any]]) -> bool:
    if not reports or len(reports) < 2:
        return False
    rd0 = str(reports[0].get("report_date") or "")[:10]
    if len(rd0) < 10:
        return False
    try:
        target = f"{int(rd0[:4]) - 1}{rd0[4:10]}"
    except Exception:
        return False
    return any(str(r.get("report_date") or "")[:10] == target for r in reports[1:])


def audit_data_completeness(
    data_root: Path,
    *,
    scope: str = "candidates",
    codes_filter: Optional[List[str]] = None,
    save_report: bool = True,
) -> Dict[str, Any]:
    td_dir = Path(data_root) / "topdown"
    uni_raw = _load_json(td_dir / "universe_cache.json", {})
    uni_items: List[Dict[str, Any]] = uni_raw.get("items") or []
    bl_raw = _load_json(td_dir / "kline_blacklist.json", {})
    blacklist = set(bl_raw.keys()) if isinstance(bl_raw, dict) else set()
    snap_raw = _load_json(td_dir / "market_snapshot_cache.json", {})
    snap_items: List[Dict[str, Any]] = snap_raw.get("items") or []
    snap_map = {str(x.get("code") or ""): x for x in snap_items if x.get("code")}

    # Determine target codes
    if codes_filter:
        target_codes = [c for raw in codes_filter if (c := normalize_ashare_code(raw))]
    elif scope == "candidates" and snap_items:
        from datasource.composite_screener import prefilter_three_tracks

        cands = prefilter_three_tracks(snap_items)
        target_codes = [c["code"] for c in cands if c.get("code")]
    else:
        target_codes = [
            u["code"]
            for u in uni_items
            if u.get("code")
            and u["code"] not in blacklist
            and not _is_excluded_financial(u.get("name", ""), u.get("industry", ""))
        ]

    n = len(target_codes)
    expected_rd = _expected_latest_report_date()
    uni_map = {str(u.get("code") or ""): u for u in uni_items if u.get("code")}

    checks = {
        "universe_industry": 0,
        "snap_price_mv": 0,
        "snap_amt_turn": 0,
        "snap_pe_pb": 0,
        "kline_60bars": 0,
        "kline_real_amount": 0,
        "kline_real_pepb": 0,
        "fin_exists": 0,
        "fin_latest_quarter": 0,
        "fin_yoy_pair": 0,
        "fin_debt_roe": 0,
        "fin_bps": 0,
        "div_cached": 0,
    }
    missing_by_layer: Dict[str, List[str]] = {
        "kline_missing_or_no_pepb": [],
        "fin_missing_or_stale": [],
        "div_missing": [],
        "snap_missing_or_zero_vol": [],
    }

    kline_dir = td_dir / "kline_cache"
    fin_dir = td_dir / "financial_cache"
    div_dir = td_dir / "dividend_cache"

    for code in target_codes:
        u = uni_map.get(code) or {}
        if u.get("industry"):
            checks["universe_industry"] += 1

        s = snap_map.get(code)
        if s and float(s.get("price") or 0) > 0 and float(s.get("total_mv_yi") or 0) > 0:
            checks["snap_price_mv"] += 1
        if s and float(s.get("amount_yi") or 0) > 0 and float(s.get("turnover_pct") or 0) > 0:
            checks["snap_amt_turn"] += 1
        else:
            missing_by_layer["snap_missing_or_zero_vol"].append(code)
        if s and s.get("pe_ttm") is not None and s.get("pb") is not None:
            checks["snap_pe_pb"] += 1

        kp = kline_dir / f"{code}.json"
        k_ok = False
        k_pepb_ok = False
        if kp.exists():
            kd = _load_json(kp, {})
            bars = kd.get("bars") or []
            if isinstance(bars, list) and len(bars) >= 60:
                checks["kline_60bars"] += 1
                k_ok = True
                last = bars[-1]
                if isinstance(last, list) and len(last) >= 7 and float(last[6] or 0) > 0:
                    checks["kline_real_amount"] += 1
                if isinstance(last, list) and len(last) >= 9:
                    checks["kline_real_pepb"] += 1
                    k_pepb_ok = True
        if not (k_ok and k_pepb_ok):
            missing_by_layer["kline_missing_or_no_pepb"].append(code)

        fp = fin_dir / f"{code}.json"
        f_ok = False
        if fp.exists():
            fd = _load_json(fp, {})
            reps = fd.get("data") or []
            if isinstance(reps, list) and reps:
                checks["fin_exists"] += 1
                rd0 = str(reps[0].get("report_date") or "")[:10]
                if rd0 >= expected_rd:
                    checks["fin_latest_quarter"] += 1
                    f_ok = True
                if _has_yoy_pair(reps):
                    checks["fin_yoy_pair"] += 1
                if reps[0].get("debt_ratio") is not None and reps[0].get("roe_pct") is not None:
                    checks["fin_debt_roe"] += 1
                if reps[0].get("bps") is not None:
                    checks["fin_bps"] += 1
        if not f_ok:
            missing_by_layer["fin_missing_or_stale"].append(code)

        dp = div_dir / f"{code}.json"
        if dp.exists():
            checks["div_cached"] += 1
        else:
            missing_by_layer["div_missing"].append(code)

    coverage = {
        k: round((v / n * 100.0), 1) if n > 0 else 0.0
        for k, v in checks.items()
    }
    weak_fields = [f"{k}({pct}%)" for k, pct in coverage.items() if pct < 95.0]

    report = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": scope,
        "target_count": n,
        "expected_latest_report_date": expected_rd,
        "snapshot_is_premarket_zero": _is_premarket_zero_volume(snap_items),
        "counts": checks,
        "coverage_pct": coverage,
        "weak_fields_below_95pct": weak_fields,
        "missing_samples": {k: v[:20] for k, v in missing_by_layer.items()},
        "missing_counts": {k: len(v) for k, v in missing_by_layer.items()},
    }
    if save_report:
        out_p = td_dir / "data_audit_report.json"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def print_audit_table(report: Dict[str, Any]) -> None:
    print(f"\n=== AIStock4A 数据完整性体检报告 (scope={report['scope']}, 标的={report['target_count']} 只, 应齐备财报期>={report['expected_latest_report_date']}) ===")
    if report.get("snapshot_is_premarket_zero"):
        print("[WARN] 当前 market_snapshot_cache.json 处于盘前成交额清零状态！")
    counts = report.get("counts") or {}
    cov = report.get("coverage_pct") or {}
    n = report.get("target_count") or 0
    for k, pct in cov.items():
        flag = "OK  " if pct >= 95.0 else ("WARN" if pct >= 80.0 else "MISS")
        print(f"  [{flag}] {k:<22} {counts.get(k,0):>5}/{n:<5} ({pct:>5.1f}%)")
    if report.get("weak_fields_below_95pct"):
        print("-> 未达 95% 完整度的字段:", ", ".join(report["weak_fields_below_95pct"]))
    print("-> 缺失明细数:", json.dumps(report.get("missing_counts") or {}, ensure_ascii=False))
    print()


def _fix_missing(data_root: Path, report: Dict[str, Any]) -> None:
    samples = report.get("missing_samples") or {}
    td_dir = Path(data_root) / "topdown"
    snap_raw = _load_json(td_dir / "market_snapshot_cache.json", {})
    snap_items = snap_raw.get("items") or []
    if report["scope"] == "candidates" and snap_items:
        from datasource.composite_screener import prefilter_three_tracks

        target_codes = [c["code"] for c in prefilter_three_tracks(snap_items)]
    else:
        target_codes = list(samples.get("kline_missing_or_no_pepb") or [])

    if report["missing_counts"].get("kline_missing_or_no_pepb", 0) > 0:
        from jobs.download_klines_baostock import download_all_klines

        print(f"[fix] 正在补齐缺失 K线/peTTM·pbMRQ ({report['missing_counts']['kline_missing_or_no_pepb']} 只)...")
        download_all_klines(
            data_root=data_root,
            days=750,
            codes_filter=target_codes if report["scope"] == "candidates" else None,
            upgrade_pepb=True,
            verbose=False,
        )

    if report["missing_counts"].get("fin_missing_or_stale", 0) > 0:
        print(f"[fix] 正在补齐缺失/过期财报 ({len(target_codes)} 只目标)...")
        for c in target_codes:
            fetch_financial_reports(c, use_cache=True)

    if report["missing_counts"].get("div_missing", 0) > 0:
        print(f"[fix] 正在补齐缺失分红 ({len(target_codes)} 只目标)...")
        for c in target_codes:
            fetch_dividend_history(c, use_cache=True)


def main() -> int:
    load_dotenv_safe()
    parser = argparse.ArgumentParser(description="Audit and optionally backfill all 4 local data layers")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--scope", choices=["candidates", "all"], default="candidates")
    parser.add_argument("--codes", default="", help="Comma-separated codes filter")
    parser.add_argument("--fix", action="store_true", help="Automatically backfill missing K-line/peTTM·pbMRQ, financials, and dividends")
    args = parser.parse_args()

    root = Path(args.data_root) if args.data_root else _resolve_data_root()
    codes = [x.strip() for x in args.codes.split(",") if x.strip()] if args.codes else None
    rep = audit_data_completeness(root, scope=args.scope, codes_filter=codes)
    print_audit_table(rep)

    if args.fix:
        _fix_missing(root, rep)
        rep2 = audit_data_completeness(root, scope=args.scope, codes_filter=codes)
        print_audit_table(rep2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
