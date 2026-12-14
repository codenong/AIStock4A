"""
Stage 9A: 独立看板只读与触发 API 路由 (backend/routers/topdown_api.py)
在 backend/main.py 中挂载两行即可生效:
    from routers.topdown_api import router as topdown_router
    app.include_router(topdown_router)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query

from datasource.local_data_adapter import load_breadth_from_sentiment
from engines.regime_gate import RegimeGateEngine
from jobs import hourly_macro_watch, topdown_daily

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
    event_timeline = _read_json(td_dir / "event_timeline.json", {"updated_at": "", "events": {}})

    # 计算当前全局市场闸门状态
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
            "polymarket_plans": polymarket_plans,
            "event_timeline": event_timeline,
            "strategic_whitelist": whitelist,
            "pending_plans": pending_plans,
            "positions": positions,
            "trade_ledger": list(reversed(ledger[-50:])),
        },
    }


@router.get("/overview")
def topdown_overview() -> Dict[str, Any]:
    return get_overview_payload()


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
    res = hourly_macro_watch.run_once(
        data_root=_resolve_data_root(),
        force=bool(force),
    )
    return {"code": 0, "data": res}
