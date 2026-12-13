"""
Stage 6: AIStock4A 本地落盘数据适配器 (Local Data Adapter)
负责将 AIStock4A 现有的 data/raw/sentiment.json、data/raw/klines.json
以及 data/topdown/ 下的白名单/分析输入转换为新引擎所需的数据结构。
"""

from __future__ import annotations

import json
from pathlib import Path
from statistics import mean
from typing import Dict, List, Optional, Tuple

from contracts.chain_contract import ChainAnalysisOutput
from contracts.domestic_sentiment import DomesticSentimentAudit
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import MarketBar
from engines.regime_gate import MarketBreadthSnapshot


def _read_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def load_breadth_from_sentiment(sentiment_path: Path, date: str) -> MarketBreadthSnapshot:
    """从 data/raw/sentiment.json 读取全市场涨跌家数与涨跌停统计。"""
    raw = _read_json(sentiment_path, {})
    return MarketBreadthSnapshot(
        date=str(raw.get("date") or date),
        up_count=int(raw.get("up", 0)),
        down_count=int(raw.get("down", 0)),
        flat_count=int(raw.get("flat", 0)),
        limit_up_count=int(raw.get("limit_up", 0)),
        limit_down_count=int(raw.get("limit_down", 0)),
        prev_limit_up_avg_ret=float(raw.get("prev_limit_up_avg_ret", 0.0)),
        total_turnover_yi=float(raw.get("total_turnover_yi", 0.0)),
        avg_turnover_20d_yi=float(raw.get("avg_turnover_20d_yi", 0.0)),
        index_return_pct=float(raw.get("index_return_pct", 0.0)),
    )


def _infer_weinstein_stage(closes: List[float]) -> int:
    """当外部未显式提供阶段时，用 150 日均线方向与现价位置做轻量兜底估算。"""
    if len(closes) < 30:
        return 2 if (len(closes) >= 2 and closes[-1] >= closes[0]) else 1
    ma_len = min(len(closes), 150)
    ma_now = mean(closes[-ma_len:])
    prev_slice = closes[:-5] if len(closes) > 10 else closes
    ma_prev = mean(prev_slice[-min(len(prev_slice), ma_len):])
    cur = closes[-1]
    if cur > ma_now and ma_now >= ma_prev:
        return 2
    if cur < ma_now and ma_now <= ma_prev:
        return 4
    if cur >= ma_now and ma_now < ma_prev:
        return 1
    return 3


def load_bars_and_snapshots_from_klines(
    klines_path: Path,
    target_date: Optional[str] = None,
    names_by_code: Optional[Dict[str, str]] = None,
    stages_by_code: Optional[Dict[str, int]] = None,
) -> Tuple[str, Dict[str, MarketBar], Dict[str, DomesticStockSnapshot]]:
    """从 data/raw/klines.json 解析每只股票的 MarketBar 与 DomesticStockSnapshot。"""
    raw = _read_json(klines_path, {})
    return parse_bars_and_snapshots_from_dict(
        raw,
        target_date=target_date,
        names_by_code=names_by_code,
        stages_by_code=stages_by_code,
    )


def parse_bars_and_snapshots_from_dict(
    raw: Dict[str, object],
    target_date: Optional[str] = None,
    names_by_code: Optional[Dict[str, str]] = None,
    stages_by_code: Optional[Dict[str, int]] = None,
) -> Tuple[str, Dict[str, MarketBar], Dict[str, DomesticStockSnapshot]]:
    """从内存 K 线字典解析每只股票的 MarketBar 与 DomesticStockSnapshot。"""
    names = names_by_code or {}
    stages = stages_by_code or {}

    bars_by_code: Dict[str, MarketBar] = {}
    snaps_by_code: Dict[str, DomesticStockSnapshot] = {}
    resolved_date = target_date or ""

    for code, series in raw.items():
        if isinstance(series, dict):
            series = series.get("nodes") or series.get("bars") or series.get("klines") or []
        if not isinstance(series, list) or len(series) < 2:
            continue

        norm: List[dict] = []
        for row in series:
            if isinstance(row, dict):
                norm.append(
                    {
                        "date": str(row["date"])[:10],
                        "open": float(row["open"]),
                        "close": float(row["close"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "volume": float(row.get("volume", 0.0) or 0.0),
                    }
                )
            elif isinstance(row, (list, tuple)) and len(row) >= 6:
                norm.append(
                    {
                        "date": str(row[0])[:10],
                        "open": float(row[1]),
                        "close": float(row[2]),
                        "high": float(row[3]),
                        "low": float(row[4]),
                        "volume": float(row[5] or 0.0),
                    }
                )

        if len(norm) < 2:
            continue

        latest = norm[-1]
        prev = norm[-2]
        if not resolved_date:
            resolved_date = latest["date"]
        if target_date and latest["date"] != target_date:
            # 若目标日无最新根（如停牌），跳过或按停牌处理
            continue

        hist_vols = [b["volume"] for b in norm[:-1][-20:] if b["volume"] > 0]
        avg_vol_20 = mean(hist_vols) if hist_vols else max(latest["volume"], 1.0)
        closes = [b["close"] for b in norm]
        stage = stages.get(code) or _infer_weinstein_stage(closes)
        name = names.get(code, code)

        bars_by_code[code] = MarketBar(
            code=code,
            date=latest["date"],
            prev_close=prev["close"],
            open=latest["open"],
            high=latest["high"],
            low=latest["low"],
            close=latest["close"],
            volume=latest["volume"],
            is_st=("ST" in name.upper()),
            is_suspended=(latest["volume"] <= 0),
        )

        snaps_by_code[code] = DomesticStockSnapshot(
            code=code,
            name=name,
            date=latest["date"],
            weinstein_stage=stage,
            prev_close=prev["close"],
            open=latest["open"],
            high=latest["high"],
            low=latest["low"],
            close=latest["close"],
            volume=latest["volume"],
            avg_volume_20d=avg_vol_20,
            is_suspended=(latest["volume"] <= 0),
        )

    return resolved_date, bars_by_code, snaps_by_code


def load_universe(path: Path) -> List[StockProfile]:
    raw = _read_json(path, [])
    return [StockProfile(**item) for item in raw]


def load_chain_analyses(path: Path) -> List[ChainAnalysisOutput]:
    raw = _read_json(path, [])
    return [ChainAnalysisOutput.model_validate(item) for item in raw]


def load_domestic_audits(path: Path) -> List[DomesticSentimentAudit]:
    raw = _read_json(path, [])
    return [DomesticSentimentAudit.model_validate(item) for item in raw]
