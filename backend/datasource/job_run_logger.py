"""
Stage 88: TopDown 独立后台任务运行日志记录器 (Job Run Logger)
每个任务仅保留最近 N 次（默认 5 次）执行记录，原子落盘至 data/topdown/job_runs.json。
支持记录：状态(running/ok/failed)、触发来源(schedule/manual/cli)、开始/结束时间、耗时、结果摘要与失败堆栈。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_LOG_LOCK = threading.Lock()
_DEFAULT_MAX_RUNS = 5

JOB_META: Dict[str, Dict[str, str]] = {
    "hourly_macro_watch": {
        "label": "整点事件巡检",
        "schedule": "每小时整点 (:00)",
    },
    "daily_kline_sync": {
        "label": "K线增量同步 (Baostock)",
        "schedule": "每日 19:00 前置",
    },
    "sector_heat": {
        "label": "行业ETF资金热度",
        "schedule": "每日 19:00 (接选股后)",
    },
    "sector_screener": {
        "label": "热度板块选股",
        "schedule": "每日 19:00 (接行业热度后)",
    },
    "weekly_kline_sync": {
        "label": "每周全量K线同步 (Baostock)",
        "schedule": "周六 19:00",
    },
    "screener_job": {
        "label": "全市场性价比池 (纯定量)",
        "schedule": "每日 19:00",
    },
    "quality_job": {
        "label": "全市场好公司池 (纯定量)",
        "schedule": "每日 19:00 (接性价比后)",
    },
    "composite_job": {
        "label": "三赛道均衡选股 (Q/V/F + AI复核)",
        "schedule": "每日 19:00 (接K线同步后)",
    },
    "intersection_job": {
        "label": "双优交集 + AI复核",
        "schedule": "每日 19:00 (接双池后)",
    },
}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_job_runs(data_root: Path) -> Dict[str, List[Dict[str, Any]]]:
    path = Path(data_root) / "topdown" / "job_runs.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_job_runs(data_root: Path, data: Dict[str, List[Dict[str, Any]]]) -> None:
    path = Path(data_root) / "topdown" / "job_runs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def record_job_start(data_root: Path, job_name: str, trigger: str = "manual", max_runs: int = _DEFAULT_MAX_RUNS) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "run_id": f"{int(time.time() * 1000)}",
        "trigger": trigger,
        "status": "running",
        "started_at": _now_str(),
        "finished_at": "",
        "duration_sec": None,
        "summary": "",
        "error": "",
    }
    with _LOG_LOCK:
        all_runs = load_job_runs(data_root)
        hist = all_runs.get(job_name) or []
        hist.insert(0, entry)
        all_runs[job_name] = hist[:max_runs]
        _save_job_runs(data_root, all_runs)
    return entry


def record_job_finish(
    data_root: Path,
    job_name: str,
    run_id: str,
    *,
    status: str,
    duration_sec: float,
    summary: str = "",
    error: str = "",
    max_runs: int = _DEFAULT_MAX_RUNS,
) -> None:
    with _LOG_LOCK:
        all_runs = load_job_runs(data_root)
        hist = all_runs.get(job_name) or []
        for entry in hist:
            if entry.get("run_id") == run_id:
                entry["status"] = status
                entry["finished_at"] = _now_str()
                entry["duration_sec"] = round(duration_sec, 1)
                entry["summary"] = (summary or "")[:400]
                entry["error"] = (error or "")[:2000]
                break
        all_runs[job_name] = hist[:max_runs]
        _save_job_runs(data_root, all_runs)


def run_with_job_log(
    data_root: Path,
    job_name: str,
    fn: Callable[[], Any],
    *,
    trigger: str = "manual",
    summary_fn: Optional[Callable[[Any], str]] = None,
) -> Any:
    """包装执行任务并自动记录最近 5 次成功/失败日志；异常仍继续抛出以便上层感知。"""
    entry = record_job_start(data_root, job_name, trigger=trigger)
    t0 = time.monotonic()
    try:
        res = fn()
        summary = summary_fn(res) if summary_fn else str(res)[:300]
        if isinstance(res, dict) and res.get("warning"):
            summary += f" · ⚠️ {res['warning']}"
        record_job_finish(
            data_root,
            job_name,
            entry["run_id"],
            status="ok",
            duration_sec=time.monotonic() - t0,
            summary=summary,
        )
        return res
    except Exception as exc:
        err_tb = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        record_job_finish(
            data_root,
            job_name,
            entry["run_id"],
            status="failed",
            duration_sec=time.monotonic() - t0,
            summary=f"{type(exc).__name__}: {exc}",
            error=err_tb,
        )
        raise


def build_job_status_overview(data_root: Path) -> List[Dict[str, Any]]:
    """供看板 API 返回的有序任务状态与最近 5 次运行日志列表。"""
    all_runs = load_job_runs(data_root)
    out: List[Dict[str, Any]] = []
    for job_name, meta in JOB_META.items():
        runs = (all_runs.get(job_name) or [])[:_DEFAULT_MAX_RUNS]
        latest = runs[0] if runs else None
        out.append(
            {
                "job_name": job_name,
                "label": meta["label"],
                "schedule": meta["schedule"],
                "latest_status": latest.get("status") if latest else "never",
                "latest_at": (latest.get("finished_at") or latest.get("started_at")) if latest else "",
                "latest_duration_sec": latest.get("duration_sec") if latest else None,
                "latest_summary": latest.get("summary") if latest else "",
                "runs": runs,
            }
        )
    return out
