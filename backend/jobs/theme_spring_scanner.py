"""第一层主题指数技术筛子与 2027 样本外预测日志（规则 S-2027-01）。

冻结规则（见 docs/THEME-PREREG-2027.md）：
  - 前置出清日：close <= 近60日最低 * 1.005 且 amount <= 0.65 * 前60日均额
  - 确认日 t0 ：过去 K'=20 日内存在出清日，且 ret1 >= +5.0%、amount >= 1.3 * 前20日均额
  - 独狼日    ：t0 当天全池触发总数 <= 3 个（>=4 标为 herd，记录但不计入正式 OOS 统计）
  - 冷却期    ：单指数 20 个交易日

输出：
  - data/topdown/theme_spring_latest.json（最新扫描快照，含 S-2027-01 命中 + 观察候选）
  - data/topdown/theme_oos_log.jsonl（幂等追加 + 自动回填 +5d/+10d/+20d 实际超额）

用法（仓库根目录）：
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_spring_scanner
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_spring_scanner --date 2026-12-30
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_spring_scanner --stats
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RULE_ID = "S-2027-01"
LOOKBACK_N = 60
LOW_PRICE_TOL = 1.005
DRY_VOL_RATIO = 0.65
MAX_GAP_KP = 20
CONFIRM_RET_PCT = 5.0
CONFIRM_VOL_MULT = 1.3
COOLDOWN_DAYS = 20
SOLO_MAX_COUNT = 3
MIN_HISTORY_BARS = 700


def _resolve_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root:
        return Path(data_root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "data"


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8-sig")
    return open(path, "r", encoding="utf-8-sig")


def _mean(xs: List[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _median(xs: List[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    m = len(s)
    return s[m // 2] if m % 2 else 0.5 * (s[m // 2 - 1] + s[m // 2])


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_theme_panel(
    input_path: Path,
    *,
    min_history_bars: int = MIN_HISTORY_BARS,
) -> Tuple[List[str], List[str], Dict[str, str], Dict[str, List[float]], Dict[str, List[float]], List[float], List[float]]:
    """读取并清洗主题指数日线（支持 kline_cache 目录下的 csi_*.json 或单文件 csv/csv.gz）。"""
    raw: Dict[str, List[Tuple[str, float, float]]] = defaultdict(list)
    names: Dict[str, str] = {}
    if input_path.is_dir():
        for fp in sorted(input_path.glob("csi_*.json")):
            try:
                obj = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            c = str(obj.get("code") or fp.stem[4:]).strip()
            if not c:
                continue
            names[c] = str(obj.get("name") or c).strip()
            for b in obj.get("bars") or []:
                if not isinstance(b, list) or len(b) < 3:
                    continue
                d = str(b[0])[:10]
                try:
                    cl, am = float(b[1]), float(b[2])
                except (TypeError, ValueError):
                    continue
                if cl <= 0 or am <= 0:
                    continue
                try:
                    if datetime.strptime(d, "%Y-%m-%d").weekday() >= 5:
                        continue
                except ValueError:
                    continue
                raw[c].append((d, cl, am))
    else:
        with _open_text(input_path) as f:
            for r in csv.DictReader(f):
                c = str(r.get("code") or "").strip()
                d = str(r.get("date") or "").strip()
                if not c or not d:
                    continue
                try:
                    cl = float(r["close"])
                    am = float(r["amount"])
                except (TypeError, ValueError, KeyError):
                    continue
                if cl <= 0 or am <= 0:
                    continue
                try:
                    if datetime.strptime(d[:10], "%Y-%m-%d").weekday() >= 5:
                        continue
                except ValueError:
                    continue
                names[c] = str(r.get("name") or c).strip()
                raw[c].append((d[:10], cl, am))

    by_code: Dict[str, Dict[str, Tuple[float, float]]] = {}
    for c, rows in raw.items():
        rows.sort()
        clean: List[Tuple[str, float, float]] = []
        for d, cl, am in rows:
            if clean and cl == clean[-1][1] and am == clean[-1][2]:
                continue  # 跳过节假日平推重复行
            clean.append((d, cl, am))
        if len(clean) >= min_history_bars:
            by_code[c] = {d: (cl, am) for d, cl, am in clean}

    if not by_code:
        raise RuntimeError(f"没有符合历史长度>={min_history_bars}的主题指数: {input_path}")

    date_counts: Dict[str, int] = defaultdict(int)
    for m in by_code.values():
        for d in m:
            date_counts[d] += 1
    thresh = int(len(by_code) * 0.95)
    dates = sorted(d for d, cnt in date_counts.items() if cnt >= thresh)
    codes = sorted(c for c, m in by_code.items() if all(d in m for d in dates))
    if not dates or not codes:
        raise RuntimeError("对齐后的共同交易日或有效指数为空")

    cls = {c: [by_code[c][d][0] for d in dates] for c in codes}
    amt = {c: [by_code[c][d][1] for d in dates] for c in codes}
    total_amt = [sum(amt[c][t] for c in codes) for t in range(len(dates))]
    ew = [1.0]
    for t in range(1, len(dates)):
        ew.append(ew[-1] * (1.0 + _mean([cls[c][t] / cls[c][t - 1] - 1.0 for c in codes])))
    return dates, codes, names, cls, amt, ew, total_amt


def _load_oos_log(log_path: Path) -> List[Dict[str, Any]]:
    if not log_path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _save_oos_log(log_path: Path, records: List[Dict[str, Any]]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = log_path.with_name(log_path.name + ".tmp")
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    tmp.write_text((text + "\n") if text else "", encoding="utf-8")
    os.replace(tmp, log_path)


def compute_oos_stats(records: List[Dict[str, Any]], *, only_solo: bool = True, min_date: str = "2027-01-01") -> Dict[str, Any]:
    """按独立交易日（每日等权 1 笔）汇总 OOS 战绩。"""
    by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in records:
        if r.get("rule_id") != RULE_ID:
            continue
        if min_date and str(r.get("date") or "") < min_date:
            continue
        if only_solo and not r.get("is_solo"):
            continue
        by_day[str(r["date"])].append(r)

    out: Dict[str, Any] = {"rule_id": RULE_ID, "min_date": min_date, "only_solo": only_solo, "days_logged": len(by_day)}
    for h in (5, 10, 20):
        key = f"fwd_{h}d_excess_pct"
        day_vals = []
        for d, items in sorted(by_day.items()):
            vs = [float(x[key]) for x in items if x.get(key) is not None]
            if vs:
                day_vals.append(_mean(vs))
        if not day_vals:
            out[f"h{h}"] = {"days": 0, "win_rate_pct": None, "se_pct": None, "mean_pct": None, "median_pct": None}
            continue
        D = len(day_vals)
        w = sum(1 for v in day_vals if v > 0) / D
        se = math.sqrt(w * (1.0 - w) / D)
        out[f"h{h}"] = {
            "days": D,
            "win_rate_pct": round(w * 100, 1),
            "se_pct": round(se * 100, 1),
            "mean_pct": round(_mean(day_vals), 2),
            "median_pct": round(_median(day_vals), 2),
        }
    return out


def scan_date(
    input_path: Path,
    *,
    data_root: Optional[Path] = None,
    target_date: str = "",
    log_path: Optional[Path] = None,
    out_path: Optional[Path] = None,
    backfill_only: bool = False,
    dry_run: bool = False,
    min_history_bars: int = MIN_HISTORY_BARS,
) -> Dict[str, Any]:
    root = _resolve_data_root(data_root)
    log_file = Path(log_path) if log_path else (root / "topdown" / "theme_oos_log.jsonl")
    out_file = Path(out_path) if out_path else (root / "topdown" / "theme_spring_latest.json")

    dates, codes, names, cls, amt, ew, total_amt = load_theme_panel(
        input_path, min_history_bars=min_history_bars
    )
    n = len(dates)
    date_to_idx = {d: i for i, d in enumerate(dates)}

    # 回填已有样本外日志的前向 +5d/+10d/+20d 超额
    records = _load_oos_log(log_file)
    backfilled = 0
    for rec in records:
        c = str(rec.get("code") or "")
        d = str(rec.get("date") or "")
        t = date_to_idx.get(d)
        if t is None or c not in cls:
            continue
        for h in (5, 10, 20):
            key = f"fwd_{h}d_excess_pct"
            if rec.get(key) is None and t + h < n:
                ex = ((cls[c][t + h] / cls[c][t]) - (ew[t + h] / ew[t])) * 100.0
                rec[key] = round(ex, 2)
                backfilled += 1

    if backfill_only:
        if not dry_run:
            _save_oos_log(log_file, records)
        return {"backfilled": backfilled, "log_count": len(records), "oos_stats": compute_oos_stats(records)}

    if target_date:
        if target_date not in date_to_idx:
            raise ValueError(f"目标日期 {target_date} 不在对齐交易日中（最新为 {dates[-1]}）")
        t_idx = date_to_idx[target_date]
    else:
        t_idx = n - 1
    if t_idx < LOOKBACK_N + 1:
        raise ValueError(f"目标日期索引 {t_idx} 历史不足 {LOOKBACK_N + 1} 天")

    t_date = dates[t_idx]
    med_amt120 = _median(total_amt[max(0, t_idx - 120) : t_idx]) if t_idx >= 20 else total_amt[t_idx]
    regime = "缩量市" if total_amt[t_idx] <= med_amt120 else "放量市"

    # 扫描每个指数在 t_idx 的指标与 S-2027-01 触发状态（含 20 日冷却期）
    raw_hits: List[Dict[str, Any]] = []
    watchlist: List[Dict[str, Any]] = []
    for c in codes:
        cl = cls[c]
        am = amt[c]
        dry_flags = [False] * (t_idx + 1)
        ps = [0.0] * (t_idx + 2)
        for i in range(t_idx + 1):
            ps[i + 1] = ps[i] + am[i]
        for i in range(LOOKBACK_N, t_idx + 1):
            if cl[i] <= min(cl[i - LOOKBACK_N + 1 : i + 1]) * LOW_PRICE_TOL:
                aN = (ps[i] - ps[i - LOOKBACK_N]) / LOOKBACK_N
                if aN > 0 and am[i] <= DRY_VOL_RATIO * aN:
                    dry_flags[i] = True

        # 检查过去 20 日内最近一次出清日
        recent_dry_idxs = [i for i in range(max(LOOKBACK_N, t_idx - MAX_GAP_KP), t_idx) if dry_flags[i]]
        # 计算冷却期：前 20 日内是否已触发过同类确认
        in_cooldown = False
        for i in range(max(LOOKBACK_N + 1, t_idx - COOLDOWN_DAYS + 1), t_idx):
            ri = (cl[i] / cl[i - 1] - 1.0) * 100.0
            a20i = (ps[i] - ps[i - 20]) / 20.0
            if ri >= CONFIRM_RET_PCT and a20i > 0 and am[i] >= CONFIRM_VOL_MULT * a20i:
                if any(dry_flags[j] for j in range(max(LOOKBACK_N, i - MAX_GAP_KP), i)):
                    in_cooldown = True
                    break

        ret1 = (cl[t_idx] / cl[t_idx - 1] - 1.0) * 100.0
        a20 = (ps[t_idx] - ps[t_idx - 20]) / 20.0
        vr20 = am[t_idx] / a20 if a20 > 0 else 0.0
        hi120 = max(cl[max(0, t_idx - 119) : t_idx + 1])
        lo60 = min(cl[max(0, t_idx - 59) : t_idx + 1])
        dd120 = (cl[t_idx] / hi120 - 1.0) * 100.0
        above_lo60 = (cl[t_idx] / lo60 - 1.0) * 100.0

        # 客观观察指标：前 20 日最低成交额相对过去 60 日均额比例
        a60 = (ps[t_idx] - ps[t_idx - 60]) / 60.0
        min_vr60 = min(am[i] / a60 for i in range(t_idx - 20, t_idx)) if a60 > 0 else 0.0

        is_spring = (not in_cooldown) and bool(recent_dry_idxs) and ret1 >= CONFIRM_RET_PCT and vr20 >= CONFIRM_VOL_MULT
        if is_spring:
            last_dry_i = recent_dry_idxs[-1]
            raw_hits.append({
                "rule_id": RULE_ID,
                "date": t_date,
                "code": c,
                "name": names.get(c, c),
                "close": round(cl[t_idx], 2),
                "ret1_pct": round(ret1, 2),
                "vol_ratio_20": round(vr20, 2),
                "last_dry_date": dates[last_dry_i],
                "days_since_dry": t_idx - last_dry_i,
                "dd120_pct": round(dd120, 1),
                "above_lo60_pct": round(above_lo60, 1),
                "min_vol_ratio_60": round(min_vr60, 2),
                "market_regime": regime,
                "fwd_5d_excess_pct": None,
                "fwd_10d_excess_pct": None,
                "fwd_20d_excess_pct": None,
            })
        elif ret1 >= 2.5 and vr20 >= 1.5:
            watchlist.append({
                "code": c,
                "name": names.get(c, c),
                "ret1_pct": round(ret1, 2),
                "vol_ratio_20": round(vr20, 2),
                "dd120_pct": round(dd120, 1),
                "above_lo60_pct": round(above_lo60, 1),
                "has_dry_low_60d": bool(recent_dry_idxs),
                "min_vol_ratio_60": round(min_vr60, 2),
                "note": "watch_only",
            })

    hit_count = len(raw_hits)
    is_solo = 0 < hit_count <= SOLO_MAX_COUNT
    for h in raw_hits:
        h["day_hit_count"] = hit_count
        h["is_solo"] = is_solo
        h["day_type"] = "solo" if is_solo else "herd"

    # 幂等追加至 OOS 日志
    existing_keys = {(str(r.get("rule_id")), str(r.get("date")), str(r.get("code"))) for r in records}
    added = 0
    for h in raw_hits:
        key = (h["rule_id"], h["date"], h["code"])
        if key not in existing_keys:
            # 若已有后续日期数据则一并填上
            for fwd in (5, 10, 20):
                if t_idx + fwd < n:
                    ex = ((cls[h["code"]][t_idx + fwd] / cls[h["code"]][t_idx]) - (ew[t_idx + fwd] / ew[t_idx])) * 100.0
                    h[f"fwd_{fwd}d_excess_pct"] = round(ex, 2)
            records.append(h)
            existing_keys.add(key)
            added += 1

    watchlist.sort(key=lambda x: (x["has_dry_low_60d"], x["ret1_pct"], x["vol_ratio_20"]), reverse=True)
    oos_stats = compute_oos_stats(records)
    snapshot = {
        "rule_id": RULE_ID,
        "date": t_date,
        "universe_count": len(codes),
        "market_regime": regime,
        "spring_hit_count": hit_count,
        "is_solo": is_solo,
        "spring_hits": raw_hits,
        "watchlist": watchlist[:20],
        "log_added": added,
        "log_backfilled": backfilled,
        "oos_stats_2027": oos_stats,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    if not dry_run:
        _save_oos_log(log_file, records)
        _write_json_atomic(out_file, snapshot)
    return snapshot


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="第一层主题指数 S-2027-01 扫盘与样本外记账")
    ap.add_argument("--input", default="", help="主题指数日线路径（默认 data/raw/theme_index_daily.csv.gz）")
    ap.add_argument("--date", default="", help="扫描指定日期 YYYY-MM-DD（默认最新对齐交易日）")
    ap.add_argument("--log", default="", help="OOS 日志路径（默认 data/topdown/theme_oos_log.jsonl）")
    ap.add_argument("--out", default="", help="最新快照路径（默认 data/topdown/theme_spring_latest.json）")
    ap.add_argument("--backfill-only", action="store_true", help="仅回填历史日志的前向收益")
    ap.add_argument("--stats", action="store_true", help="仅打印当前 2027 样本外战绩")
    ap.add_argument("--dry-run", action="store_true", help="不写盘")
    args = ap.parse_args(argv)

    root = _resolve_data_root()
    if args.stats:
        log_file = Path(args.log) if args.log else (root / "topdown" / "theme_oos_log.jsonl")
        print(json.dumps(compute_oos_stats(_load_oos_log(log_file)), ensure_ascii=False, indent=2))
        return 0

    default_cache = root / "topdown" / "kline_cache"
    if args.input:
        inp = Path(args.input)
    elif list(default_cache.glob("csi_*.json")):
        inp = default_cache
    else:
        inp = root / "raw" / "theme_index_daily.csv.gz"
    res = scan_date(
        inp,
        data_root=root,
        target_date=args.date,
        log_path=Path(args.log) if args.log else None,
        out_path=Path(args.out) if args.out else None,
        backfill_only=args.backfill_only,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
