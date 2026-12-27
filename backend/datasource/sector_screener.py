"""热度板块内选股：指数成分 → 硬排雷和打分(复用三赛道) → 板块内质量/性价比排名 → AI 只审有变化的。"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

from datasource.composite_screener import _classify_track, run_composite_screener
from datasource.global_market_fetcher import OpenAICompatibleLLMClient, normalize_ashare_code
from datasource.market_screener import _load_or_fetch_snapshot_list
from datasource.quality_screener import QUALITY_SYSTEM_PROMPT, QualityCheckOutput
from datasource.sector_heat import CONFIG
from datasource.stock_risk_news import search_stock_risk_news
from datasource.valuation_engine import fetch_eastmoney_risk_notices, fetch_financial_reports

REJECT = ("淘汰", "伪增长")


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _fetch_csindex(index: str):
    """返回 (指数名称, [代码])。中证官网没有的指数(如国证 980xxx)会抛错。"""
    import akshare as ak

    df = ak.index_stock_cons_csindex(symbol=index)
    return str(df["指数名称"].iloc[0]), [str(x).zfill(6) for x in df["成分券代码"]]


def members(root: Path, sector: str, cfg: dict, cons_fn=None) -> list:
    """成分股缓存 30 天。指数名称与板块对不上就报错，防止代码配错。"""
    index, keyword = cfg["index"][sector]
    path = root / "topdown" / "index_cons" / f"{index}.json"
    cached = _read(path, {})
    if not cached or time.time() - cached.get("ts", 0) > 30 * 86400:
        try:
            name, codes = (cons_fn or _fetch_csindex)(index)
            cached = {"ts": time.time(), "name": name, "codes": codes}
            _write(path, cached)
        except Exception:
            if not cached:
                raise
    if keyword not in cached["name"]:
        raise ValueError(f"指数 {index} 返回名称为“{cached['name']}”，与板块“{sector}”不符")
    return [c for c in (normalize_ashare_code(x) for x in cached["codes"]) if c]


def _prefilter(min_mv: float):
    """只去掉 ST、小市值、无成交、亏损和负净资产；不排除金融，不设 PE 上限。"""
    def run(rows):
        out = []
        for r in rows:
            name = str(r.get("name") or "")
            if "ST" in name.upper() or "退" in name or float(r.get("total_mv_yi") or 0) < min_mv:
                continue
            if float(r.get("pe_ttm") or 0) <= 0 or float(r.get("pb") or 0) <= 0:
                continue
            item = dict(r, track=_classify_track(r))
            item["implied_roe_pct"] = round(float(r["pb"]) / float(r["pe_ttm"]) * 100, 2)
            out.append(item)
        return out
    return run


def _progress(fetch, sector: str):
    done = [0]

    def run(code):
        done[0] += 1
        if done[0] % 10 == 0:
            print(f"[板块] {sector}: 已处理 {done[0]} 只", flush=True)
        return fetch(code)
    return run


def rank_in_sector(items: list, top_pct: float, limit: int) -> list:
    """质量分、性价比分都在板块内前 top_pct 的股票。"""
    n = len(items)
    if not n:
        return []
    keep = max(1, round(n * top_pct))
    q_cut = sorted((x["quality_score"] for x in items), reverse=True)[keep - 1]
    v_cut = sorted((x["value_score"] for x in items), reverse=True)[keep - 1]
    both = [x for x in items if x["quality_score"] >= q_cut and x["value_score"] >= v_cut]
    both.sort(key=lambda x: x["quality_score"] + x["value_score"], reverse=True)
    return both[:limit]


def _fingerprint(report_date: str, notices: list) -> str:
    return hashlib.sha1(json.dumps([report_date, notices], ensure_ascii=False).encode()).hexdigest()


def review(root: Path, picks: list, cfg: dict, *, llm=None, notice_fn=None, news_fn=None) -> dict:
    """只把新股票、财报或公告有变化、结论过期的送 AI，合并成一次请求。"""
    path = root / "topdown" / "sector_ai_cache.json"
    cache = _read(path, {})
    todo = []
    for it in picks:
        try:
            raw = (notice_fn or fetch_eastmoney_risk_notices)(it["code"]) or []
        except Exception:
            raw = []
        notices = sorted(f"[{n.get('date','')}] {n.get('title','')}" for n in raw[:5])
        old = cache.get(it["code"])
        if old and not notices:  # 公告取不到时沿用上次的，避免反复重审
            notices = old.get("notices", [])
        fp = _fingerprint(it.get("report_date", ""), notices)
        fresh = old and old["fp"] == fp and time.time() - old["ts"] < cfg["ai_ttl_days"] * 86400
        if not fresh:
            todo.append((it, fp, notices))
    stats = {"reused": len(picks) - len(todo), "sent": 0, "warning": ""}
    todo = todo[: cfg["ai_daily_cap"]]
    llm = llm or OpenAICompatibleLLMClient()
    if todo and not llm.available:
        stats["warning"] = "未配置 LLM_API_KEY，新股票未经AI复核"
    elif todo:
        ctx = []
        for it, _, notices in todo:
            try:
                news = (news_fn or search_stock_risk_news)(it["name"], max_results=3)
            except Exception:
                news = []
            ctx.append({**{k: v for k, v in it.items() if k not in ("ai", "grid_note")},
                        "recent_notices": notices, "news_snippets": [s[:200] for s in news]})
        try:
            stats["sent"] = len(ctx)
            out = QualityCheckOutput.model_validate_json(
                llm.chat_json(QUALITY_SYSTEM_PROMPT, json.dumps({"candidates": ctx}, ensure_ascii=False)))
            verdicts = {normalize_ashare_code(x.code): x for x in out.items}
            for it, fp, notices in todo:
                v = verdicts.get(it["code"])
                if v:
                    cache[it["code"]] = {"fp": fp, "ts": time.time(), "notices": notices,
                                         "quality_tier": v.quality_tier, "moat_logic": v.moat_logic,
                                         "profit_purity": v.profit_purity}
            _write(path, cache)
        except Exception as exc:
            stats["warning"] = f"AI复核失败: {str(exc)[:120]}"
    changed = {it["code"] for it, _, _ in todo} if stats["warning"] else set()
    for it in picks:
        hit = cache.get(it["code"])
        if hit and it["code"] not in changed:
            it["ai"] = {k: hit[k] for k in ("quality_tier", "moat_logic", "profit_purity")}
    return stats


def run_sector_screener(data_root: Path, *, use_llm: bool = True, config: Path = CONFIG, cons_fn=None,
                        snapshot_fn=None, evaluator_fn=None, financial_fetcher=None, **review_kw) -> dict:
    root = Path(data_root)
    cfg = json.loads(Path(config).read_text(encoding="utf-8"))
    pick = cfg["pick"]
    heat = _read(root / "topdown" / "sector_heat.json", None)
    if not heat:
        raise RuntimeError("没有 sector_heat.json，先运行 jobs.sector_heat_job")
    hot = [s for s in heat["sectors"] if s["state"] in pick["states"]]
    snapshot = (snapshot_fn or (lambda: _load_or_fetch_snapshot_list(root, None, min_amount_yi=0.3)))()
    by_code = {r["code"]: r for r in snapshot}
    sectors, problems = [], []
    for s in hot:
        try:
            rows = [by_code[c] for c in members(root, s["name"], cfg, cons_fn) if c in by_code]
        except Exception as exc:
            problems.append(f"{s['name']}: {type(exc).__name__}: {str(exc)[:100]}")
            continue
        print(f"[板块] {s['name']}: 成分 {len(rows)} 只", flush=True)
        res = run_composite_screener(
            data_root=None, snapshot_list_fetcher=lambda r=rows: r, prefilter_fn=_prefilter(pick["min_mv_yi"]),
            use_llm=False, top_llm=10000, max_per_industry=0,
            evaluator_fn=evaluator_fn,
            financial_fetcher=_progress(financial_fetcher or fetch_financial_reports, s["name"]))
        passed = res["items"]
        chosen = rank_in_sector(passed, pick["top_pct"], pick["per_sector"])
        for it in chosen:
            reps = (financial_fetcher or fetch_financial_reports)(it["code"]) or []
            it["sector"], it["report_date"] = s["name"], str(reps[0].get("report_date", ""))[:10] if reps else ""
        sectors.append({"name": s["name"], "heat": s["heat"], "days_in": s["days_in"],
                        "members": len(rows), "passed": len(passed), "picks": chosen})
    picks = list({it["code"]: it for s in sectors for it in s["picks"]}.values())
    stats = review(root, picks, pick, **review_kw) if use_llm and picks else {"reused": 0, "sent": 0, "warning": ""}
    verdict = {it["code"]: it.get("ai") for it in picks}
    for s in sectors:
        for it in s["picks"]:
            it["ai"] = verdict.get(it["code"])
        s["picks"] = [it for it in s["picks"] if (it["ai"] or {}).get("quality_tier") not in REJECT]
    warning = "; ".join(filter(None, [stats["warning"]] + problems))
    if problems:
        print(f"[WARN] 板块选股跳过: {problems}", file=sys.stderr)
    result = {"asof": heat["asof"], "sectors": sectors, "count": sum(len(s["picks"]) for s in sectors),
              "ai_sent": stats["sent"], "ai_reused": stats["reused"], "warning": warning}
    _write(root / "topdown" / "sector_picks.json", result)
    return result
