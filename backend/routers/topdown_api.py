"""
Stage 9A: 独立看板只读与触发 API 路由 (backend/routers/topdown_api.py)
在 backend/main.py 中挂载两行即可生效:
    from routers.topdown_api import router as topdown_router
    app.include_router(topdown_router)
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query

from datasource.local_data_adapter import load_breadth_from_sentiment
from datasource.market_screener import get_screener_max_candidates, run_market_screener
from datasource.composite_screener import run_composite_screener
from datasource.intersection_screener import run_intersection_screener
from datasource.job_run_logger import build_job_status_overview, run_with_job_log
from datasource.quality_screener import run_quality_screener
from datasource.valuation_engine import (
    enrich_cyclical_with_valuations,
    enrich_pool_with_valuations,
    load_valuations_map,
)
from engines.regime_gate import RegimeGateEngine
from jobs import hourly_macro_watch, topdown_daily, valuation_daily
from datasource.event_digest import snapshot
from datasource.sector_heat import run_sector_heat
from jobs.news_flow import run_forever
from datasource.sector_screener import run_sector_screener
from jobs.download_klines_baostock import download_all_klines, sync_daily_klines_from_tencent

router = APIRouter(prefix="/api/topdown", tags=["topdown"])

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_data_root() -> Path:
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BACKEND_ROOT / "data")


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def get_overview_payload(data_root: Optional[Path] = None) -> Dict[str, Any]:
    root = data_root or _resolve_data_root()
    td_dir = root / "topdown"

    auto_pool = _read_json(
        td_dir / "auto_pool.json",
        {
            "date": "",
            "focus_waiting": [],
            "held_protected": [],
            "watchlist_by_horizon": {"short": [], "mid": [], "long": []},
            "auto_removed_codes": [],
        },
    )
    pending_plans = _read_json(td_dir / "pending_plans.json", [])
    positions = _read_json(td_dir / "positions.json", [])
    ledger = _read_json(td_dir / "trade_ledger.json", [])
    whitelist = _read_json(td_dir / "strategic_whitelist.json", [])
    chain_analyses = _read_json(td_dir / "chain_analyses.json", [])
    domestic_audits = _read_json(td_dir / "domestic_audits.json", [])
    polymarket_plans = _read_json(td_dir / "polymarket_plans.json", [])
    cyclical_status = _read_json(td_dir / "cyclical_status.json", [])
    event_timeline = _read_json(td_dir / "event_timeline.json", {"updated_at": "", "events": {}})
    negative_impacts = _read_json(td_dir / "negative_impacts.json", [])
    market_screener = _read_json(td_dir / "market_screener.json", {"updated_at": "", "items": []})
    quality_screener = _read_json(td_dir / "quality_screener.json", {"updated_at": "", "items": []})
    screener_intersection = _read_json(td_dir / "screener_intersection.json", {"updated_at": "", "count": 0, "items": [], "pool_3m": [], "pool_6m": []})

    # 计算当前全局市场闸门状态
    valuations_map = load_valuations_map(td_dir / "valuations.json")
    resolved_cyc = cyclical_status or [
        dict(cy, source=f"主线:{c.get('theme','')}")
        for c in chain_analyses
        for cy in (c.get("cyclical_assessments") or [])
    ]
    if valuations_map:
        enrich_pool_with_valuations(auto_pool, valuations_map)
        enrich_cyclical_with_valuations(resolved_cyc, valuations_map)
        for neg in negative_impacts:
            ncode = str(neg.get("code") or "")
            if ncode in valuations_map:
                neg["valuation"] = valuations_map[ncode]

    breadth = load_breadth_from_sentiment(
        root / "raw" / "sentiment.json",
        date=auto_pool.get("date") or "",
    )
    regime_dec = RegimeGateEngine().evaluate(breadth)

    return {
        "ok": True,
        "data": {
            "regime": {
                "date": regime_dec.date,
                "status": regime_dec.regime.value,
                "allow_new_buy": regime_dec.allow_new_buy,
                "disable_time_stop": regime_dec.disable_time_stop,
                "stop_loss_factor": regime_dec.stop_loss_factor,
                "trailing_stop_factor": regime_dec.trailing_stop_factor,
                "up_ratio": regime_dec.up_ratio,
                "turnover_ratio": regime_dec.turnover_ratio,
                "reasons": regime_dec.reasons,
            },
            "auto_pool": auto_pool,
            "chain_analyses": chain_analyses,
            "domestic_audits": domestic_audits,
            "cyclical_status": resolved_cyc,
            "polymarket_plans": polymarket_plans,
            "event_timeline": event_timeline,
            "negative_impacts": negative_impacts,
            "market_screener": market_screener,
            "quality_screener": quality_screener,
            "screener_intersection": screener_intersection,
            "job_runs": build_job_status_overview(root),
            "strategic_whitelist": whitelist,
            "pending_plans": pending_plans,
            "positions": positions,
            "trade_ledger": list(reversed(ledger[-50:])),
        },
    }


def remove_pool_item(code: str, pool_type: str = "all", data_root: Optional[Path] = None) -> Dict[str, Any]:
    root = data_root or _resolve_data_root()
    td_dir = root / "topdown"
    target = (code or "").strip().lower()
    removed = False

    if pool_type in ("focus", "all"):
        ap_path = td_dir / "auto_pool.json"
        ap = _read_json(ap_path, {})
        if isinstance(ap, dict) and ap:
            for key in ("focus_waiting",):
                before = len(ap.get(key) or [])
                ap[key] = [x for x in (ap.get(key) or []) if str(x.get("code") or "").lower() != target]
                if len(ap[key]) < before:
                    removed = True
            by_h = ap.get("watchlist_by_horizon") or {}
            for tier, items in by_h.items():
                before = len(items or [])
                by_h[tier] = [x for x in (items or []) if str(x.get("code") or "").lower() != target]
                if len(by_h[tier]) < before:
                    removed = True
            ap_path.write_text(json.dumps(ap, ensure_ascii=False, indent=2), encoding="utf-8")

    if pool_type in ("negative", "all"):
        neg_path = td_dir / "negative_impacts.json"
        negs = _read_json(neg_path, [])
        if isinstance(negs, list):
            new_negs = [x for x in negs if str(x.get("code") or "").lower() != target]
            if len(new_negs) < len(negs):
                removed = True
                neg_path.write_text(json.dumps(new_negs, ensure_ascii=False, indent=2), encoding="utf-8")

    if pool_type in ("intersection", "pool_3m", "pool_6m", "all"):
        ip_path = td_dir / "screener_intersection.json"
        idata = _read_json(ip_path, {})
        if isinstance(idata, dict) and idata:
            changed = False
            for k in ("items", "pool_3m", "pool_6m"):
                if pool_type in ("pool_3m", "pool_6m") and k != pool_type and k != "items":
                    continue
                arr = idata.get(k)
                if isinstance(arr, list):
                    new_arr = [x for x in arr if str(x.get("code") or "").lower() != target]
                    if len(new_arr) < len(arr):
                        idata[k] = new_arr
                        removed = True
                        changed = True
            if changed:
                idata["count"] = len(idata.get("items") or [])
                idata["pool_3m_count"] = len(idata.get("pool_3m") or [])
                idata["pool_6m_count"] = len(idata.get("pool_6m") or [])
                ip_path.write_text(json.dumps(idata, ensure_ascii=False, indent=2), encoding="utf-8")

    return {"ok": True, "removed": removed, "code": code, "pool_type": pool_type}


@router.post("/pool/remove")
def api_remove_pool_item(
    code: str = Query(...),
    pool_type: str = Query(default="all"),
) -> Dict[str, Any]:
    return remove_pool_item(code=code, pool_type=pool_type)


@router.get("/overview")
def topdown_overview() -> Dict[str, Any]:
    return get_overview_payload()


@router.get("/sector-heat")
def topdown_sector_heat() -> Dict[str, Any]:
    path = _resolve_data_root() / "topdown" / "sector_heat.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"asof": "", "sectors": []}


@router.get("/sector-picks")
def topdown_sector_picks() -> Dict[str, Any]:
    path = _resolve_data_root() / "topdown" / "sector_picks.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"asof": "", "sectors": []}


@router.post("/run")
def topdown_run(
    date: Optional[str] = Query(default=None),
    dry_run: int = Query(default=0),
    force: int = Query(default=0),
) -> Dict[str, Any]:
    payload = topdown_daily.run_from_disk(
        date=date,
        data_root=_resolve_data_root(),
        dry_run=bool(dry_run),
        force=bool(force),
    )
    return {"code": 0, "data": payload}


@router.post("/hourly-watch")
def topdown_hourly_watch(force: int = Query(default=0)) -> Dict[str, Any]:
    root = _resolve_data_root()
    res = run_with_job_log(
        root,
        "hourly_macro_watch",
        lambda: hourly_macro_watch.run_once(data_root=root, force=bool(force)),
        trigger="manual",
        summary_fn=lambda r: f"检查 {r.get('checked',0)} · 新进展 {r.get('new_news_events',0)} · 重估 {r.get('analyzed_events',0)}",
    )
    return {"code": 0, "data": res}

_HOURLY_THREAD_LOCK = threading.Lock()
_HOURLY_THREAD_STARTED = False


def _seconds_until_next_hour(now: Optional[datetime] = None) -> float:
    """计算距离下一个整点（:00:00）的秒数，保证巡检时间不依赖服务启动时刻。"""
    current = now or datetime.now()
    next_hour = current.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return max(1.0, (next_hour - current).total_seconds())


def _hourly_watch_worker() -> None:
    raw_interval = os.getenv("HOURLY_WATCH_INTERVAL", "").strip()
    custom_interval = max(300, int(raw_interval)) if raw_interval else None
    # 默认严格对齐整点（如 10:00:00、11:00:00）触发，不依赖 uvicorn 启动时间
    while True:
        wait_sec = (
            custom_interval
            if (custom_interval is not None and custom_interval != 3600)
            else _seconds_until_next_hour()
        )
        next_dt = (datetime.now() + timedelta(seconds=wait_sec)).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"[hourly-macro-watch] 等待下一次触发: {next_dt} (约 {int(wait_sec)} 秒后)",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(wait_sec)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[hourly-macro-watch] {now_str} 开始执行整点巡检...", file=sys.stderr, flush=True)
        try:
            root = _resolve_data_root()
            res = run_with_job_log(
                root,
                "hourly_macro_watch",
                lambda: hourly_macro_watch.run_once(data_root=root, debug=True),
                trigger="schedule",
                summary_fn=lambda r: f"检查 {r.get('checked',0)} · 新进展 {r.get('new_news_events',0)} · 重估 {r.get('analyzed_events',0)}",
            )
            print(
                f"[hourly-macro-watch] 巡检完成: {res}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            print(f"[WARN] 后台小时级观察巡检异常: {exc}", file=sys.stderr, flush=True)


_NEWS_THREAD_STARTED = False


def start_news_flow_background() -> bool:
    """快讯采集与事件归并线程(幂等)。NEWS_FLOW_ENABLED=0 关闭。"""
    global _NEWS_THREAD_STARTED
    if os.getenv("NEWS_FLOW_ENABLED", "1").strip().lower() in ("0", "false", "no"):
        return False
    with _HOURLY_THREAD_LOCK:
        if _NEWS_THREAD_STARTED:
            return False
        threading.Thread(target=run_forever, args=(_resolve_data_root(),), name="news-flow", daemon=True).start()
        _NEWS_THREAD_STARTED = True
        return True


@router.get("/news-events")
def topdown_news_events() -> Dict[str, Any]:
    return snapshot(_resolve_data_root())


def start_hourly_watch_background() -> bool:
    """拉起整点增量巡检后台线程（幂等防重复，兼容 lifespan 与 on_event）。"""
    global _HOURLY_THREAD_STARTED
    enabled = os.getenv("HOURLY_WATCH_ENABLED", "1").strip().lower() not in ("0", "false", "no")
    if not enabled:
        print("[hourly-macro-watch] 已通过 HOURLY_WATCH_ENABLED=0 禁用", file=sys.stderr, flush=True)
        return False
    with _HOURLY_THREAD_LOCK:
        if _HOURLY_THREAD_STARTED:
            return False
        t = threading.Thread(target=_hourly_watch_worker, name="hourly-macro-watch", daemon=True)
        t.start()
        _HOURLY_THREAD_STARTED = True
        return True



_DAILY_SCREENER_LOCK = threading.Lock()
_DAILY_SCREENER_STARTED = False


def _seconds_until_daily_time(target_hhmm: str = "19:00", now: Optional[datetime] = None) -> float:
    """计算距离下一个每日定时时刻（默认 19:00）的秒数。"""
    current = now or datetime.now()
    try:
        hh, mm = [int(x) for x in target_hhmm.strip().split(":", 1)]
    except Exception:
        hh, mm = 19, 0
    target = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= current:
        target = target + timedelta(days=1)
    return max(1.0, (target - current).total_seconds())



def _load_trade_calendar_year(year: int, data_root: Path) -> Optional[Dict[str, bool]]:
    """按年缓存 Baostock A 股交易日历（data/topdown/trade_calendar_YYYY.json），每年最多查 1 次。"""
    cache_path = Path(data_root) / "topdown" / f"trade_calendar_{year}.json"
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw:
                return raw
        except Exception:
            pass
    try:
        import baostock as bs  # type: ignore

        lg = bs.login()
        if getattr(lg, "error_code", "1") != "0":
            return None
        try:
            rs = bs.query_trade_dates(start_date=f"{year}-01-01", end_date=f"{year}-12-31")
            if getattr(rs, "error_code", "") != "0":
                return None
            cal: Dict[str, bool] = {}
            while rs.next():
                row = rs.get_row_data()
                if len(row) >= 2 and row[0]:
                    cal[str(row[0])[:10]] = str(row[1]) == "1"
            if cal:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(cal, ensure_ascii=False), encoding="utf-8")
                return cal
        finally:
            try:
                bs.logout()
            except Exception:
                pass
    except Exception:
        return None
    return None


def _is_ashare_trading_day(dt: datetime, data_root: Path) -> tuple[bool, str]:
    """
    判断给定日期是否为 A 股交易日（仅由定时调度调用方使用，不影响 CLI 手动运行）：
    1. 周末直接判定为非交易日（零网络请求）；
    2. 工作日查询年度缓存的 Baostock 交易日历避开法定节假日；
    3. 若日历查询失败则安全放行，避免误跳过真实交易日。
    """
    date_str = dt.strftime("%Y-%m-%d")
    if dt.weekday() >= 5:
        return False, f"周末({date_str})"
    cal = _load_trade_calendar_year(dt.year, data_root)
    if cal and date_str in cal:
        if cal[date_str]:
            return True, f"交易日({date_str})"
        return False, f"法定节假日休市({date_str})"
    return True, f"工作日放行({date_str}, 日历暂不可用)"


def _daily_screener_worker() -> None:
    target_hhmm = os.getenv("DAILY_SCREENER_TIME", "19:00").strip() or "19:00"
    while True:
        wait_sec = _seconds_until_daily_time(target_hhmm)
        next_dt = (datetime.now() + timedelta(seconds=wait_sec)).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"[daily-screener] 等待下一次定时扫盘: {next_dt} (约 {int(wait_sec)} 秒后)",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(wait_sec)
        root = _resolve_data_root()
        now_dt = datetime.now()
        is_td, td_reason = _is_ashare_trading_day(now_dt, root)
        if not is_td:
            print(
                f"[daily-screener] {now_dt.strftime('%Y-%m-%d %H:%M:%S')} 非交易日跳过定时扫盘: {td_reason}",
                file=sys.stderr,
                flush=True,
            )
            continue
        max_c = get_screener_max_candidates()
        print(f"[daily-screener] {now_dt.strftime('%Y-%m-%d %H:%M:%S')} 开始执行每日盘后 K线增量同步 + 三赛道均衡选股 + AI复核 (max_candidates={max_c})...", file=sys.stderr, flush=True)
        sync_enabled = os.getenv("DAILY_KLINE_SYNC_ENABLED", "1").strip().lower() not in ("0", "false", "no")
        if sync_enabled:
            try:
                k_stats = run_with_job_log(
                    root,
                    "daily_kline_sync",
                    lambda: sync_daily_klines_from_tencent(data_root=root, force_refresh_snapshot=True),
                    trigger="schedule",
                    summary_fn=lambda s: f"总 {s.get('total',0)} · 追加 {s.get('appended',0)} · 跳过 {s.get('skipped',0)} · 补缺 {s.get('backfilled',0)} · 补数 {s.get('need_repair',0)}(剩 {s.get('unrepaired',0)}{''.join(f', {k}{len(v)}' for k, v in (s.get('reasons') or {}).items())}) · 黑名单 {s.get('blacklisted',0)}",
                )
                print(f"[daily-screener] K线增量同步完成: {k_stats}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"[WARN] 定时 K线增量同步异常(不阻塞后续扫盘): {exc}", file=sys.stderr, flush=True)
        try:
            c_res = run_with_job_log(
                root,
                "composite_job",
                lambda: run_composite_screener(data_root=root, use_llm=True, force_refresh=False),
                trigger="schedule",
                summary_fn=lambda r: (
                    f"扫描 {r.get('scanned_total',0)} -> 三赛道初筛 {r.get('prefiltered_count',0)} -> "
                    f"硬排雷后 {r.get('qualified_count',0)} -> 送LLM {r.get('llm_reviewed_count',0)} -> "
                    f"输出 {r.get('count',0)} 只"
                ),
            )
            print(
                f"[daily-screener] 三赛道均衡选股完成: 过硬排雷 {c_res.get('qualified_count', 0)} 只 -> "
                f"LLM复核 {c_res.get('llm_reviewed_count', 0)} 只 -> 最终 {c_res.get('count', 0)} 只",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            print(f"[WARN] 定时三赛道均衡选股异常: {exc}", file=sys.stderr, flush=True)
        try:
            run_with_job_log(
                root,
                "sector_heat",
                lambda: run_sector_heat(root),
                trigger="schedule",
                summary_fn=lambda r: (
                    f"{r.get('asof','')} · 阈值 {r.get('enter')} · 放量 {r.get('count',0)} 个: "
                    + "、".join(s["name"] for s in r.get("sectors", []) if s["state"] != "未放量")
                ),
            )
        except Exception as exc:
            print(f"[WARN] 定时行业热度异常: {exc}", file=sys.stderr, flush=True)
        else:  # 热度成功才选股，避免用旧热度
            try:
                run_with_job_log(
                    root,
                    "sector_screener",
                    lambda: run_sector_screener(root),
                    trigger="schedule",
                    summary_fn=lambda r: f"{r.get('asof','')} · 入选 {r.get('count',0)} 只 · AI送审 {r.get('ai_sent',0)} 沿用 {r.get('ai_reused',0)}",
                )
            except Exception as exc:
                print(f"[WARN] 定时板块选股异常: {exc}", file=sys.stderr, flush=True)


def start_daily_screener_background() -> bool:
    """拉起每日 19:00 全市场双池定时扫描线程（幂等防重复）。"""
    global _DAILY_SCREENER_STARTED
    enabled = os.getenv("DAILY_SCREENER_ENABLED", "1").strip().lower() not in ("0", "false", "no")
    if not enabled:
        print("[daily-screener] 已通过 DAILY_SCREENER_ENABLED=0 禁用", file=sys.stderr, flush=True)
        return False
    with _DAILY_SCREENER_LOCK:
        if _DAILY_SCREENER_STARTED:
            return False
        t = threading.Thread(target=_daily_screener_worker, name="daily-screener", daemon=True)
        t.start()
        _DAILY_SCREENER_STARTED = True
        return True


@router.on_event("startup")
def _on_topdown_startup() -> None:
    start_hourly_watch_background()
    start_daily_screener_background()
    start_news_flow_background()


# 若 main.py 使用 FastAPI lifespan，@router.on_event("startup") 不会被执行，因此在模块挂载时兜底启动
if os.getenv("PYTEST_CURRENT_TEST") is None:
    start_hourly_watch_background()
    start_daily_screener_background()
    start_news_flow_background()


@router.post("/valuation/run")
def topdown_valuation_run(
    date: Optional[str] = Query(default=None),
    offline: int = Query(default=0),
) -> Dict[str, Any]:
    res = valuation_daily.run_valuation_daily(
        data_dir=_resolve_data_root(),
        date=date,
        offline=bool(offline),
    )
    return {"ok": True, "data": {"date": res.get("date"), "count": res.get("count"), "updated_at": res.get("updated_at")}}


@router.post("/screener/run")
def topdown_screener_run(
    max_candidates: Optional[int] = Query(default=None),
    top_n: int = Query(default=25),
    use_llm: int = Query(default=0),
) -> Dict[str, Any]:
    root = _resolve_data_root()
    res = run_with_job_log(
        root,
        "screener_job",
        lambda: run_market_screener(
            data_root=root,
            max_candidates=max_candidates if max_candidates is not None else get_screener_max_candidates(),
            top_n=top_n,
            use_llm=bool(use_llm),
        ),
        trigger="manual",
        summary_fn=lambda r: f"扫描 {r.get('scanned_total',0)} -> 初筛 {r.get('prefiltered_count',0)} -> 合格 {r.get('qualified_count',0)} -> Top {len(r.get('items',[]))}",
    )
    return {"ok": True, "data": res}


@router.post("/quality/run")
def topdown_quality_run(
    max_candidates: Optional[int] = Query(default=None),
    top_n: int = Query(default=25),
    use_llm: int = Query(default=0),
) -> Dict[str, Any]:
    root = _resolve_data_root()
    res = run_with_job_log(
        root,
        "quality_job",
        lambda: run_quality_screener(
            data_root=root,
            max_candidates=max_candidates if max_candidates is not None else get_screener_max_candidates(),
            top_n=top_n,
            use_llm=bool(use_llm),
        ),
        trigger="manual",
        summary_fn=lambda r: f"扫描 {r.get('scanned_total',0)} -> 初筛 {r.get('prefiltered_count',0)} -> 合格 {r.get('qualified_count',0)} -> Top {len(r.get('items',[]))}",
    )
    return {"ok": True, "data": res}


@router.post("/intersection/run")
def topdown_intersection_run(
    top_llm: Optional[int] = Query(default=None),
    use_llm: int = Query(default=1),
) -> Dict[str, Any]:
    root = _resolve_data_root()
    res = run_with_job_log(
        root,
        "intersection_job",
        lambda: run_intersection_screener(data_root=root, top_llm=top_llm, use_llm=bool(use_llm)),
        trigger="manual",
        summary_fn=lambda r: f"初步 {r.get('prelim_count',0)} -> LLM复核 {r.get('llm_reviewed_count',0)} -> 淘汰 {r.get('pruned_count',0)} -> 最终 {r.get('count',0)}",
    )
    return {"ok": True, "data": res}


@router.post("/composite/run")
def topdown_composite_run(
    per_track: int = Query(default=80),
    top_llm: Optional[int] = Query(default=None),
    max_per_industry: Optional[int] = Query(default=None),
    use_llm: int = Query(default=1),
) -> Dict[str, Any]:
    root = _resolve_data_root()
    res = run_with_job_log(
        root,
        "composite_job",
        lambda: run_composite_screener(
            data_root=root,
            per_track_limit=per_track,
            top_llm=top_llm,
            max_per_industry=max_per_industry,
            use_llm=bool(use_llm),
        ),
        trigger="manual",
        summary_fn=lambda r: (
            f"扫描 {r.get('scanned_total',0)} -> 初筛 {r.get('prefiltered_count',0)} -> "
            f"硬排雷后 {r.get('qualified_count',0)} -> 送LLM {r.get('llm_reviewed_count',0)} -> "
            f"输出 {r.get('count',0)} 只"
        ),
    )
    return {"ok": True, "data": res}
