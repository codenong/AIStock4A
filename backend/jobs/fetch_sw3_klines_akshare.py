"""通过 AkShare 拉取申万宏源研究所官方申万三级行业日 K（免费无 Token）。

特点：
  1. 通过 ak.sw_index_third_info() 获取全量申万三级指数清单（约 346 个），
     再用 ak.index_hist_sw(symbol=..., period="day") 直连申万官网。
  2. 独立落盘 data/raw/sw3_klines_official.json（同源整段，不与东财 BK 混拼）。
  3. 每次请求之间随机等待 0.5~1.0s，每 25 个原子落盘，支持断点续拉与按名称过滤。
  4. 自动静默 www.swsresearch.com 的 urllib3 InsecureRequestWarning。

用法（仓库根目录）：
  # 只拉计算机/软件/安全等关键词（几秒完成）
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw3_klines_akshare --filter-name 安全,软件,IT,计算机 --start 2023-01-01
  # 全量拉取约 346 个申万三级（约 4~5 分钟）
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw3_klines_akshare --start 2023-01-01
  # 断点续拉
  PYTHONPATH=backend .venv/bin/python -m jobs.fetch_sw3_klines_akshare --start 2023-01-01 --resume-date 2026-12-30
"""
from __future__ import annotations

import argparse
import random
import re
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from jobs.fetch_sw2_klines_akshare import (
    _pick_col,
    _read_json,
    _resolve_data_root,
    _write_json_atomic,
    normalize_sw_df,
)


def _silence_insecure_warning() -> None:
    try:
        import urllib3  # type: ignore

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass
    warnings.filterwarnings("ignore", message="Unverified HTTPS request")


def _clean_sw_code(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    s = s.split(".")[0]  # 如 851042.SI -> 851042
    m = re.search(r"(\d{6})", s)
    return m.group(1) if m else ""


def parse_sw3_info_df(df: Any) -> List[Dict[str, str]]:
    """解析 ak.sw_index_third_info() 返回的 DataFrame 为 [{code, name, sw2, sw1}, ...]。"""
    if df is None or getattr(df, "empty", True):
        return []
    cols = [str(c) for c in list(df.columns)]
    c_code = _pick_col(cols, ("指数代码", "代码", "code"))
    c_name = _pick_col(cols, ("指数名称", "名称", "name"))
    c_sw2 = _pick_col(cols, ("上级行业", "二级行业", "所属二级", "行业二级", "父级行业"))
    c_sw1 = _pick_col(cols, ("一级行业", "所属一级", "行业一级"))
    if not (c_code and c_name):
        raise ValueError(f"申万三级清单列名异常: {cols}")

    out: List[Dict[str, str]] = []
    seen = set()
    for _, row in df.iterrows():
        code = _clean_sw_code(row[c_code])
        name = str(row[c_name] or "").strip()
        if not code or not name or code in seen:
            continue
        seen.add(code)
        out.append({
            "code": code,
            "name": name,
            "sw2": str(row[c_sw2] or "").strip() if c_sw2 else "",
            "sw1": str(row[c_sw1] or "").strip() if c_sw1 else "",
        })
    out.sort(key=lambda x: x["code"])
    return out


_SWS_CURRENT_URL = "https://www.swsresearch.com/institute-sw/api/index_publish/current/"
_SWS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}


