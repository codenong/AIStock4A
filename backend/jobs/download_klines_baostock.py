"""
Stage 80: 全市场 A 股日线 K 线离线下载与增量更新脚本 (Baostock 零反爬版)
特性：
- 复用 data/topdown/universe_cache.json（缺失时自动调 Baostock 1 次拉取）
- 按股票落盘到 data/topdown/kline_cache/<code>.json（支持断点续传、Ctrl+C 不丢数据）
- 增量更新：已有缓存且未过期时自动跳过；过期的仅补拉最近缺失交易日并去重合并
- 温和单线程 TCP 长连接（Baostock SDK 要求单线程），无网页反爬风险

用法：
  # 下载全市场近 750 个交易日（约 3 年）前复权日线
  PYTHONPATH=backend .venv/bin/python -m jobs.download_klines_baostock --days 750

  # 先测试前 20 只
  PYTHONPATH=backend .venv/bin/python -m jobs.download_klines_baostock --limit 20

  # 仅更新指定股票
  PYTHONPATH=backend .venv/bin/python -m jobs.download_klines_baostock --codes sh600546,sh603871 --force
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from datasource import adjust
from datasource.trade_calendar import prev_trade_date
from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import normalize_ashare_code
from datasource.market_screener import _is_excluded_financial, _is_premarket_zero_volume, _load_or_fetch_snapshot_list, fetch_universe_via_baostock

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def _to_bs_code(code: str) -> Optional[str]:
    norm = normalize_ashare_code(code)
    if not norm or len(norm) != 8:
        return None
    return f"{norm[:2]}.{norm[2:]}"


def _read_cached_kline(path: Path) -> Optional[Dict]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("bars"), list):
            return data
    except Exception:
        return None
    return None


def _save_cached_kline(path: Path, code: str, bars: List[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if adjust.is_raw(bars):
        bars = adjust.chain(bars)
    last_date = str(bars[-1][0]) if bars else ""
    payload = {
        "code": code,
        "updated_ts": time.time(),
        "updated_date": last_date,
        "count": len(bars),
        "bars": bars,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)



def _load_blacklist(path: Path) -> Dict[str, Dict[str, str]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_blacklist(path: Path, bl: Dict[str, Dict[str, str]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(bl, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _merge_bars(old_bars: List[list], new_bars: List[list], max_bars: int = 800) -> List[list]:
    by_dt: Dict[str, list] = {}
    for b in old_bars:
        if isinstance(b, list) and len(b) >= 6 and b[0]:
            by_dt[str(b[0])] = b
    for b in new_bars:
        if isinstance(b, list) and len(b) >= 6 and b[0]:
            by_dt[str(b[0])] = b
    merged = [by_dt[k] for k in sorted(by_dt.keys())]
    return merged[-max_bars:]


def download_all_klines(
    *,
    data_root: Optional[Path] = None,
    days: int = 750,
    min_age_hours: float = 16.0,
    force: bool = False,
    limit: int = 0,
    codes_filter: Optional[List[str]] = None,
    skip_financials: bool = True,
    pause_sec: float = 0.02,
    progress_every: int = 50,
    verbose: bool = True,
    upgrade_pepb: bool = False,
) -> Dict[str, int]:
    root = data_root or _resolve_data_root()
    cache_dir = root / "topdown" / "kline_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    if codes_filter:
        targets = []
        for raw_c in codes_filter:
            nc = normalize_ashare_code(raw_c)
            if nc:
                targets.append({"code": nc, "name": "", "industry": ""})
    else:
        universe = fetch_universe_via_baostock(data_root=root)
        if not universe:
            raise RuntimeError("未能获取全市场代码表，请确认 baostock 可正常登录")
        targets = [
            u
            for u in universe
            if not (skip_financials and _is_excluded_financial(u.get("name", ""), u.get("industry", "")))
        ]
    if limit > 0:
        targets = targets[:limit]

    import baostock as bs  # type: ignore

    lg = bs.login()
    if getattr(lg, "error_code", "1") != "0":
        raise RuntimeError(f"Baostock 登录失败: {getattr(lg, 'error_msg', '')}")

    t0 = time.monotonic()
    end_dt = datetime.now(timezone.utc)
    end_str = end_dt.strftime("%Y-%m-%d")
    full_start_str = (end_dt - timedelta(days=max(120, int(days * 1.65)))).strftime("%Y-%m-%d")

    blacklist_path = root / "topdown" / "kline_blacklist.json"
    blacklist = _load_blacklist(blacklist_path)
    bl_dirty = False
    stats = {"total": len(targets), "downloaded": 0, "skipped": 0, "blacklisted": 0, "failed": 0}
    try:
        for idx, item in enumerate(targets, start=1):
            code = item["code"]
            bs_code = _to_bs_code(code)
            if not bs_code:
                stats["skipped"] += 1
                continue
            out_path = cache_dir / f"{code}.json"
            cached = _read_cached_kline(out_path)
            stock_name = item.get("name", "")
            if not force and code in blacklist:
                stats["blacklisted"] += 1
                if verbose:
                    print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} SKIP (blacklist: {blacklist[code].get('reason', 'delisted')})", flush=True)
                continue
            # 旧缓存是前复权价，必须整段换成不复权，不能增量拼接
            legacy = bool(cached) and not adjust.is_raw(cached.get("bars") or [])
            needs_pepb_upgrade = False
            if upgrade_pepb and cached:
                cbars = cached.get("bars") or []
                if not cbars or not isinstance(cbars[-1], list) or len(cbars[-1]) < 9:
                    needs_pepb_upgrade = True
            if cached and not force and not needs_pepb_upgrade and not legacy:
                age_h = (time.time() - float(cached.get("updated_ts") or 0.0)) / 3600.0
                if age_h < min_age_hours and len(cached.get("bars") or []) >= min(days, 200):
                    stats["skipped"] += 1
                    if verbose:
                        print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} SKIP (cached {len(cached.get('bars') or [])} bars, last={cached.get('updated_date', '-')})", flush=True)
                    continue

            # 增量起点：若已有足够历史 bar，则从最后一条日期往前重叠 5 天补齐
            start_str = full_start_str
            old_bars: List[list] = []
            if cached and not force and not needs_pepb_upgrade and not legacy and len(cached.get("bars") or []) >= 60:
                old_bars = cached["bars"]
                # 从最后一条 Baostock 确认行算起，避免临时行之间留下缺口
                confirmed = [b for b in old_bars if not adjust.is_provisional(b)] or old_bars
                last_dt_str = str(confirmed[-1][0])[:10]
                try:
                    last_dt = datetime.strptime(last_dt_str, "%Y-%m-%d") - timedelta(days=5)
                    start_str = last_dt.strftime("%Y-%m-%d")
                except Exception:
                    start_str = full_start_str

            item_t0 = time.monotonic()
            try:
                rs = bs.query_history_k_data_plus(
                    bs_code,
                    "date,open,close,high,low,volume,amount,peTTM,pbMRQ,preclose",
                    start_date=start_str,
                    end_date=end_str,
                    frequency="d",
                    adjustflag="3",   # 不复权，读取时本地复权
                )
                if getattr(rs, "error_code", "") != "0":
                    stats["failed"] += 1
                    if verbose:
                        print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} FAIL (error_code={getattr(rs, 'error_code', '')} {getattr(rs, 'error_msg', '')})", flush=True)
                    continue
                new_bars: List[list] = []
                while rs.next():
                    row = rs.get_row_data()
                    if len(row) < 7 or not row[0]:
                        continue
                    try:
                        c = float(row[2]) if row[2] else 0.0
                        if c <= 0:
                            continue
                        new_bars.append(
                            [
                                str(row[0]),
                                float(row[1]) if row[1] else 0.0,
                                c,
                                float(row[3]) if row[3] else 0.0,
                                float(row[4]) if row[4] else 0.0,
                                (float(row[5]) if row[5] else 0.0) / 100.0,  # 手
                                float(row[6]) if row[6] else 0.0,  # 元
                                float(row[7]) if (len(row) > 7 and row[7] not in ("", None)) else None,  # peTTM
                                float(row[8]) if (len(row) > 8 and row[8] not in ("", None)) else None,  # pbMRQ
                                float(row[9]) if (len(row) > 9 and row[9] not in ("", None)) else None,  # preclose
                            ]
                        )
                    except Exception:
                        continue
                merged = _merge_bars(old_bars, new_bars, max_bars=max(days + 50, 800))
                item_sec = round(time.monotonic() - item_t0, 2)
                if merged:
                    unchanged = (
                        bool(old_bars)
                        and not force
                        and not needs_pepb_upgrade
                        and adjust.chain(merged) == old_bars
                    )
                    if unchanged:
                        stats["skipped"] += 1
                        if verbose:
                            print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} SKIP (up-to-date, last={merged[-1][0]})", flush=True)
                    else:
                        _save_cached_kline(out_path, code, merged)
                        stats["downloaded"] += 1
                    if verbose:
                        mode = "INC" if old_bars else "FULL"
                        print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} OK ({mode}, +{len(new_bars)} -> {len(merged)} bars, last={merged[-1][0]}, {item_sec}s)", flush=True)
                else:
                    stats["failed"] += 1
                    # 全量拉取（无历史缓存）仍无任何K线，说明已退市或长期停牌，自动加入黑名单
                    if not old_bars and code not in blacklist:
                        blacklist[code] = {
                            "name": stock_name,
                            "reason": "no_kline_3y_delisted",
                            "added_date": end_str,
                        }
                        bl_dirty = True
                    if verbose:
                        tag = " -> 已入黑名单" if (not old_bars and code in blacklist) else ""
                        print(f"[kline] [{idx}/{len(targets)}] {code} {stock_name} FAIL (无K线数据/可能已退市或停牌, {start_str}~{end_str}, {item_sec}s){tag}", flush=True)
            except Exception as exc:
                stats["failed"] += 1
                print(f"[WARN] {code} 下载失败: {exc}", file=sys.stderr, flush=True)

            if idx % progress_every == 0 or idx == len(targets):
                elapsed = round(time.monotonic() - t0, 1)
                print(
                    f"[kline] {idx}/{len(targets)} | downloaded {stats['downloaded']} | "
                    f"skipped {stats['skipped']} | failed {stats['failed']} | elapsed {elapsed}s",
                    flush=True,
                )
            if pause_sec > 0:
                time.sleep(pause_sec)
    except KeyboardInterrupt:
        print(f"\n[kline] 收到中断信号，已保存 {stats['downloaded']} 只（下次运行自动断点续传）", flush=True)
    finally:
        if bl_dirty:
            _save_blacklist(blacklist_path, blacklist)
        try:
            bs.logout()
        except Exception:
            pass
    # 同步完成后抽检 kline_cache 的真实 peTTM/pbMRQ 完整性
    checked, with_pepb = 0, 0
    for jf in cache_dir.glob("*.json"):
        checked += 1
        try:
            d = json.loads(jf.read_text(encoding="utf-8"))
            bars = d.get("bars") or []
            if bars and isinstance(bars[-1], list) and len(bars[-1]) >= 9:
                with_pepb += 1
        except Exception:
            pass
    stats["cache_files"] = checked
    stats["with_real_pepb"] = with_pepb
    if verbose and checked > 0:
        pct = round(with_pepb / checked * 100.0, 1)
        print(f"[kline] 数据完整性体检: 缓存 {checked} 只 | 含真实 peTTM/pbMRQ {with_pepb} 只 ({pct}%)", flush=True)
    return stats



def sync_daily_klines_from_tencent(
    *,
    data_root: Optional[Path] = None,
    snapshot_items: Optional[List[Dict[str, Any]]] = None,
    max_bars: int = 800,
    skip_financials: bool = True,
    backfill_missing: bool = True,
    max_baostock_backfill: int = 50,
    force_refresh_snapshot: bool = True,
) -> Dict[str, Any]:
    """
    极速日常增量更新（约 1 分钟完成全市场 5,000+ 只，彻底替代 Baostock 每日 5,238 次单线程轮询）：
    1. 复用/刷新腾讯批量全市场收盘快照（~70 次请求）；
    2. 若为盘前清零时段（amount_yi 全为 0），直接拒绝写入以免污染 kline_cache；
    3. 仅将新增/变更的当日 1 根 bar [date, open, close, high, low, vol_hands, amt_rmb, peTTM, pbMRQ] 追加落盘；
    4. 仅对缺失缓存或不足 60 根的新股（上限 max_baostock_backfill 只）按需调用 Baostock 补齐。
    """
    root = data_root or _resolve_data_root()
    cache_dir = root / "topdown" / "kline_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    blacklist = _load_blacklist(root / "topdown" / "kline_blacklist.json")

    rows = (
        list(snapshot_items)
        if snapshot_items is not None
        else _load_or_fetch_snapshot_list(
            data_root=root,
            snapshot_list_fetcher=None,
            force_refresh=force_refresh_snapshot,
            min_amount_yi=0.3,
        )
    )
    if not rows:
        return {"total": 0, "appended": 0, "skipped": 0, "backfilled": 0, "blacklisted": 0, "failed": 0, "premarket_aborted": False}

    if _is_premarket_zero_volume(rows):
        print("[WARN] sync_daily_klines_from_tencent: 检测到盘前成交额清零快照，跳过追加以保护 kline_cache", file=sys.stderr, flush=True)
        return {"total": len(rows), "appended": 0, "skipped": len(rows), "backfilled": 0, "blacklisted": 0, "failed": 0, "premarket_aborted": True}

    today_fallback = datetime.now().strftime("%Y-%m-%d")
    stats = {"total": 0, "appended": 0, "skipped": 0, "backfilled": 0, "blacklisted": 0, "failed": 0, "premarket_aborted": False}
    need_backfill: List[str] = []
    prev_days: Dict[str, Optional[str]] = {}

    for r in rows:
        code = normalize_ashare_code(str(r.get("code") or ""))
        if not code:
            continue
        if skip_financials and _is_excluded_financial(str(r.get("name") or ""), str(r.get("industry") or "")):
            continue
        if code in blacklist:
            stats["blacklisted"] += 1
            continue
        stats["total"] += 1

        close_p = float(r.get("price") or 0.0)
        amt_yi = float(r.get("amount_yi") or 0.0)
        if close_p <= 0 or amt_yi <= 0:
            stats["skipped"] += 1
            continue

        bar_dt = str(r.get("date") or "")[:10] or today_fallback
        open_p = float(r.get("open") or close_p)
        high_p = float(r.get("high") or close_p)
        low_p = float(r.get("low") or close_p)
        vol_h = float(r.get("volume_hands") or 0.0)
        amt_rmb = round(amt_yi * 1e8, 2)
        pe_v = r.get("pe_ttm")
        pb_v = r.get("pb")
        new_bar = [bar_dt, open_p, close_p, high_p, low_p, vol_h, amt_rmb, pe_v, pb_v]

        out_path = cache_dir / f"{code}.json"
        cached = _read_cached_kline(out_path)
        old_bars = (cached.get("bars") or []) if cached else []
        if len(old_bars) < 60:
            need_backfill.append(code)
            continue

        last = old_bars[-1]
        if adjust.is_raw(old_bars):
            if str(last[0])[:10] == bar_dt and not adjust.is_provisional(last):
                stats["skipped"] += 1      # 不用快照覆盖 Baostock 确认行
                continue
            # 只有与上一行是相邻交易日时昨收才能用于复权；中间缺日则留空，等 Baostock 补齐
            prev = [b for b in old_bars if str(b[0])[:10] < bar_dt]
            if bar_dt not in prev_days:
                prev_days[bar_dt] = prev_trade_date(bar_dt, root)
            last_dt = str(prev[-1][0])[:10] if prev else ""
            if prev_days[bar_dt]:
                adjacent = last_dt == prev_days[bar_dt]
            else:  # 日历不可用时退回按工作日判断
                adjacent = prev and adjust.next_weekday(last_dt) == bar_dt
            new_bar += [r.get("pre_close") if adjacent else None, None, 1]
        if (
            isinstance(last, list)
            and len(last) >= 7
            and str(last[0])[:10] == bar_dt
            and abs(float(last[2] or 0.0) - close_p) < 1e-4
            and abs(float(last[6] or 0.0) - amt_rmb) < 1e4
        ):
            stats["skipped"] += 1
            continue

        merged = _merge_bars(old_bars, [new_bar], max_bars=max_bars)
        _save_cached_kline(out_path, code, merged)
        stats["appended"] += 1

    if backfill_missing and need_backfill:
        bf_targets = need_backfill[:max_baostock_backfill]
        try:
            bf_stats = download_all_klines(
                data_root=root,
                days=750,
                codes_filter=bf_targets,
                upgrade_pepb=True,
                verbose=False,
            )
            stats["backfilled"] = int(bf_stats.get("downloaded") or 0)
            stats["failed"] = int(bf_stats.get("failed") or 0)
        except Exception as exc:
            print(f"[WARN] 新股/缺缓存 Baostock 补全异常: {exc}", file=sys.stderr, flush=True)

    if backfill_missing:
        stats.update(repair_provisional(root))

    return stats


def find_unrepaired(root: Path) -> List[str]:
    """有“临时行且昨收为空”的股票：中间缺日或停牌复牌，除权可能漏掉。"""
    codes = []
    blacklist = _load_blacklist(root / "topdown" / "kline_blacklist.json")
    for path in sorted((root / "topdown" / "kline_cache").glob("*.json")):
        if path.stem in blacklist:
            continue
        bars = (_read_cached_kline(path) or {}).get("bars") or []
        if any(adjust.is_provisional(b) and not b[9] for b in bars):
            codes.append(path.stem)
    return codes


def repair_provisional(root: Path) -> Dict[str, int]:
    """只对需要的股票用 Baostock 增量补数；当天还没数据的下次再补。"""
    codes = find_unrepaired(root)
    if not codes:
        return {"need_repair": 0, "unrepaired": 0}
    print(f"[kline] {len(codes)} 只临时行缺昨收，用 Baostock 补数", flush=True)
    try:
        download_all_klines(data_root=root, codes_filter=codes, min_age_hours=0, verbose=False)
    except Exception as exc:
        print(f"[WARN] 临时行补数异常: {exc}", file=sys.stderr, flush=True)
    left = find_unrepaired(root)
    reasons = diagnose_unrepaired(root, left) if left else {}
    return {"need_repair": len(codes), "unrepaired": len(find_unrepaired(root)), "reasons": reasons}


def _query_status(code: str) -> Tuple[Optional[str], Optional[str]]:
    """返回 (退市日期或 None, 最近一个交易日状态 "1"交易/"0"停牌/None 查不到)。"""
    import baostock as bs  # type: ignore

    bs.login()
    rs = bs.query_stock_basic(code=_to_bs_code(code))
    out_date = None
    while rs.error_code == "0" and rs.next():
        row = dict(zip(rs.fields, rs.get_row_data()))
        if row.get("status") == "0":
            out_date = row.get("outDate") or "未知"
    start = (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d")
    rs = bs.query_history_k_data_plus(_to_bs_code(code), "date,tradestatus", start_date=start,
                                      frequency="d", adjustflag="3")
    status = None
    while rs.error_code == "0" and rs.next():
        status = rs.get_row_data()[1]
    return out_date, status


def diagnose_unrepaired(root: Path, codes: List[str], limit: int = 30) -> Dict[str, List[str]]:
    """补不上的股票分为退市、停牌、数据缺失。退市的进黑名单，不再反复补。"""
    path = root / "topdown" / "kline_blacklist.json"
    blacklist = _load_blacklist(path)
    reasons: Dict[str, List[str]] = {}
    for code in codes[:limit]:
        try:
            out_date, status = _query_status(code)
        except Exception as exc:
            print(f"[WARN] {code} 状态查询失败: {exc}", file=sys.stderr, flush=True)
            continue
        kind = "退市" if out_date else ("停牌" if status == "0" else "数据缺失")
        reasons.setdefault(kind, []).append(code)
        if out_date:
            blacklist[code] = {"name": "", "reason": f"delisted_{out_date}",
                               "added_date": datetime.now().strftime("%Y-%m-%d")}
    if "退市" in reasons:
        _save_blacklist(path, blacklist)
    for kind, items in reasons.items():
        print(f"[kline] 未补上-{kind}: {'、'.join(items)}", flush=True)
    return reasons


def main() -> int:
    load_dotenv_safe()
    parser = argparse.ArgumentParser(description="Download full A-share daily K-lines via Baostock (resumable & incremental)")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--days", type=int, default=750, help="History trading days to keep (default 750)")
    parser.add_argument("--min-age-hours", type=float, default=16.0, help="Skip cached files newer than N hours")
    parser.add_argument("--force", action="store_true", help="Re-download all even if cache is fresh")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of stocks (0 = all)")
    parser.add_argument("--codes", default="", help="Comma-separated codes filter (e.g. sh600546,sh603871)")
    parser.add_argument("--include-financials", action="store_true", help="Also download banks/financials/insurance")
    parser.add_argument("--pause", type=float, default=0.02, help="Pause seconds between stocks")
    parser.add_argument("--quiet", action="store_true", help="Only print summary every 50 stocks")
    parser.add_argument("--upgrade-pepb", action="store_true", help="Re-download cached files missing real peTTM/pbMRQ columns")
    args = parser.parse_args()

    codes_list = [x.strip() for x in args.codes.split(",") if x.strip()] if args.codes else None
    root = Path(args.data_root) if args.data_root else None
    stats = download_all_klines(
        data_root=root,
        days=args.days,
        min_age_hours=args.min_age_hours,
        force=args.force,
        limit=args.limit,
        codes_filter=codes_list,
        skip_financials=not args.include_financials,
        pause_sec=args.pause,
        verbose=not args.quiet,
        upgrade_pepb=args.upgrade_pepb,
    )
    print(f"[kline] 完成: {json.dumps(stats, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
