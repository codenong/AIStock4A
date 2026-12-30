"""通过 AkShare 拉取申万宏源研究所官方 124 个申万二级行业日 K（免费无 Token）。

特点：
  1. 直连申万官网（ak.index_hist_sw），不走东财 push2his，彻底绕开东财风控/熔断。
  2. 独立落盘 data/raw/sw2_klines_official.json（同源整段，避免与东财 BK 点位混拼造成量纲断层）。
  3. 每次请求之间随机等待 0.5~1.0s（可调），支持断点续拉与原子写盘。
  4. 本地 pt01xxxxxx 代码直接映射为官方 801xxx（如 pt01801015 -> 801015）。

用法（仓库根目录）：
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw2_klines_akshare
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw2_klines_akshare --start 2022-10-01
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw2_klines_akshare --only pt01801104,pt01801103
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw2_klines_akshare --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def _resolve_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root:
        return Path(data_root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "data"


def pt_to_sw_code(pt_code: str) -> str:
    """pt01801015 -> 801015。"""
    s = str(pt_code or "").strip().lower()
    if re.match(r"^pt01\d{6}$", s):
        return s[4:]
    if re.match(r"^\d{6}$", s):
        return s
    raise ValueError(f"无法映射的申万二级代码: {pt_code}")


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if f != f else f  # 过滤 NaN
    except (TypeError, ValueError):
        return None


def _normalize_date(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    s = s.split(" ")[0].split("T")[0].replace("/", "-")
    if re.match(r"^\d{8}$", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _pick_col(cols: List[str], candidates: Tuple[str, ...]) -> Optional[str]:
    for cand in candidates:
        if cand in cols:
            return cand
    for cand in candidates:
        for c in cols:
            if cand in str(c):
                return c
    return None


def normalize_sw_df(df: Any, start_date: str = "") -> List[Dict[str, Any]]:
    """把 ak.index_hist_sw 返回的 DataFrame 归一化为升序日 K 节点列表。"""
    if df is None or getattr(df, "empty", True):
        return []
    cols = [str(c) for c in list(df.columns)]
    c_date = _pick_col(cols, ("日期", "date", "时间"))
    c_open = _pick_col(cols, ("开盘", "open"))
    c_high = _pick_col(cols, ("最高", "high"))
    c_low = _pick_col(cols, ("最低", "low"))
    c_close = _pick_col(cols, ("收盘", "close"))
    c_vol = _pick_col(cols, ("成交量", "volume", "vol"))
    c_amt = _pick_col(cols, ("成交额", "amount", "成交金额"))
    if not (c_date and c_close):
        raise ValueError(f"申万日 K 列名异常: {cols}")

    out: List[Dict[str, Any]] = []
    for _, row in df.iterrows():
        dt = _normalize_date(row[c_date])
        if not dt or (start_date and dt < start_date):
            continue
        close = _to_float(row[c_close])
        if close is None or close <= 0:
            continue
        op = _to_float(row[c_open]) if c_open else close
        hi = _to_float(row[c_high]) if c_high else close
        lo = _to_float(row[c_low]) if c_low else close
        vol = _to_float(row[c_vol]) if c_vol else 0.0
        amt = _to_float(row[c_amt]) if c_amt else 0.0
        out.append({
            "date": dt,
            "open": op if op is not None else close,
            "high": hi if hi is not None else close,
            "low": lo if lo is not None else close,
            "close": close,
            "volume": vol if vol is not None else 0.0,
            "amount": amt if amt is not None else 0.0,
        })
    out.sort(key=lambda x: x["date"])
    # 按日期去重保留最后一条
    dedup: Dict[str, Dict[str, Any]] = {}
    for b in out:
        dedup[b["date"]] = b
    return [dedup[k] for k in sorted(dedup)]


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def load_sw2_targets(data_root: Path, only: Optional[List[str]] = None) -> List[Tuple[str, str, str]]:
    """返回 [(pt_code, sw_code, name), ...]。优先读 data_root/raw/sectors_meta.json，缺失回退仓内种子。"""
    meta_path = data_root / "raw" / "sectors_meta.json"
    if not meta_path.exists():
        meta_path = Path(__file__).resolve().parents[1] / "data" / "raw" / "sectors_meta.json"
    meta = _read_json(meta_path, {})
    only_set = {x.strip().lower() for x in only if x.strip()} if only else None
    targets: List[Tuple[str, str, str]] = []
    for pt_code in sorted(meta.keys()):
        sw_code = pt_to_sw_code(pt_code)
        if only_set and pt_code.lower() not in only_set and sw_code not in only_set:
            continue
        name = str((meta.get(pt_code) or {}).get("name") or sw_code)
        targets.append((pt_code, sw_code, name))
    return targets


def _default_fetcher(sw_code: str) -> Any:
    import akshare as ak  # type: ignore

    return ak.index_hist_sw(symbol=sw_code, period="day")


def fetch_all_sw2_klines(
    data_root: Optional[Path] = None,
    *,
    out_path: Optional[Path] = None,
    start_date: str = "2022-10-01",
    only: Optional[List[str]] = None,
    gap_min: float = 0.5,
    gap_max: float = 1.0,
    retries: int = 2,
    resume_date: str = "",
    dry_run: bool = False,
    fetcher: Optional[Callable[[str], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    root = _resolve_data_root(data_root)
    target_file = Path(out_path) if out_path else (root / "raw" / "sw2_klines_official.json")
    targets = load_sw2_targets(root, only=only)
    if dry_run:
        print(f"[DRY-RUN] 目标 {len(targets)} 个申万二级 -> {target_file} (start>={start_date}, gap={gap_min}~{gap_max}s)")
        for pt, sw, nm in targets[:10]:
            print(f"  {pt} -> {sw} ({nm})")
        return {"total": len(targets), "ok": 0, "skipped": 0, "failed": []}

    existing = _read_json(target_file, {})
    existing_map: Dict[str, Any] = dict(existing.get("map") or {}) if isinstance(existing, dict) else {}
    fetch_fn = fetcher or _default_fetcher

    ok = 0
    skipped = 0
    failed: List[Dict[str, str]] = []
    latest_date = ""
    t0 = time.time()

    for idx, (pt_code, sw_code, name) in enumerate(targets, 1):
        old_entry = existing_map.get(pt_code) or {}
        old_nodes = old_entry.get("nodes") or []
        if resume_date and old_nodes and str(old_nodes[-1].get("date", "")) >= resume_date:
            skipped += 1
            print(f"[{idx:3d}/{len(targets)}] {pt_code}({name}) 已更新至 {old_nodes[-1]['date']}，跳过", flush=True)
            latest_date = max(latest_date, str(old_nodes[-1]["date"]))
            continue

        last_err = ""
        bars: List[Dict[str, Any]] = []
        for attempt in range(retries + 1):
            try:
                df = fetch_fn(sw_code)
                bars = normalize_sw_df(df, start_date=start_date)
                if not bars:
                    raise RuntimeError("返回空序列")
                last_err = ""
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
                if attempt < retries:
                    wait = (attempt + 1) * 2.0 + random.uniform(0.0, 0.8)
                    print(f"  [重试 {attempt + 1}/{retries}] {sw_code}({name}) 失败({last_err})，{wait:.1f}s 后重试", file=sys.stderr, flush=True)
                    sleep_fn(wait)

        if last_err or not bars:
            failed.append({"pt_code": pt_code, "sw_code": sw_code, "name": name, "error": last_err})
            print(f"[{idx:3d}/{len(targets)}] [FAIL] {pt_code}<-{sw_code}({name}): {last_err}", file=sys.stderr, flush=True)
        else:
            existing_map[pt_code] = {
                "sw_code": sw_code,
                "name": name,
                "nodes": bars,
            }
            ok += 1
            latest_date = max(latest_date, bars[-1]["date"])
            print(
                f"[{idx:3d}/{len(targets)}] [OK] {pt_code}<-{sw_code}({name}): {len(bars)} 根 ({bars[0]['date']}~{bars[-1]['date']})",
                flush=True,
            )
            # 每 20 个及最后一个原子落盘，支持中断续拉
            if ok % 20 == 0 or idx == len(targets):
                _write_json_atomic(target_file, {
                    "source": "akshare:index_hist_sw (申万宏源研究所官方)",
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "asof": latest_date,
                    "count": len(existing_map),
                    "map": existing_map,
                })

        if idx < len(targets):
            sleep_fn(random.uniform(gap_min, gap_max))

    # 最终落盘（即使部分失败也保存成功项）
    _write_json_atomic(target_file, {
        "source": "akshare:index_hist_sw (申万宏源研究所官方)",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "asof": latest_date,
        "count": len(existing_map),
        "map": existing_map,
    })

    elapsed = time.time() - t0
    print(f"完成：成功 {ok} · 跳过 {skipped} · 失败 {len(failed)} · 最新日 {latest_date} · 耗时 {elapsed:.1f}s -> {target_file}", flush=True)
    return {
        "total": len(targets),
        "ok": ok,
        "skipped": skipped,
        "failed": failed,
        "asof": latest_date,
        "output": str(target_file),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="经 AkShare 拉取 124 个申万二级官方日 K")
    ap.add_argument("--start", default="2022-10-01", help="起始日期 YYYY-MM-DD（默认 2022-10-01）")
    ap.add_argument("--out", default="", help="输出路径（默认 data/raw/sw2_klines_official.json）")
    ap.add_argument("--only", default="", help="只拉指定代码，逗号分隔（如 pt01801104,801103）")
    ap.add_argument("--gap-min", type=float, default=0.5, help="最小请求间隔秒（默认 0.5）")
    ap.add_argument("--gap-max", type=float, default=1.0, help="最大请求间隔秒（默认 1.0）")
    ap.add_argument("--retries", type=int, default=2, help="单个板块失败重试次数（默认 2）")
    ap.add_argument("--resume-date", default="", help="断点续拉：末日期>=此值的跳过（如 2026-12-30）")
    ap.add_argument("--dry-run", action="store_true", help="只打印映射清单，不发网络请求")
    args = ap.parse_args(argv)

    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    out_path = Path(args.out) if args.out else None
    res = fetch_all_sw2_klines(
        out_path=out_path,
        start_date=args.start,
        only=only,
        gap_min=args.gap_min,
        gap_max=args.gap_max,
        retries=args.retries,
        resume_date=args.resume_date,
        dry_run=args.dry_run,
    )
    return 1 if res.get("failed") and res.get("ok", 0) == 0 and not args.dry_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
