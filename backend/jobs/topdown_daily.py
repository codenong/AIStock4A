"""
AIStock4A 盘后调度与前端 API 统一入口 (backend/jobs/topdown_daily.py)
支持：
1. 由 backend/jobs/eod.py 以子进程 `python -m jobs.topdown_daily` 调用；
2. 由 backend/main.py (`/api/autotrade/run` 与 `/api/autotrade/preview`) 同进程调用。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from contracts.chain_contract import ChainAnalysisOutput
from contracts.domestic_sentiment import DomesticSentimentAudit
from datasource.env_loader import load_dotenv_safe
from datasource.domestic_feed import audit_themes
from datasource.cyclical_monitor import run_cyclical_sector_monitor
from datasource.polymarket_radar import PolymarketWorldRadar, evaluate_polymarket_inflections
from datasource.valuation_engine import load_valuations_map
from jobs.valuation_daily import run_valuation_daily
from datasource.notifier import notify_deltachat
from datasource.global_market_fetcher import (
    OpenAICompatibleLLMClient,
    discover_ashare_candidates_via_llm,
    run_global_source_pipeline,
    save_llm_sessions_to_disk,
    verify_and_enrich_dynamic_candidates,
)
from datasource.local_data_adapter import (
    load_breadth_from_sentiment,
    load_chain_analyses,
    load_domestic_audits,
    load_universe,
    parse_bars_and_snapshots_from_dict,
)
from engines.auto_universe import AutoPoolManager, SectorMemberMeta
from engines.chain_mapper import StockProfile
from engines.domestic_resonance import DomesticStockSnapshot
from engines.execution_engine import MarketBar
from engines.position_planner import PlannerConfig
from engines.regime_gate import MarketBreadthSnapshot
from engines.topdown_pipeline import DailyCycleSummary, TopDownPipeline, TopDownStateStore
from datasource import kline_store

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_ROOT = BACKEND_ROOT / "data"




def _merge_negative_impacts(
    prev_items: List[Dict[str, Any]],
    new_bears: List[SectorMemberMeta],
    run_date: str,
    ttl_days: int = 5,
) -> List[Dict[str, Any]]:
    """保留近期利空/受损警示标的(默认5天冷却)，避免每次运行直接清空。"""
    merged: Dict[str, Dict[str, Any]] = {}
    for c in new_bears:
        d = asdict(c)
        d["updated_at"] = run_date
        d["last_hit_date"] = run_date
        d["missed_days"] = 0
        merged[c.code] = d

    for prev in prev_items or []:
        code = str(prev.get("code") or "")
        if not code or code in merged:
            continue
        prev_upd = str(prev.get("updated_at") or "")
        missed = int(prev.get("missed_days") or 0)
        new_missed = missed if prev_upd == run_date else (missed + 1)
        if new_missed < ttl_days:
            item = dict(prev)
            item["updated_at"] = run_date
            item["missed_days"] = new_missed
            merged[code] = item

    return sorted(merged.values(), key=lambda x: (int(x.get("missed_days") or 0), -float(x.get("theme_revenue_ratio") or 0)))


def _merge_timeline_analyses(
    base_analyses: List[ChainAnalysisOutput],
    timeline_path: Path,
) -> List[ChainAnalysisOutput]:
    merged = list(base_analyses)
    if not timeline_path.exists():
        return merged
    try:
        raw = json.loads(timeline_path.read_text(encoding="utf-8"))
        events = raw.get("events") or {}
        seen = {(a.theme.value, a.event_summary) for a in merged}
        for ev in events.values():
            an = ev.get("latest_analysis")
            if not an:
                continue
            try:
                parsed = ChainAnalysisOutput.model_validate(an)
            except Exception:
                continue
            key = (parsed.theme.value, parsed.event_summary)
            if key not in seen:
                merged.append(parsed)
                seen.add(key)
    except Exception:
        pass
    return merged


def run(
    *,
    date: str,
    data_dir: Path,
    breadth: MarketBreadthSnapshot,
    bars_by_code: Dict[str, MarketBar],
    domestic_snapshots: Dict[str, DomesticStockSnapshot],
    domestic_audits: List[DomesticSentimentAudit],
    universe: List[StockProfile],
    chain_analyses: List[ChainAnalysisOutput],
    total_capital: float = 600_000.0,
    dry_run: bool = False,
) -> DailyCycleSummary:
    store = TopDownStateStore(data_dir=data_dir)
    pipeline = TopDownPipeline(
        store=store,
        planner_config=PlannerConfig(total_capital=total_capital),
    )
    return pipeline.run_daily_cycle(
        date=date,
        breadth=breadth,
        bars_by_code=bars_by_code,
        domestic_snapshots=domestic_snapshots,
        domestic_audits=domestic_audits,
        universe=universe,
        chain_analyses=chain_analyses,
        dry_run=dry_run,
    )


def summary_to_api_payload(summary: DailyCycleSummary) -> Dict[str, Any]:
    """转为与 main.py 前端接口兼容的 JSON 结构。"""
    reports = []
    for r in summary.reports:
        item = asdict(r)
        item["status"] = r.status.value
        reports.append(item)
    return {
        "ok": True,
        "date": summary.date,
        "regime": summary.regime,
        "buy": summary.buys_filled,
        "buy_cancelled": summary.buys_cancelled,
        "sell": summary.sells_filled,
        "sell_locked_limit_down": summary.sells_locked_limit_down,
        "whitelist_count": summary.whitelist_count,
        "next_day_plans_created": summary.next_day_plans_created,
        "active_positions_count": summary.active_positions_count,
        "reports": reports,
    }


class _CacheStamps:
    """记录 LLM 缓存的生成批次(自然日|行情日)，任一变化即视为过期。

    单独存 cache_meta.json，不改各缓存文件的格式。刷新失败时不打标记，
    旧缓存继续兜底，下次运行自动重试。
    """

    def __init__(self, topdown_dir: Path, run_date: str, force: bool, dry_run: bool):
        self.path = topdown_dir / "cache_meta.json"
        self.stamp = f"{datetime.now():%Y-%m-%d}|{run_date}"
        self.force = force
        self.dry_run = dry_run
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def stale(self, name: str, cached: Any) -> bool:
        return self.force or not cached or self.data.get(name) != self.stamp

    def mark(self, name: str) -> None:
        if not self.dry_run:
            self.data[name] = self.stamp
            self.path.write_text(json.dumps(self.data), encoding="utf-8")


def _warn_stale(name: str, cached: Any) -> None:
    if cached:
        print(f"[WARN] {name} 本次未能刷新，沿用旧缓存", file=sys.stderr)


def run_from_disk(
    *,
    date: Optional[str] = None,
    data_root: Optional[Path] = None,
    total_capital: float = 600_000.0,
    dry_run: bool = False,
    debug: bool = False,
    auto_fetch_global: bool = True,
    force: bool = False,
    quote_provider: Optional[Any] = None,
    llm_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """从 backend/data/ 目录读取落盘数据并执行全自动闭环引擎。"""
    load_dotenv_safe()
    root = data_root or DEFAULT_DATA_ROOT
    topdown_dir = root / "topdown"
    topdown_dir.mkdir(parents=True, exist_ok=True)

    klines_raw = kline_store.load_store(root)
    resolved_date_probe, _, _ = parse_bars_and_snapshots_from_dict(klines_raw, target_date=date)
    breadth_probe = load_breadth_from_sentiment(root / "raw" / "sentiment.json", date="")
    run_date = date or resolved_date_probe or breadth_probe.date or datetime.now().strftime("%Y-%m-%d")
    breadth = load_breadth_from_sentiment(root / "raw" / "sentiment.json", date=run_date)

    active_llm = llm_client or OpenAICompatibleLLMClient()
    stamps = _CacheStamps(topdown_dir, run_date, force, dry_run)

    # 1. 自动拉取海外风向标 + Tavily + LLM 推演 (chain_analyses.json 过期或 --force)
    trigger_events = []
    chain_analyses = load_chain_analyses(topdown_dir / "chain_analyses.json")
    if auto_fetch_global and stamps.stale("chain_analyses", chain_analyses):
        trigger_events, fetched_analyses = run_global_source_pipeline(
            date=run_date,
            quote_provider=quote_provider,
            llm_client=active_llm,
            debug=debug,
        )
        if fetched_analyses:
            chain_analyses = fetched_analyses
            if not dry_run:
                (topdown_dir / "chain_analyses.json").write_text(
                    json.dumps([a.model_dump(mode="json") for a in chain_analyses], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                stamps.mark("chain_analyses")
        else:
            _warn_stale("chain_analyses", chain_analyses)

    # 1.5 合并小时级观察事件时间线推演（如生物科技/核聚变/政治宏观新进展）
    pool_analyses = _merge_timeline_analyses(chain_analyses, topdown_dir / "event_timeline.json")

    # 2. 构建候选池：优先读取手工 universe.json；否则由 LLM 动态映射A股标的 + 本地/在线K线实测校验
    universe = load_universe(topdown_dir / "universe.json")
    enriched_klines = dict(klines_raw)
    if not universe and pool_analyses:
        dyn_path = topdown_dir / "dynamic_candidates.json"
        candidates: List[SectorMemberMeta] = []
        if dyn_path.exists():
            try:
                candidates = [SectorMemberMeta(**item) for item in json.loads(dyn_path.read_text(encoding="utf-8"))]
            except Exception:
                candidates = []
        if auto_fetch_global and stamps.stale("dynamic_candidates", candidates):
            fetched = discover_ashare_candidates_via_llm(pool_analyses, llm_client=active_llm)
            if not fetched:
                _warn_stale("dynamic_candidates", candidates)
            else:
                candidates = fetched
                if not dry_run:
                    dyn_path.write_text(
                        json.dumps([asdict(c) for c in candidates], ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    stamps.mark("dynamic_candidates")
        if candidates:
            bull_candidates = [c for c in candidates if getattr(c, "impact_direction", "利多") != "利空"]
            bear_candidates = [c for c in candidates if getattr(c, "impact_direction", "利多") == "利空"]
            if not dry_run:
                neg_path = topdown_dir / "negative_impacts.json"
                prev_negs: List[Dict[str, Any]] = []
                if neg_path.exists():
                    try:
                        prev_negs = json.loads(neg_path.read_text(encoding="utf-8"))
                    except Exception:
                        prev_negs = []
                merged_negs = _merge_negative_impacts(prev_negs, bear_candidates, run_date)
                neg_path.write_text(
                    json.dumps(merged_negs, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            universe, enriched_klines = verify_and_enrich_dynamic_candidates(
                bull_candidates,
                klines_raw,
                fetch_missing=auto_fetch_global,
                debug=debug,
            )

    names_by_code = {u.code: u.name for u in universe}
    _, bars_by_code, snaps_by_code = parse_bars_and_snapshots_from_dict(
        enriched_klines,
        target_date=date,
        names_by_code=names_by_code,
    )

    domestic_audits = load_domestic_audits(topdown_dir / "domestic_audits.json")
    themes = sorted({a.theme.value for a in chain_analyses})
    # 键里带主线名：主线变化即过期；旧版写入的默认结果也随之失效
    audit_key = "domestic_audits:" + ",".join(themes)
    if auto_fetch_global and chain_analyses and stamps.stale(audit_key, domestic_audits):
        fetched_audits, failed = audit_themes(
            root=root,
            run_date=run_date,
            chain_analyses=chain_analyses,
            universe=universe,
            klines=enriched_klines,
            llm_client=active_llm,
        )
        kept = [a for a in domestic_audits if a.theme in failed]
        if kept:
            _warn_stale("domestic_audits", kept)
        domestic_audits = fetched_audits + kept
        if not dry_run:
            (topdown_dir / "domestic_audits.json").write_text(
                json.dumps([d.model_dump(mode="json") for d in domestic_audits], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if len(fetched_audits) == len(themes):
                stamps.mark(audit_key)

    # 2.4 强周期行业（航运/造船/养殖/化工）供需出清专项评估
    cyc_path = topdown_dir / "cyclical_status.json"
    cyc_rows = []
    if cyc_path.exists():
        try:
            cyc_rows = json.loads(cyc_path.read_text(encoding="utf-8"))
        except Exception:
            cyc_rows = []
    if auto_fetch_global and stamps.stale("cyclical_status", cyc_rows):
        fetched_cyc = run_cyclical_sector_monitor(
            date=run_date,
            llm_client=active_llm,
            prev_cyclical_path=topdown_dir / "cyclical_status.json",
            valuations_path=topdown_dir / "valuations.json",
            debug=debug,
        )
        if not fetched_cyc:
            _warn_stale("cyclical_status", cyc_rows)
        else:
            cyc_rows = fetched_cyc
            if not dry_run:
                cyc_path.write_text(json.dumps(cyc_rows, ensure_ascii=False, indent=2), encoding="utf-8")
                stamps.mark("cyclical_status")

    # 2.5 Polymarket 世界级事件前瞻预案 + Stage 40 概率拐点与双确认防守
    pm_path = topdown_dir / "polymarket_plans.json"
    pm_plans: List[Dict[str, Any]] = []
    if pm_path.exists():
        try:
            pm_plans = json.loads(pm_path.read_text(encoding="utf-8"))
        except Exception:
            pm_plans = []
    pm_refreshed = False
    if auto_fetch_global and stamps.stale("polymarket_plans", pm_plans):
        fetched_pm = PolymarketWorldRadar().build_scenario_plans(
            date=run_date,
            llm_client=active_llm,
            debug=debug,
        )
        if fetched_pm:
            pm_plans, pm_refreshed = fetched_pm, True
        else:
            _warn_stale("polymarket_plans", pm_plans)

    pm_inflections = evaluate_polymarket_inflections(
        pm_plans,
        topdown_dir / "polymarket_history.json",
        date=run_date,
        persist=not dry_run,
    )
    if pm_plans and not dry_run:
        pm_path.write_text(json.dumps(pm_plans, ensure_ascii=False, indent=2), encoding="utf-8")
        if pm_refreshed:
            stamps.mark("polymarket_plans")

    down_themes = {
        e.theme.value for e in trigger_events if getattr(e, "direction", "") == "DOWN"
    }
    for a in chain_analyses:
        t_val = getattr(a.theme, "value", str(a.theme))
        if "涨跌 -" in (getattr(a, "trigger_detail", "") or ""):
            down_themes.add(t_val)
    defense_themes = {
        t for t in pm_inflections.get("active_high_risk_themes", {}) if t in down_themes
    }

    if debug:
        print(
            f"[DEBUG] data_root={root} | run_date={run_date} | sentiment_up={breadth.up_count} "
            f"| klines_bars={len(bars_by_code)} | universe={len(universe)} "
            f"| chain_analyses={len(chain_analyses)} | domestic_audits={len(domestic_audits)}",
            file=sys.stderr,
        )

    summary = run(
        date=run_date,
        data_dir=topdown_dir,
        breadth=breadth,
        bars_by_code=bars_by_code,
        domestic_snapshots=snaps_by_code,
        domestic_audits=domestic_audits,
        universe=universe,
        chain_analyses=chain_analyses,
        total_capital=total_capital,
        dry_run=dry_run,
    )

    # 3. 同步刷新 Stage 8 分级关注池 (auto_pool.json) 供前端看板直接展示
    store = TopDownStateStore(data_dir=topdown_dir)
    pool_mgr = AutoPoolManager()
    prev_entries = pool_mgr.load_previous_entries(topdown_dir / "auto_pool.json")
    pool_snap = pool_mgr.refresh_pool(
        date=run_date,
        previous_entries=prev_entries,
        positions=store.load_positions(),
        universe=universe,
        chain_analyses=pool_analyses,
        domestic_snapshots=snaps_by_code,
        cyclical_status=cyc_rows,
    )
    # ST/退市风险排雷：若本地 valuations.json 已标记 st_risk_level == "HIGH"，禁止入 focus_waiting 与买点预案
    val_map_local = load_valuations_map(topdown_dir / "valuations.json")
    st_high_codes = {
        c for c, v in val_map_local.items()
        if isinstance(v, dict) and v.get("st_risk_level") == "HIGH"
    }
    if st_high_codes:
        pool_snap.focus_waiting = [e for e in pool_snap.focus_waiting if e.code not in st_high_codes]
        if not dry_run:
            cur_plans = store.load_pending_plans()
            safe_plans = [p for p in cur_plans if p.code not in st_high_codes]
            if len(safe_plans) != len(cur_plans):
                store.save_pending_plans(safe_plans)

    if not dry_run:
        pool_mgr.save_snapshot(pool_snap, topdown_dir / "auto_pool.json")
        saved_sessions = save_llm_sessions_to_disk(
            session_root=topdown_dir / "llm_session",
            date=run_date,
            llm_client=active_llm,
            universe=universe,
            chain_analyses=chain_analyses,
        )
        if debug and saved_sessions:
            print(
                f"[DEBUG] LLM 会话日志已保存: {topdown_dir / 'llm_session' / run_date} ({saved_sessions} 个 .txt.gz)",
                file=sys.stderr,
            )

        # 自动增量补算缺失或非当日的标的估值（已算过的同日股票直接复用，无需额外配置定时任务）
        try:
            run_valuation_daily(
                data_dir=root,
                date=run_date,
                incremental_only=True,
                debug=debug,
            )
        except Exception as exc:
            if debug:
                print(f"[WARN] 增量估值补算失败(不影响主流程): {exc}", file=sys.stderr)

    payload = summary_to_api_payload(summary)
    blocked_by_defense = 0
    tightened_positions: List[str] = []

    if not dry_run:
        sections: List[str] = []
        if defense_themes:
            # 双确认防守：拦截受损主题的新买点预案，并收紧该主题已有持仓止损线至 <= 4%
            theme_by_code = {e.code: e.theme for e in (pool_snap.focus_waiting + pool_snap.held_protected)}
            cur_plans = store.load_pending_plans()
            kept_plans = [p for p in cur_plans if theme_by_code.get(p.code, "") not in defense_themes]
            blocked_by_defense = len(cur_plans) - len(kept_plans)
            if blocked_by_defense > 0:
                store.save_pending_plans(kept_plans)
                payload["next_day_plans_created"] = max(0, payload.get("next_day_plans_created", 0) - blocked_by_defense)

            cur_positions = store.load_positions()
            pos_changed = False
            for pos in cur_positions:
                if theme_by_code.get(pos.code, "") in defense_themes and pos.effective_stop_loss_pct > 4.0:
                    pos.effective_stop_loss_pct = 4.0
                    tightened_positions.append(f"{pos.name}({pos.code})")
                    pos_changed = True
            if pos_changed:
                store.save_positions(cur_positions)

        sections: List[str] = []
        # 1) 全局闸门状态切换检测
        regime_file = topdown_dir / "last_regime.json"
        prev_regime = ""
        if regime_file.exists():
            try:
                prev_regime = str(json.loads(regime_file.read_text(encoding="utf-8")).get("regime") or "")
            except Exception:
                prev_regime = ""
        cur_regime = str(payload.get("regime") or "")
        regime_file.write_text(json.dumps({"date": run_date, "regime": cur_regime}, ensure_ascii=False), encoding="utf-8")
        if prev_regime and cur_regime and prev_regime != cur_regime:
            sections.append(f"⚠️ 全局闸门切换: {prev_regime} → {cur_regime}")

        # 2) 次日买点预案与当日 T+1 成交/止损/跌停锁死
        trade_parts: List[str] = []
        if payload.get("next_day_plans_created", 0) > 0:
            plans = store.load_pending_plans()
            plan_txt = "、".join(f"{p.name}({p.code}, ¥{int(p.target_amount)})" for p in plans[:5])
            trade_parts.append(f"次日待执行预案 {payload['next_day_plans_created']} 笔: {plan_txt}")
        if payload.get("buy", 0) > 0:
            trade_parts.append(f"今日模拟建仓 {payload['buy']} 笔")
        if payload.get("sell", 0) > 0:
            trade_parts.append(f"今日止损/清仓 {payload['sell']} 笔")
        if payload.get("sell_locked_limit_down", 0) > 0:
            trade_parts.append(f"❗跌停锁死未卖出 {payload['sell_locked_limit_down']} 笔")
        if trade_parts:
            sections.append("📌 交易与风控动作:\n  " + "\n  ".join(trade_parts))

        # 3) 海外风向标重大异动 + 重点关注池当日新增标的
        if chain_analyses:
            chain_txt = "、".join(
                f"{getattr(a.theme, 'value', a.theme)}({getattr(a.expectation_gap, 'value', a.expectation_gap)})"
                for a in chain_analyses[:5]
            )
            sections.append(f"🌐 海外风向标异动({len(chain_analyses)}): {chain_txt}")

        prev_focus_codes = {e.code for e in prev_entries if e.focus_status == "WAITING_TRIGGER"}
        new_focus = [e for e in pool_snap.focus_waiting if e.code not in prev_focus_codes]
        if new_focus:
            focus_txt = "、".join(
                f"{e.name}({e.code}/{'卡脖子' if e.is_bottleneck else e.sub_sector}/{e.horizon_tier})"
                for e in new_focus[:6]
            )
            sections.append(f"🎯 重点关注池新增({len(new_focus)}): {focus_txt}")

        prev_all_codes = {e.code for e in prev_entries}
        wl_all = [
            e
            for tier_list in (pool_snap.watchlist_by_horizon or {}).values()
            for e in (tier_list or [])
            if e.code not in prev_all_codes
        ]
        if wl_all:
            wl_txt = "、".join(
                f"{e.name}({e.code}/{e.sub_sector}/{e.weinstein_stage_label or ('阶段' + str(e.weinstein_stage))})"
                for e in wl_all[:6]
            )
            sections.append(f"📋 常规观察池新增({len(wl_all)}): {wl_txt}")

        if pm_inflections.get("escalated"):
            esc_txt = "、".join(
                f"{x['title']}({x['prob']*100:.1f}%)" for x in pm_inflections["escalated"]
            )
            sections.append(f"🚨 Polymarket 风险拐点预警: {esc_txt}")
        if pm_inflections.get("cleared"):
            clr_txt = "、".join(
                f"{x['title']}({x['prob']*100:.1f}%)" for x in pm_inflections["cleared"]
            )
            sections.append(f"✅ Polymarket 风险警报解除(<3%): {clr_txt}")
        if defense_themes:
            def_txt = "、".join(sorted(defense_themes))
            extra = []
            if blocked_by_defense:
                extra.append(f"拦截新买点 {blocked_by_defense} 笔")
            if tightened_positions:
                extra.append(f"收紧止损至4%: {','.join(tightened_positions)}")
            sections.append(f"🛡️ 双确认防守({def_txt}): " + ("；".join(extra) if extra else "已进入防守观察"))

        if sections:
            msg = f"【TopDown 盘后战报 · {run_date}】闸门: {cur_regime}\n" + "\n".join(sections)
            notify_deltachat(msg, debug=debug)

    return payload


def main(argv: Optional[List[str]] = None) -> Dict[str, Any]:
    parser = argparse.ArgumentParser(description="Run Top-Down AIStock4A daily pipeline")
    parser.add_argument("--date", default=None, help="Target trading date YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Preview without persisting state")
    parser.add_argument("--total-capital", type=float, default=600_000.0, help="Total simulation capital")
    parser.add_argument("--data-root", default=None, help="Override data root directory")
    parser.add_argument("--debug", action="store_true", help="Print debug diagnostics to stderr")
    parser.add_argument("--force", action="store_true", help="Force re-fetching global signals and LLM analysis")
    args = parser.parse_args(argv)

    payload = run_from_disk(
        date=args.date,
        data_root=Path(args.data_root) if args.data_root else None,
        total_capital=args.total_capital,
        dry_run=args.dry_run,
        debug=args.debug,
        force=args.force,
    )
    print(json.dumps(payload, ensure_ascii=False))
    return payload


if __name__ == "__main__":
    main()