def _fetch_sw3_list_direct(indextype: str = "三级行业") -> List[Dict[str, str]]:
    """直连申万宏源官方 JSON API 分页获取全量申万三级代码与名称（绕开 AkShare 列表接口 bug）。"""
    import math
    import requests  # type: ignore

    session = requests.Session()
    session.verify = False
    r = session.get(_SWS_CURRENT_URL, params={"page": "1", "page_size": "50", "indextype": indextype}, headers=_SWS_HEADERS, timeout=20)
    r.raise_for_status()
    data = (r.json() or {}).get("data") or {}
    results = list(data.get("results") or [])
    if not results:
        raise RuntimeError(f"申万官网返回空结果（indextype={indextype}）")
    total_num = int(data.get("count") or len(results))
    total_page = max(1, math.ceil(total_num / 50))
    for page in range(2, total_page + 1):
        time.sleep(0.3)
        rp = session.get(_SWS_CURRENT_URL, params={"page": str(page), "page_size": "50", "indextype": indextype}, headers=_SWS_HEADERS, timeout=20)
        rp.raise_for_status()
        pdata = (rp.json() or {}).get("data") or {}
        results.extend(pdata.get("results") or [])

    out: List[Dict[str, str]] = []
    seen = set()
    for row in results:
        code = _clean_sw_code(row.get("swindexcode") or row.get("code") or "")
        name = str(row.get("swindexname") or row.get("name") or "").strip()
        if not code or not name or code in seen:
            continue
        seen.add(code)
        out.append({"code": code, "name": name, "sw2": "", "sw1": ""})
    out.sort(key=lambda x: x["code"])
    return out


def _default_list_fetcher() -> Any:
    try:
        rows = _fetch_sw3_list_direct("三级行业")
        if rows:
            return rows
    except Exception as exc:
        print(f"[WARN] 直连申万官网三级清单失败({exc})，尝试 AkShare 回退...", file=sys.stderr, flush=True)
    import akshare as ak  # type: ignore

    fn = getattr(ak, "index_third_info_sw", None) or getattr(ak, "sw_index_third_info", None)
    if fn is None:
        raise RuntimeError("申万官网直连与 AkShare 清单接口均不可用")
    return fn()


def _default_hist_fetcher(sw_code: str) -> Any:
    import akshare as ak  # type: ignore

    return ak.index_hist_sw(symbol=sw_code, period="day")


