"""中证主题/行业指数（~275 个）每日增量更新脚本（单指数单文件，存入 topdown/kline_cache/）。

存储位置（与个股 sh*/sz* 文件互不冲突）：
  data/topdown/kline_cache/csi_<code>.json
  格式：{"code": "399994", "name": "信息安全", "source": "csindex", "bars": [["2023-01-03", close, amount], ...]}

特点：
  1. 只写有新增或修正的单个指数 JSON，绝不重写全量历史大文件。
  2. 支持一键从已有 theme_index_daily.csv.gz 拆分为单指数缓存（--migrate-from）。
  3. 直连中证官网公开 JSON 接口（csindex.com.cn），免费无 Token、不走东财风控。

用法（仓库根目录）：
  # 1) 一次性把现有 csv.gz 拆分进 backend/data/topdown/kline_cache/csi_*.json
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily --migrate-from data/raw/theme_index_daily.csv.gz

  # 2) 日常增量更新（先单只验证再跑全量）
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily --only 399994
  PYTHONPATH=backend .venv/bin/python -m jobs.update_theme_index_daily
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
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
CACHE_PREFIX = "csi_"


def _resolve_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root:
        return Path(data_root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "data"


def cache_dir(data_root: Path) -> Path:
    return data_root / "topdown" / "kline_cache"


def index_cache_path(data_root: Path, code: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(code).strip())
    return cache_dir(data_root) / f"{CACHE_PREFIX}{safe}.json"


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


def _read_index_cache(path: Path) -> Dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def parse_csi_perf_payload(payload: Dict[str, Any]) -> List[List[Any]]:
    """解析中证官网 index-perf 返回 JSON 为 [[date, close, amount], ...]。"""
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    out: List[List[Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        dt = _fmt_date_dash(row.get("tradeDate") or row.get("date"))
        close = _to_float(row.get("close"))
        amt = _to_float(row.get("tradingValue"))
        if amt is None:
            amt = _to_float(row.get("amount"))
        if not dt or close is None or close <= 0 or amt is None or amt <= 0:
            continue
        out.append([dt, round(close, 2), round(amt, 2)])
    out.sort(key=lambda b: b[0])
    return out


def _merge_bars(old_bars: List[List[Any]], new_bars: List[List[Any]]) -> Tuple[List[List[Any]], int, int]:
    """按日期合并，返回 (merged_bars, added_count, updated_count)。"""
    by_d: Dict[str, List[Any]] = {}
    for b in old_bars:
        if isinstance(b, list) and len(b) >= 3:
            by_d[str(b[0])] = [str(b[0]), float(b[1]), float(b[2])]
    added = 0
    updated = 0
    for b in new_bars:
        d = str(b[0])
        val = [d, float(b[1]), float(b[2])]
        if d in by_d:
            if by_d[d][1] != val[1] or by_d[d][2] != val[2]:
                by_d[d] = val
                updated += 1
        else:
            by_d[d] = val
            added += 1
    merged = [by_d[k] for k in sorted(by_d.keys())]
    return merged, added, updated


def migrate_from_csv(src_path: Path, *, data_root: Optional[Path] = None) -> Dict[str, Any]:
    """一次性把 theme_index_daily.csv(.gz) 拆分为 kline_cache/csi_<code>.json。"""
    root = _resolve_data_root(data_root)
    if not src_path.exists():
        raise FileNotFoundError(f"未找到迁移源文件: {src_path}")
    opener = gzip.open if str(src_path).endswith(".gz") else open
    grouped: Dict[str, List[List[Any]]] = defaultdict(list)
    names: Dict[str, str] = {}
    with opener(src_path, "rt", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            c = str(r.get("code") or "").strip()
            d = _fmt_date_dash(r.get("date"))
            cl = _to_float(r.get("close"))
            am = _to_float(r.get("amount"))
            if not c or not d or cl is None or am is None or cl <= 0 or am <= 0:
                continue
            names[c] = str(r.get("name") or c).strip()
            grouped[c].append([d, round(cl, 2), round(am, 2)])

    written = 0
    added_total = 0
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for c, new_bars in sorted(grouped.items()):
        p = index_cache_path(root, c)
        old = _read_index_cache(p)
        merged, added, updated = _merge_bars(old.get("bars") or [], new_bars)
        if added or updated or not p.exists():
            _write_json_atomic(p, {
                "code": c,
                "name": names.get(c, c),
                "source": "csindex",
                "updated_at": now_s,
                "bars": merged,
            })
            written += 1
            added_total += added
    print(f"迁移完成：拆分/更新 {written} 个文件（共 {len(grouped)} 个指数，新增 {added_total} 行）-> {cache_dir(root)}", flush=True)
    return {"indices": len(grouped), "files_written": written, "added_rows": added_total, "cache_dir": str(cache_dir(root))}


def _load_targets(root: Path, list_path: Optional[Path] = None) -> List[Tuple[str, str]]:
    out: Dict[str, str] = {}
    lf = Path(list_path) if list_path else (root / "raw" / "theme_index_list.csv")
    if lf.exists():
        with open(lf, "r", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                c = str(r.get("指数代码") or r.get("code") or "").strip()
                nm = str(r.get("指数简称") or r.get("name") or c).strip()
                if c:
                    out[c] = nm
    cdir = cache_dir(root)
    if cdir.exists():
        for p in sorted(cdir.glob(f"{CACHE_PREFIX}*.json")):
            d = _read_index_cache(p)
            c = str(d.get("code") or p.stem[len(CACHE_PREFIX):]).strip()
            nm = str(d.get("name") or c).strip()
            if c:
                out.setdefault(c, nm)
    return [(c, out[c]) for c in sorted(out.keys())]


_CSI_SESSION: Any = None


def _get_csi_session() -> Any:
    global _CSI_SESSION
    if _CSI_SESSION is None:
        import requests  # type: ignore

        s = requests.Session()
        s.headers.update({
            **CSI_HEADERS,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        _CSI_SESSION = s
    return _CSI_SESSION


def _default_fetcher(code: str, start_dash: str, end_dash: str) -> Dict[str, Any]:
    params = {
        "indexCode": code,
        "startDate": _fmt_date_compact(start_dash),
        "endDate": _fmt_date_compact(end_dash),
    }
    resp = _get_csi_session().get(CSI_PERF_URL, params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()


def update_theme_indices(
    data_root: Optional[Path] = None,
    *,
    list_path: Optional[Path] = None,
    default_start: str = "2023-01-01",
    end_date: str = "",
    overlap_days: int = 3,
    only: Optional[List[str]] = None,
    gap_min: float = 10.0,
    gap_max: float = 12.0,
    retries: int = 1,
    max_consec_ban: int = 3,
    resume_date: str = "auto",
    dry_run: bool = False,
    fetcher: Optional[Callable[[str, str, str], Dict[str, Any]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    root = _resolve_data_root(data_root)
    end_dash = _fmt_date_dash(end_date) if end_date else datetime.now().strftime("%Y-%m-%d")
    targets = _load_targets(root, list_path=list_path)
    if only:
        only_set = {x.strip() for x in only if x.strip()}
        targets = [(c, nm) for c, nm in targets if c in only_set or nm in only_set]

    # resume_date="auto"：若缓存里已有>=20个指数共享最新日期，则默认跳过已到该日期的指数（断点续拉）
    effective_resume = resume_date.strip()
    if effective_resume == "auto":
        last_dates: Dict[str, int] = defaultdict(int)
        for c, _ in targets:
            ob = (_read_index_cache(index_cache_path(root, c)).get("bars") or [])
            if ob:
                last_dates[str(ob[-1][0])] += 1
        if last_dates:
            newest = max(last_dates.keys())
            effective_resume = newest if (last_dates[newest] >= 20 and len(last_dates) > 1) else ""
        else:
            effective_resume = ""

    if dry_run:
        print(f"[DRY-RUN] 目标 {len(targets)} 个主题指数 -> {cache_dir(root)}/{CACHE_PREFIX}*.json (end={end_dash})")
        for c, nm in targets[:10]:
            old = _read_index_cache(index_cache_path(root, c))
            bars = old.get("bars") or []
            print(f"  {c} ({nm}) bars={len(bars)} last={bars[-1][0] if bars else 'NONE'}")
        return {"total": len(targets), "ok": 0, "files_written": 0, "added_rows": 0, "failed": []}

    fetch_fn = fetcher or _default_fetcher
    ok = 0
    skipped = 0
    consec_ban = 0
    aborted = False
    files_written = 0
    added_rows = 0
    updated_rows = 0
    failed: List[Dict[str, str]] = []
    latest_date = ""
    t0 = time.time()

    for idx, (code, name) in enumerate(targets, 1):
        p = index_cache_path(root, code)
        old = _read_index_cache(p)
        old_bars = old.get("bars") or []
        prev_last = str(old_bars[-1][0]) if old_bars else ""
        if effective_resume and prev_last >= effective_resume:
            skipped += 1
            continue
        if prev_last:
            try:
                start_dash = (datetime.strptime(prev_last, "%Y-%m-%d") - timedelta(days=overlap_days)).strftime("%Y-%m-%d")
            except ValueError:
                start_dash = default_start
        else:
            start_dash = default_start
        if start_dash > end_dash:
            start_dash = end_dash

        last_err = ""
        parsed: List[List[Any]] = []
        for attempt in range(retries + 1):
            try:
                parsed = parse_csi_perf_payload(fetch_fn(code, start_dash, end_dash))
                last_err = ""
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
                if "403" in last_err:
                    break  # 403 立即退出单只重试，避免连续撞墙
                if attempt < retries:
                    sleep_fn((attempt + 1) * 2.0 + random.uniform(0.0, 0.8))

        if last_err:
            failed.append({"code": code, "name": name, "error": last_err})
            print(f"[{idx:3d}/{len(targets)}] [FAIL] {code}({name}): {last_err}", file=sys.stderr, flush=True)
            if "403" in last_err or "429" in last_err:
                consec_ban += 1
                if consec_ban >= max_consec_ban:
                    aborted = True
                    print(
                        f"[STOP] 连续 {consec_ban} 次触发 403/429 风控，立即停手避免延长封禁；冷却后再用 --resume-date 续拉。",
                        file=sys.stderr,
                        flush=True,
                    )
                    break
            else:
                consec_ban = 0
        else:
            consec_ban = 0
            ok += 1
            merged, added, updated = _merge_bars(old_bars, parsed)
            if merged:
                latest_date = max(latest_date, str(merged[-1][0]))
            if added or updated or not p.exists():
                _write_json_atomic(p, {
                    "code": code,
                    "name": name or str(old.get("name") or code),
                    "source": "csindex",
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "bars": merged,
                })
                files_written += 1
                added_rows += added
                updated_rows += updated
            if idx % 50 == 0 or idx == len(targets):
                print(
                    f"[{idx:3d}/{len(targets)}] 进度: 成功 {ok} · 写入 {files_written} 文件 · 新增 {added_rows} 行 · 修正 {updated_rows} 行 · 失败 {len(failed)}",
                    flush=True,
                )

        if idx < len(targets):
            sleep_fn(random.uniform(gap_min, gap_max))

    elapsed = time.time() - t0
    print(
        f"完成：成功 {ok}/{len(targets)} · 写入 {files_written} 文件 · 新增 {added_rows} 行 · "
        f"修正 {updated_rows} 行 · 失败 {len(failed)} · 最新日 {latest_date} · 耗时 {elapsed:.1f}s -> {cache_dir(root)}",
        flush=True,
    )
    return {
        "total": len(targets),
        "ok": ok,
        "files_written": files_written,
        "added_rows": added_rows,
        "updated_rows": updated_rows,
        "failed": failed,
        "latest_date": latest_date,
        "cache_dir": str(cache_dir(root)),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="增量更新中证主题/行业指数日线到 topdown/kline_cache/csi_*.json")
    ap.add_argument("--migrate-from", default="", help="一次性把已有 theme_index_daily.csv(.gz) 拆分为 csi_*.json")
    ap.add_argument("--list", dest="list_path", default="", help="清单路径（默认 data/raw/theme_index_list.csv）")
    ap.add_argument("--start", default="2023-01-01", help="新指数默认起始日期")
    ap.add_argument("--end", default="", help="结束日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--only", default="", help="只更新指定代码或名称，逗号分隔")
    ap.add_argument("--gap-min", type=float, default=10.0, help="最小请求间隔秒（默认 10.0）")
    ap.add_argument("--gap-max", type=float, default=12.0, help="最大请求间隔秒（默认 12.0）")
    ap.add_argument("--retries", type=int, default=1, help="单指数失败重试次数（默认 1）")
    ap.add_argument("--max-consec-ban", type=int, default=3, help="连续 403/429 熔断阈值（默认 3）")
    ap.add_argument("--resume-date", default="auto", help="断点续拉日期（默认 auto 自动跳过已到最新日的批次；传空字符串禁用）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印待更新清单")
    args = ap.parse_args(argv)

    if args.migrate_from:
        migrate_from_csv(Path(args.migrate_from))
        return 0

    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    res = update_theme_indices(
        list_path=Path(args.list_path) if args.list_path else None,
        default_start=args.start,
        end_date=args.end,
        only=only,
        gap_min=args.gap_min,
        gap_max=args.gap_max,
        retries=args.retries,
        max_consec_ban=args.max_consec_ban,
        resume_date=args.resume_date,
        dry_run=args.dry_run,
    )
    return 1 if res.get("failed") and res.get("ok", 0) == 0 and not args.dry_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
