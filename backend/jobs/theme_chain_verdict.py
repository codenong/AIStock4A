"""第二层：候选主题的产业链操盘手级裁决器（P1 第 6 项）。

设计原则（严格遵循操盘手框架与防自嗨纪律）：
  1. 只审第一层技术筛子筛出的少数候选（默认 theme_spring_latest.json 的命中项 + 可选观察项），
     也可通过 --theme 手动指定任一主题代码/名称。
  2. 先定物种再谈延续：强制分类为「内生拐点 / 政策加码 / 事件脉冲 / 纯叙事/无硬催化」。
  3. 严禁混淆「期货/商品价格位置」与「A股股票指数位置」。
  4. 商品强相关主题按需直连拉取期货主连（LC0/CU0/RB0 等），不落盘建库。
  5. 优先读取本地快讯 SQLite 库（财联社 cls + 海外 RSS，分钟级），不依赖滞后的 Tavily。
  6. 强制输出：正反证据、反向证伪/降温信号、数据盲区（data_gaps）、未来 1-2 周延续与证伪条件，
     并追加写入 data/topdown/theme_verdict_log.jsonl 供 2027 样本外复盘。

用法（仓库根目录）：
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_chain_verdict
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_chain_verdict --theme 931719
  PYTHONPATH=backend .venv/bin/python -m jobs.theme_chain_verdict --theme 931719,H11059 --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from datasource.commodity_signals import fetch_futures_summary
from datasource.env_loader import load_dotenv_safe
from datasource.global_market_fetcher import OpenAICompatibleLLMClient

VERDICT_SYSTEM_PROMPT = """你是A股买方产业链操盘研究助手。你的任务不是喊多喊空，而是对技术筛子挑出的候选主题做冷静、周全、反确认偏误的产业链裁决。

严格遵守以下思维框架：
1. **先定物种，再谈延续**：必须先把当前放量归类为以下之一：
   - 内生拐点（需求/价格二阶导转正、去库、订单实质回暖）
   - 政策加码（补贴/国债/配额等连续可续期政策）
   - 事件脉冲（关税/地缘/突发事故——警惕“一次性到位”与外盘休市缺口风险）
   - 纯叙事/无硬催化（情绪博弈，最容易放量一日游）
2. **位置与筹码分离**：严禁把“期货/商品价格高位或低位”直接等同于“A股股票指数位置”；必须分开陈述股票端位置（dd120/above_lo60/地量状态）与商品端位置。
3. **审视卖压出清与场景**：区分“卖压衰竭型地量（60日新低同日缩量）”与“无人问津型地量（缩量横盘）”；区分“独狼独立放量”与“全市场普涨共振”。
4. **寻找两钟错位与扩散陷阱**：检查当前放量是子主题真正刚点火，还是邻接主线已经运行数周后的扩散尾段。
5. **强制寻找反向证伪/降温证据**：主动排查公司异动自我澄清（称概念收入占比极小）、行业协会/官方辟谣降温、利空兑现（如退税取消）、远期供给压制、以及高热但超额转负的量价背离。
6. **诚实标注数据盲区**：凡输入里未提供的高频指标（如社会库存、TC加工费、月度排产、具体订单增速、公司最新公告等），必须如实写进 data_gaps，严禁脑补或编造数字。
7. **禁止给出买卖指令、目标价或仓位百分比**；只输出客观延续条件与证伪线。