def fetch_all_sw3_klines(
    data_root: Optional[Path] = None,
    *,
    out_path: Optional[Path] = None,
    start_date: str = "2023-01-01",
    only: Optional[List[str]] = None,
    filter_names: Optional[List[str]] = None,
    gap_min: float = 0.5,
    gap_max: float = 1.0,
    retries: int = 2,
    resume_date: str = "",
    dry_run: bool = False,
    list_fetcher: Optional[Callable[[], Any]] = None,
    hist_fetcher: Optional[Callable[[str], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    _silence_insecure_warning()
    root = _resolve_data_root(data_root)
    target_file = Path(out_path) if out_path else (root / "raw" / "sw3_klines_official.json")

    info_raw = (list_fetcher or _default_list_fetcher)()
    if isinstance(info_raw, list):
        targets = info_raw
    else:
        targets = parse_sw3_info_df(info_raw)
    if only:
        only_set = {_clean_sw_code(x) or x.strip() for x in only if x.strip()}
        targets = [t for t in targets if t["code"] in only_set or t["name"] in only_set]
    if filter_names:
        kws = [k.strip() for k in filter_names if k.strip()]
        targets = [
            t for t in targets
            if any(k in t["name"] or k in t["sw2"] or k in t["sw1"] for k in kws)
        ]

    if not targets:
        raw_count = len(info_raw) if isinstance(info_raw, list) else len(parse_sw3_info_df(info_raw))
        print(f"[WARN] 过滤后命中 0 个申万三级（原始共 {raw_count} 条）", file=sys.stderr, flush=True)
        return {"total": 0, "ok": 0, "skipped": 0, "failed": []}

    if dry_run:
        print(f"[DRY-RUN] 命中 {len(targets)} 个申万三级 -> {target_file} (start>={start_date}, gap={gap_min}~{gap_max}s)")
        for t in targets[:30]:
            print(f"  {t['code']} | {t['sw1']}/{t['sw2']} | {t['name']}")
        return {"total": len(targets), "ok": 0, "skipped": 0, "failed": []}

    existing = _read_json(target_file, {})
    existing_map: Dict[str, Any] = dict(existing.get("map") or {}) if isinstance(existing, dict) else {}
    fetch_fn = hist_fetcher or _default_hist_fetcher

    ok = 0
    skipped = 0
    failed: List[Dict[str, str]] = []
    latest_date = str(existing.get("asof") or "") if isinstance(existing, dict) else ""
    t0 = time.time()

    def _flush() -> None:
        _write_json_atomic(target_file, {
            "source": "akshare:index_hist_sw (申万宏源研究所官方·三级)",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "asof": latest_date,
            "count": len(existing_map),
            "map": existing_map,
        })

    for idx, t in enumerate(targets, 1):
        code, name, sw2, sw1 = t["code"], t["name"], t["sw2"], t["sw1"]
        old_nodes = (existing_map.get(code) or {}).get("nodes") or []
        if resume_date and old_nodes and str(old_nodes[-1].get("date", "")) >= resume_date:
            skipped += 1
            latest_date = max(latest_date, str(old_nodes[-1]["date"]))
            print(f"[{idx:3d}/{len(targets)}] {code}({name}) 已更新至 {old_nodes[-1]['date']}，跳过", flush=True)
            continue

        last_err = ""
        bars: List[Dict[str, Any]] = []
        for attempt in range(retries + 1):
            try:
                df = fetch_fn(code)
                bars = normalize_sw_df(df, start_date=start_date)
                if not bars:
                    raise RuntimeError("返回空序列")
                last_err = ""
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
                if attempt < retries:
                    wait = (attempt + 1) * 2.0 + random.uniform(0.0, 0.8)
                    print(f"  [重试 {attempt + 1}/{retries}] {code}({name}) 失败({last_err})，{wait:.1f}s 后重试", file=sys.stderr, flush=True)
                    sleep_fn(wait)

        if last_err or not bars:
            failed.append({"code": code, "name": name, "error": last_err})
            print(f"[{idx:3d}/{len(targets)}] [FAIL] {code}({name}): {last_err}", file=sys.stderr, flush=True)
        else:
            existing_map[code] = {
                "sw_code": code,
                "name": name,
                "sw2": sw2,
                "sw1": sw1,
                "nodes": bars,
            }
            ok += 1
            latest_date = max(latest_date, bars[-1]["date"])
            label = f"{sw2}/" if sw2 else ""
            print(f"[{idx:3d}/{len(targets)}] [OK] {code}({label}{name}): {len(bars)} 根 ({bars[0]['date']}~{bars[-1]['date']})", flush=True)
            if ok % 25 == 0 or idx == len(targets):
                _flush()

        if idx < len(targets):
            sleep_fn(random.uniform(gap_min, gap_max))

    _flush()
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
    ap = argparse.ArgumentParser(description="经 AkShare 拉取申万三级官方日 K")
    ap.add_argument("--start", default="2023-01-01", help="起始日期 YYYY-MM-DD（默认 2023-01-01）")
    ap.add_argument("--out", default="", help="输出路径（默认 data/raw/sw3_klines_official.json）")
    ap.add_argument("--only", default="", help="只拉指定代码或名称，逗号分隔")
    ap.add_argument("--filter-name", default="", help="按名称/所属一二级行业关键词过滤，逗号分隔")
    ap.add_argument("--gap-min", type=float, default=0.5, help="最小请求间隔秒（默认 0.5）")
    ap.add_argument("--gap-max", type=float, default=1.0, help="最大请求间隔秒（默认 1.0）")
    ap.add_argument("--retries", type=int, default=2, help="单个板块失败重试次数（默认 2）")
    ap.add_argument("--resume-date", default="", help="断点续拉：末日期>=此值的跳过")
    ap.add_argument("--dry-run", action="store_true", help="只打印清单，不拉日 K")
    args = ap.parse_args(argv)

    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    filter_names = [x.strip() for x in args.filter_name.split(",") if x.strip()] if args.filter_name else None
    out_path = Path(args.out) if args.out else None
    res = fetch_all_sw3_klines(
        out_path=out_path,
        start_date=args.start,
        only=only,
        filter_names=filter_names,
        gap_min=args.gap_min,
        gap_max=args.gap_max,
        retries=args.retries,
        resume_date=args.resume_date,
        dry_run=args.dry_run,
    )
    return 1 if res.get("failed") and res.get("ok", 0) == 0 and not args.dry_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
