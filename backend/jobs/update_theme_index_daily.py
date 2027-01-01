"""中证主题/行业指数（~275 个）每日自动增量更新脚本。

数据来源：中证指数公司官网公开 JSON 接口（免费、无 Token、不走东财风控）：
  https://www.csindex.com.cn/csindex-home/perf/index-perf

读写文件：
  - 清单：data/raw/theme_index_list.csv（缺失时从现有 theme_index_daily.csv.gz 自动提取 code+name）
  - 日线：data/raw/theme_index_daily.csv.gz（字段：code,name,date,close,amount，amount 单位：亿元）

特点：
  1. 增量拉取：每个指数仅请求 [末日期 - 3 天, 今天] 的窗口，日常更新 ~1 分钟完成。
  2. 幂等合并：保留历史全部行，按 (code, date) 去重覆盖最新值，原子写回 .csv.gz。
  3. 温和节流：每次请求随机等待 0.15~0.35s，单指数失败自动重试 2 次。

用法（仓库根目录）：
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily --only 399994,931247
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily --dry-run
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CSI_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CSI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.csindex.com.cn/",
}


def _resolve_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root:
        return Path(data_root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "data"


def _fmt_date_dash(raw: Any) -> str:
    s = str(raw or "").strip().split(" ")[0].split("T")[0].replace("/", "-")
    if re.match(r"^\d{8}$", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}$", s) else ""


def _fmt_date_compact(dash_date: str) -> str:
    return dash_date.replace("-", "")[:8]


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def parse_csi_perf_payload(payload: Dict[str, Any], code: str, name: str) -> List[Dict[str, str]]:
    """解析中证官网 index-perf 返回 JSON 为 [{code,name,date,close,amount}, ...]。"""
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    out: List[Dict[str, str]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        dt = _fmt_date_dash(row.get("tradeDate") or row.get("date"))
        close = _to_float(row.get("close"))
        amt = _to_float(row.get("tradingValue"))
        if amt is None:
            amt = _to_float(row.get("amount"))
        if not dt or close is None or close <= 0:
            continue
        if amt is None or amt <= 0:
            continue
        out.append({
            "code": code,
            "name": name,
            "date": dt,
            "close": f"{close:.2f}",
            "amount": f"{amt:.2f}",
        })
    return out


def _load_daily_gz(path: Path) -> Dict[Tuple[str, str], Dict[str, str]]:
    rows: Dict[Tuple[str, str], Dict[str, str]] = {}
    if not path.exists():
        return rows
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            c = str(r.get("code") or "").strip()
            d = _fmt_date_dash(r.get("date"))
            if not c or not d:
                continue
            rows[(c, d)] = {
                "code": c,
                "name": str(r.get("name") or c).strip(),
                "date": d,
                "close": str(r.get("close") or "").strip(),
                "amount": str(r.get("amount") or "").strip(),
            }
    return rows


def _save_daily_gz_atomic(path: Path, rows: Dict[Tuple[str, str], Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    ordered = [rows[k] for k in sorted(rows.keys())]
    if str(path).endswith(".gz"):
        with gzip.open(tmp, "wt", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "name", "date", "close", "amount"])
            w.writeheader()
            w.writerows(ordered)
    else:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "name", "date", "close", "amount"])
            w.writeheader()
            w.writerows(ordered)
    os.replace(tmp, path)


def _load_index_list(list_path: Path, existing: Dict[Tuple[str, str], Dict[str, str]]) -> List[Tuple[str, str]]:
    out: Dict[str, str] = {}
    if list_path.exists():
        with open(list_path, "r", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                c = str(r.get("指数代码") or r.get("code") or "").strip()
                nm = str(r.get("指数简称") or r.get("name") or c).strip()
                if c:
                    out[c] = nm
    if not out:
        for (c, _), r in existing.items():
            out.setdefault(c, r.get("name") or c)
    return [(c, out[c]) for c in sorted(out.keys())]


def _default_fetcher(code: str, start_dash: str, end_dash: str) -> Dict[str, Any]:
    import requests  # type: ignore

    params = {
        "indexCode": code,
        "startDate": _fmt_date_compact(start_dash),
        "endDate": _fmt_date_compact(end_dash),
    }
    resp = requests.get(CSI_PERF_URL, params=params, headers=CSI_HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.json()


def update_theme_indices(
    data_root: Optional[Path] = None,
    *,
    daily_path: Optional[Path] = None,
    list_path: Optional[Path] = None,
    default_start: str = "2023-01-01",
    end_date: str = "",
    overlap_days: int = 3,
    only: Optional[List[str]] = None,
    gap_min: float = 0.15,
    gap_max: float = 0.35,
    retries: int = 2,
    dry_run: bool = False,
    fetcher: Optional[Callable[[str, str, str], Dict[str, Any]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    root = _resolve_data_root(data_root)
    daily_file = Path(daily_path) if daily_path else (root / "raw" / "theme_index_daily.csv.gz")
    list_file = Path(list_path) if list_path else (root / "raw" / "theme_index_list.csv")
    end_dash = _fmt_date_dash(end_date) if end_date else datetime.now().strftime("%Y-%m-%d")

    existing = _load_daily_gz(daily_file)
    targets = _load_index_list(list_file, existing)
    if only:
        only_set = {x.strip() for x in only if x.strip()}
        targets = [(c, nm) for c, nm in targets if c in only_set or nm in only_set]

    # 计算每个指数当前末日期
    last_by_code: Dict[str, str] = {}
    for (c, d) in existing.keys():
        if c not in last_by_code or d > last_by_code[c]:
            last_by_code[c] = d

    if dry_run:
        print(f"[DRY-RUN] 目标 {len(targets)} 个主题指数 -> {daily_file} (end={end_dash}, existing_rows={len(existing)})")
        for c, nm in targets[:10]:
            print(f"  {c} ({nm}) last={last_by_code.get(c, 'NONE')}")
        return {"total": len(targets), "ok": 0, "added_rows": 0, "failed": []}

    fetch_fn = fetcher or _default_fetcher
    ok = 0
    added_rows = 0
    updated_rows = 0
    failed: List[Dict[str, str]] = []
    t0 = time.time()

    for idx, (code, name) in enumerate(targets, 1):
        prev_last = last_by_code.get(code, "")
        if prev_last:
            try:
                start_dt = datetime.strptime(prev_last, "%Y-%m-%d") - timedelta(days=overlap_days)
                start_dash = start_dt.strftime("%Y-%m-%d")
            except ValueError:
                start_dash = default_start
        else:
            start_dash = default_start

        if start_dash > end_dash:
            start_dash = end_dash

        last_err = ""
        parsed: List[Dict[str, str]] = []
        for attempt in range(retries + 1):
            try:
                payload = fetch_fn(code, start_dash, end_dash)
                parsed = parse_csi_perf_payload(payload, code, name)
                last_err = ""
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
                if attempt < retries:
                    sleep_fn((attempt + 1) * 1.5 + random.uniform(0.0, 0.5))

        if last_err:
            failed.append({"code": code, "name": name, "error": last_err})
            print(f"[{idx:3d}/{len(targets)}] [FAIL] {code}({name}): {last_err}", file=sys.stderr, flush=True)
        else:
            ok += 1
            for row in parsed:
                key = (row["code"], row["date"])
                if key in existing:
                    if existing[key]["close"] != row["close"] or existing[key]["amount"] != row["amount"]:
                        existing[key] = row
                        updated_rows += 1
                else:
                    existing[key] = row
                    added_rows += 1
            if idx % 50 == 0 or idx == len(targets):
                print(
                    f"[{idx:3d}/{len(targets)}] 进度: 成功 {ok} · 新增 {added_rows} 行 · 修正 {updated_rows} 行 · 失败 {len(failed)}",
                    flush=True,
                )

        if idx < len(targets):
            sleep_fn(random.uniform(gap_min, gap_max))

    if ok > 0:
        _save_daily_gz_atomic(daily_file, existing)

    latest_overall = max((d for (_, d) in existing.keys()), default="")
    elapsed = time.time() - t0
    print(
        f"完成：成功 {ok}/{len(targets)} · 新增 {added_rows} 行 · 修正 {updated_rows} 行 · "
        f"失败 {len(failed)} · 最新日 {latest_overall} · 耗时 {elapsed:.1f}s -> {daily_file}",
        flush=True,
    )
    return {
        "total": len(targets),
        "ok": ok,
        "added_rows": added_rows,
        "updated_rows": updated_rows,
        "failed": failed,
        "latest_date": latest_overall,
        "total_rows": len(existing),
        "output": str(daily_file),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="增量更新中证主题/行业指数日线 (theme_index_daily.csv.gz)")
    ap.add_argument("--daily", default="", help="日线文件路径（默认 data/raw/theme_index_daily.csv.gz）")
    ap.add_argument("--list", dest="list_path", default="", help="清单路径（默认 data/raw/theme_index_list.csv）")
    ap.add_argument("--start", default="2023-01-01", help="新指数默认起始日期")
    ap.add_argument("--end", default="", help="结束日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--only", default="", help="只更新指定代码或名称，逗号分隔")
    ap.add_argument("--gap-min", type=float, default=0.15, help="最小请求间隔秒")
    ap.add_argument("--gap-max", type=float, default=0.35, help="最大请求间隔秒")
    ap.add_argument("--retries", type=int, default=2, help="单指数失败重试次数")
    ap.add_argument("--dry-run", action="store_true", help="仅打印待更新清单")
    args = ap.parse_args(argv)

    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    res = update_theme_indices(
        daily_path=Path(args.daily) if args.daily else None,
        list_path=Path(args.list_path) if args.list_path else None,
        default_start=args.start,
        end_date=args.end,
        only=only,
        gap_min=args.gap_min,
        gap_max=args.gap_max,
        retries=args.retries,
        dry_run=args.dry_run,
    )
    return 1 if res.get("failed") and res.get("ok", 0) == 0 and not args.dry_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