严格只输出合法 JSON 对象，字段如下：
{
  "drive_type": "内生拐点" | "政策加码" | "事件脉冲" | "纯叙事/无硬催化",
  "stage_judgment": "1句概括当前所处阶段（如：低位事件脉冲第一波，待缺口/承接确认）",
  "stock_vs_commodity_position": "分别说明A股主题指数位置与商品/下游价格位置（非商品主题注明仅股票端）",
  "verdict_level": "高度关注(硬数据支持)" | "谨慎观察(待裁决)" | "警惕一日游/派发",
  "key_metric_checks": [
    {"metric": "指标名", "status": "好转" | "持平" | "恶化" | "缺失", "evidence": "只引用输入里的事实或注明未提供"}
  ],
  "bull_evidence": ["支持延续的客观证据，1-3条"],
  "bear_or_cooling_signals": ["反向证伪/降温/瑕疵信号，1-3条"],
  "continuation_conditions": ["未来1-2周判定趋势延续的1-2条可观察条件"],
  "invalidation_conditions": ["未来1-2周证伪退出观察的1-2条硬条件"],
  "data_gaps": ["当前输入缺失、需人工/外部核实的关键产业数据"],
  "one_line_summary": "一句话操盘手总结（<=45字）"
}"""


class MetricCheckItem(BaseModel):
    metric: str
    status: Literal["好转", "持平", "恶化", "缺失"]
    evidence: str


class ThemeVerdictOutput(BaseModel):
    drive_type: Literal["内生拐点", "政策加码", "事件脉冲", "纯叙事/无硬催化"]
    stage_judgment: str
    stock_vs_commodity_position: str
    verdict_level: Literal["高度关注(硬数据支持)", "谨慎观察(待裁决)", "警惕一日游/派发"]
    key_metric_checks: List[MetricCheckItem] = Field(default_factory=list)
    bull_evidence: List[str] = Field(default_factory=list)
    bear_or_cooling_signals: List[str] = Field(default_factory=list)
    continuation_conditions: List[str] = Field(default_factory=list)
    invalidation_conditions: List[str] = Field(default_factory=list)
    data_gaps: List[str] = Field(default_factory=list)
    one_line_summary: str


def _resolve_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root:
        return Path(data_root)
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "data"


def load_driver_configs(config_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = Path(config_path) if config_path else (Path(__file__).resolve().parents[1] / "config" / "theme_drivers.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return list(data.get("drivers") or [])
    except (OSError, ValueError):
        return []


def match_driver_profile(theme_name: str, drivers: List[Dict[str, Any]]) -> Dict[str, Any]:
    nm = str(theme_name or "").strip()
    for drv in drivers:
        if any(kw in nm for kw in (drv.get("keywords") or [])):
            return drv
    return {
        "id": "generic",
        "name": nm or "通用主题",
        "keywords": [nm] if nm else [],
        "futures_symbols": [],
        "key_metrics": ["行业景气度/价格拐点", "政策或订单催化持续性", "龙头与中军资金承接"],
        "risk_watch": ["纯情绪脉冲无基本面承接", "公司异动自我澄清", "放量一日游"],
    }


def query_local_flashes(root: Path, keywords: List[str], *, days: int = 7, limit: int = 12) -> List[str]:
    """从本地快讯 SQLite 库（财联社/海外RSS）按关键词取近 N 天快讯，零 Tavily 滞后。"""
    db_candidates = [
        root / "topdown" / "news_flow.db",
        root / "topdown" / "news_store.db",
    ]
    db_path = next((p for p in db_candidates if p.exists()), None)
    if db_path is None or not keywords:
        return []
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    kws = [k for k in keywords if k and len(k) >= 2]
    if not kws:
        return []
    hits: List[str] = []
    try:
        con = sqlite3.connect(str(db_path))
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            tbl = "flashes" if "flashes" in tables else ("items" if "items" in tables else "")
            if not tbl:
                return []
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
            c_ts = next((c for c in ("pub_time", "ts", "created_at", "time") if c in cols), cols[0])
            c_src = "source" if "source" in cols else ""
            c_txt = next((c for c in ("content", "title", "text") if c in cols), cols[-1])
            sel = f"{c_ts}, {c_src + ', ' if c_src else ''}{c_txt}"
            where = " OR ".join(f"{c_txt} LIKE ?" for _ in kws)
            params = [cutoff] + [f"%{k}%" for k in kws]
            sql = f"SELECT {sel} FROM {tbl} WHERE {c_ts} >= ? AND ({where}) ORDER BY {c_ts} DESC LIMIT ?"
            for row in con.execute(sql, params + [limit]).fetchall():
                if c_src:
                    hits.append(f"[{row[0]}|{row[1]}] {str(row[2])[:220]}")
                else:
                    hits.append(f"[{row[0]}] {str(row[1])[:220]}")
        finally:
            con.close()
    except Exception:
        return []
    return hits


def _load_theme_tech_snapshot(root: Path, query: str) -> Dict[str, Any]:
    """从 kline_cache/csi_*.json 提取指定代码/名称的客观技术坐标。"""
    cdir = root / "topdown" / "kline_cache"
    q = str(query).strip()
    target_obj: Optional[Dict[str, Any]] = None
    for fp in sorted(cdir.glob("csi_*.json")) if cdir.exists() else []:
        try:
            obj = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        code = str(obj.get("code") or fp.stem[4:]).strip()
        name = str(obj.get("name") or code).strip()
        if code == q or q in name:
            target_obj = obj
            break
    if not target_obj:
        return {"code": q, "name": q, "note": "未在本地 kline_cache 找到 csi_*.json"}
    bars = [b for b in (target_obj.get("bars") or []) if isinstance(b, list) and len(b) >= 3 and b[1] > 0 and b[2] > 0]
    if len(bars) < 62:
        return {"code": target_obj.get("code", q), "name": target_obj.get("name", q), "note": f"历史不足({len(bars)}根)"}
    last_d, last_cl, last_am = bars[-1][0], float(bars[-1][1]), float(bars[-1][2])
    ret1 = (last_cl / float(bars[-2][1]) - 1.0) * 100.0
    a20 = sum(float(b[2]) for b in bars[-21:-1]) / 20.0
    a60 = sum(float(b[2]) for b in bars[-61:-1]) / 60.0
    vr20 = last_am / a20 if a20 > 0 else 0.0
    hi120 = max(float(b[1]) for b in bars[-120:])
    lo60 = min(float(b[1]) for b in bars[-60:])
    min_vr60 = min(float(b[2]) / a60 for b in bars[-21:-1]) if a60 > 0 else 0.0
    hist_amts = sorted(float(b[2]) for b in bars[-270:-21]) if len(bars) >= 270 else sorted(float(b[2]) for b in bars[:-21])
    low15_days = 0
    if hist_amts:
        th15 = hist_amts[int(len(hist_amts) * 0.15)]
        low15_days = sum(1 for b in bars[-21:-1] if float(b[2]) <= th15)
    return {
        "code": target_obj.get("code", q),
        "name": target_obj.get("name", q),
        "date": last_d,
        "close": round(last_cl, 2),
        "ret1_pct": round(ret1, 2),
        "vol_ratio_20": round(vr20, 2),
        "dd120_pct": round((last_cl / hi120 - 1.0) * 100.0, 1),
        "above_lo60_pct": round((last_cl / lo60 - 1.0) * 100.0, 1),
        "pre20_low15_days": low15_days,
        "min_vol_ratio_60": round(min_vr60, 2),
        "source_type": "manual_lookup",
    }


def _build_user_prompt(candidate: Dict[str, Any], driver: Dict[str, Any], futures: List[Dict[str, Any]], flashes: List[str]) -> str:
    payload = {
        "candidate_tech": candidate,
        "industry_driver_profile": {
            "name": driver.get("name"),
            "key_metrics_to_check": driver.get("key_metrics") or [],
            "common_risks_to_watch": driver.get("risk_watch") or [],
        },
        "commodity_futures_live": futures if futures else "该主题未绑定商品期货主连",
        "local_recent_flashes_7d": flashes if flashes else "本地快讯库未命中近7天相关条目（请如实列入 data_gaps）",
    }
    return "请对以下候选主题进行操盘手级产业链裁决，严格返回 JSON：\n" + json.dumps(payload, ensure_ascii=False, indent=2)


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run_verdicts(
    data_root: Optional[Path] = None,
    *,
    themes: Optional[List[str]] = None,
    include_watch: int = 0,
    llm: Any = None,
    futures_fetcher: Optional[Callable[[str], Any]] = None,
    flash_fetcher: Optional[Callable[[Path, List[str]], List[str]]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    root = _resolve_data_root(data_root)
    drivers = load_driver_configs()
    candidates: List[Dict[str, Any]] = []

    if themes:
        for q in themes:
            candidates.append(_load_theme_tech_snapshot(root, q))
    else:
        latest_path = root / "topdown" / "theme_spring_latest.json"
        if latest_path.exists():
            latest = json.loads(latest_path.read_text(encoding="utf-8"))
            candidates.extend(latest.get("spring_hits") or [])
            if include_watch > 0:
                candidates.extend((latest.get("watchlist") or [])[:include_watch])

    if not candidates:
        return {"date": datetime.now().strftime("%Y-%m-%d"), "count": 0, "verdicts": [], "note": "今日无待裁决候选"}

    client = llm or OpenAICompatibleLLMClient()
    results: List[Dict[str, Any]] = []
    for cand in candidates:
        name = str(cand.get("name") or cand.get("code") or "")
        drv = match_driver_profile(name, drivers)
        futures = [
            fetch_futures_summary(fs["symbol"], fs.get("name", ""), fetcher=futures_fetcher)
            for fs in (drv.get("futures_symbols") or [])
        ]
        kws = list(dict.fromkeys([name] + list(drv.get("keywords") or [])))
        flashes = (flash_fetcher or query_local_flashes)(root, kws)

        entry: Dict[str, Any] = {
            "date": cand.get("date") or datetime.now().strftime("%Y-%m-%d"),
            "code": cand.get("code", ""),
            "name": name,
            "driver_id": drv.get("id", "generic"),
            "tech": cand,
            "futures": futures,
            "flashes_count": len(flashes),
            "verdict": None,
            "warning": "",
        }

        if not dry_run and client.available:
            try:
                user_prompt = _build_user_prompt(cand, drv, futures, flashes)
                parsed: ThemeVerdictOutput = client.chat_and_validate(
                    VERDICT_SYSTEM_PROMPT,
                    user_prompt,
                    lambda raw: ThemeVerdictOutput.model_validate_json(raw),
                    max_retries=2,
                    timeout=90,
                    tag=f"theme_verdict:{cand.get('code', name)}",
                )
                entry["verdict"] = parsed.model_dump()
            except Exception as exc:
                entry["warning"] = f"AI裁决失败: {str(exc)[:180]}"
        elif not client.available:
            entry["warning"] = "未配置 LLM_API_KEY，仅输出技术坐标与商品硬数据"
        else:
            entry["warning"] = "dry-run 未调用 LLM"

        results.append(entry)
        if not dry_run and entry["verdict"] is not None:
            _append_jsonl(root / "topdown" / "theme_verdict_log.jsonl", {
                "logged_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "date": entry["date"],
                "code": entry["code"],
                "name": entry["name"],
                "drive_type": entry["verdict"]["drive_type"],
                "verdict_level": entry["verdict"]["verdict_level"],
                "one_line_summary": entry["verdict"]["one_line_summary"],
                "continuation_conditions": entry["verdict"]["continuation_conditions"],
                "invalidation_conditions": entry["verdict"]["invalidation_conditions"],
                "data_gaps": entry["verdict"]["data_gaps"],
                "futures": [
                    {k: f.get(k) for k in ("symbol", "close", "ret_5d_pct", "ret_20d_pct", "trend")}
                    for f in futures if f.get("ok")
                ],
            })

    out = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(results),
        "verdicts": results,
    }
    if not dry_run:
        _write_json_atomic(root / "topdown" / "theme_verdicts_latest.json", out)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv_safe()
    ap = argparse.ArgumentParser(description="第二层候选主题产业链裁决器")
    ap.add_argument("--theme", default="", help="手动指定主题代码或名称（逗号分隔，如 931719,H11059）")
    ap.add_argument("--include-watch", type=int, default=0, help="顺带审前 N 个观察候选")
    ap.add_argument("--dry-run", action="store_true", help="只组装技术+商品+快讯上下文，不调 LLM 不写盘")
    args = ap.parse_args(argv)

    themes = [x.strip() for x in args.theme.split(",") if x.strip()] if args.theme else None
    res = run_verdicts(themes=themes, include_watch=args.include_watch, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
