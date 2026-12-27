"""
Stage 22: 分级政治/金融观察事件 + 每小时 Tavily 增量时间线推演
- 分级观察事件：
  - 长期 (long)：美国总统选举、议会选举、主要国家领导人选举/落选、局部战争爆发
  - 短期 (short)：美联储调息预期、美国非农数据
- 每小时增量检索 Tavily：自动去重，仅当出现新进展时，将【历史旧新闻 + 刚发生新进展】按时间线串联，
  沿用“自上而下（由大到小）”产业链分析框架重新评估预期变化。
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from contracts.chain_contract import (
    CHAIN_SYSTEM_PROMPT,
    ChainAnalysisOutput,
    build_chain_prompt,
    parse_and_validate_chain_output,
)
from datasource.global_market_fetcher import (
    OpenAICompatibleLLMClient,
    discover_ashare_candidates_via_llm,
)
from datasource.global_signals import GlobalTheme, GlobalTriggerEvent, search_global_news
from datasource.notifier import notify_deltachat


@dataclass(frozen=True)
class WatchEventSpec:
    event_id: str
    title: str
    horizon_tier: str  # "long" | "mid" | "short"
    category: str      # "政治格局" | "地缘冲突" | "金融宏观"
    theme: GlobalTheme
    query: str
    domains: List[str] = field(default_factory=lambda: ["reuters.com", "apnews.com", "ft.com", "bloomberg.com"])


TIERED_WATCH_EVENTS: List[WatchEventSpec] = [
    WatchEventSpec(
        event_id="us_presidential_election",
        title="美国总统选举",
        horizon_tier="long",
        category="政治格局",
        theme=GlobalTheme.GEOPOLITICS,
        query="US presidential election campaign polls policy",
    ),
    WatchEventSpec(
        event_id="congress_parliament_election",
        title="美国国会及主要国家议会选举",
        horizon_tier="long",
        category="政治格局",
        theme=GlobalTheme.GEOPOLITICS,
        query="US Congress midterm OR parliament election majority",
    ),
    WatchEventSpec(
        event_id="foreign_leader_election",
        title="主要国家领导人选举与政局更迭",
        horizon_tier="long",
        category="政治格局",
        theme=GlobalTheme.GEOPOLITICS,
        query="prime minister OR president election defeat coalition",
    ),
    WatchEventSpec(
        event_id="regional_war_outbreak",
        title="大国战争升级与能源航道咽喉冲击",
        horizon_tier="long",
        category="地缘冲突",
        theme=GlobalTheme.ENERGY_OIL,
        query="Strait of Hormuz blockade OR oil facility attack OR shipping chokepoint closure OR major power war escalation",
    ),
    WatchEventSpec(
        event_id="fed_rate_expectations",
        title="美联储调息预期 (FOMC)",
        horizon_tier="short",
        category="金融宏观",
        theme=GlobalTheme.GEOPOLITICS,
        query="Federal Reserve FOMC interest rate cut hike expectations",
    ),
    WatchEventSpec(
        event_id="us_nonfarm_payrolls",
        title="美国非农就业数据 (NFP)",
        horizon_tier="short",
        category="金融宏观",
        theme=GlobalTheme.GEOPOLITICS,
        query="US nonfarm payrolls jobs report unemployment rate",
    ),
    WatchEventSpec(
        event_id="biotech_gene_breakthrough",
        title="基因编辑与底层生物技术突破",
        horizon_tier="long",
        category="技术范式",
        theme=GlobalTheme.BIOPHARMA_GENE,
        query="CRISPR gene editing cell therapy breakthrough",
        domains=["endpts.com", "statnews.com", "nature.com", "fiercebiotech.com"],
    ),
    WatchEventSpec(
        event_id="fda_approval_biotech_bd",
        title="FDA 重磅审批与跨国药企 BD 交易",
        horizon_tier="mid",
        category="临床商业化",
        theme=GlobalTheme.BIOPHARMA_GENE,
        query="FDA approval Phase 3 clinical trial biotech licensing deal",
        domains=["endpts.com", "statnews.com", "fiercebiotech.com", "fiercepharma.com", "fda.gov"],
    ),
    WatchEventSpec(
        event_id="applied_physics_math_breakthrough",
        title="应用物理与计算数学工程突破",
        horizon_tier="long",
        category="工程物理与计算",
        theme=GlobalTheme.POWER_GRID,
        query="nuclear fusion OR superconductor OR quantum error correction breakthrough",
        domains=["nature.com", "science.org", "reuters.com", "ft.com"],
    ),
]


_EVENT_MATCH_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "us_presidential_election": ("presidential", "white house", "president election", "trump", "harris", "vance"),
    "congress_parliament_election": ("congress", "senate", "house of representatives", "midterm", "parliament"),
    "foreign_leader_election": ("prime minister", "chancellor", "coalition", "snap election", "opposition"),
    "regional_war_outbreak": ("hormuz", "blockade", "chokepoint", "red sea", "oil facility", "refinery", "lng", "tanker", "nato", "nuclear", "industrial supply", "major power"),
    "fed_rate_expectations": ("federal reserve", "fomc", "powell", "interest rate", "rate cut", "rate hike", "fed "),
    "us_nonfarm_payrolls": ("nonfarm", "payrolls", "unemployment", "jobs report", "labor market"),
    "biotech_gene_breakthrough": ("crispr", "gene editing", "gene therapy", "cell therapy", "base editing", "nature.com"),
    "fda_approval_biotech_bd": ("fda", "phase 3", "licensing", "biotech", "pharma", "endpts.com", "statnews.com", "fiercebiotech.com"),
    "applied_physics_math_breakthrough": ("nuclear fusion", "fusion energy", "superconductor", "quantum error", "quantum computing", "tokamak", "science.org"),
}

BATCH_WATCH_QUERY = (
    "(US presidential election OR US Congress parliament election OR prime minister election) "
    "OR (Strait of Hormuz blockade OR oil facility attack OR shipping chokepoint closure) "
    "OR (Federal Reserve FOMC rate cut OR US nonfarm payrolls) "
    "OR (CRISPR gene editing OR FDA approval Phase 3 biotech licensing) "
    "OR (nuclear fusion OR superconductor OR quantum error correction)"
)


def _match_watch_events(text: str, specs: List[WatchEventSpec]) -> List[WatchEventSpec]:
    low = f" {text.lower()} "
    matched: List[WatchEventSpec] = []
    for spec in specs:
        kws = _EVENT_MATCH_KEYWORDS.get(spec.event_id, ())
        if any(kw in low for kw in kws):
            matched.append(spec)
    return matched


def _extract_url_and_title(snippet: str) -> tuple[str, str]:
    m = re.match(r"^\[([^\]]*)\]\s*(.*)$", snippet.strip(), re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", snippet.strip()


class HourlyEventTimelineTracker:
    """管理分级观察事件的时间线历史、增量去重检索与串联推演。"""

    def __init__(self, store_path: Path) -> None:
        self.store_path = store_path

    def load_state(self) -> Dict[str, Any]:
        if not self.store_path.exists():
            return {"updated_at": "", "events": {}}
        try:
            return json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception:
            return {"updated_at": "", "events": {}}

    def save_state(self, state: Dict[str, Any]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def run_hourly_cycle(
        self,
        *,
        llm_client: Optional[OpenAICompatibleLLMClient] = None,
        search_fn: Optional[Callable[..., List[str]]] = None,
        max_events_per_run: Optional[int] = None,
        max_timeline_items: int = 12,
        force: bool = False,
        debug: bool = False,
    ) -> Dict[str, Any]:
        state = self.load_state()
        events_map: Dict[str, Any] = state.setdefault("events", {})
        llm = llm_client or OpenAICompatibleLLMClient()
        searcher = search_fn or search_global_news
        limit = max_events_per_run or int(os.getenv("HOURLY_WATCH_MAX_QUERIES", "9"))

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_date = now_iso[:10]
        checked = 0
        new_news_events = 0
        analyzed_events = 0
        notified_lines: List[str] = []
        high_value_gaps = {
            "结构性重估(难以一次充分定价)",
            "新变量首次出现",
            "趋势超预期加速",
            "预期反转",
        }

        specs = TIERED_WATCH_EVENTS[:limit]
        batch_mode = os.getenv("HOURLY_WATCH_BATCH_MODE", "1").strip().lower() not in ("0", "false", "no")
        snippets_by_event: Dict[str, List[str]] = {s.event_id: [] for s in specs}

        if batch_mode:
            merged_domains = ["reuters.com", "apnews.com", "ft.com", "bloomberg.com", "endpts.com", "statnews.com", "fiercebiotech.com", "nature.com", "science.org"]
            try:
                try:
                    batch_snippets = searcher(
                        BATCH_WATCH_QUERY,
                        theme=GlobalTheme.GEOPOLITICS,
                        override_domains=merged_domains,
                        max_results=12,
                    )
                except TypeError:
                    batch_snippets = searcher(
                        BATCH_WATCH_QUERY,
                        theme=GlobalTheme.GEOPOLITICS,
                        override_domains=merged_domains,
                    )
                for snip in batch_snippets:
                    matched_specs = _match_watch_events(snip, specs)
                    for ms in matched_specs:
                        snippets_by_event[ms.event_id].append(snip)
            except Exception as exc:
                if debug:
                    print(f"[WARN] 小时级合并检索失败: {exc}", file=sys.stderr)
        else:
            for spec in specs:
                try:
                    snippets_by_event[spec.event_id] = searcher(
                        spec.query, theme=spec.theme, override_domains=spec.domains
                    )
                except Exception as exc:
                    if debug:
                        print(f"[WARN] 小时级检索 {spec.title} 失败: {exc}", file=sys.stderr)

        for spec in specs:
            checked += 1
            rec = events_map.setdefault(
                spec.event_id,
                {
                    "event_id": spec.event_id,
                    "title": spec.title,
                    "horizon_tier": spec.horizon_tier,
                    "category": spec.category,
                    "theme": spec.theme.value,
                    "last_checked_at": "",
                    "seen_keys": [],
                    "timeline": [],
                    "latest_analysis": None,
                },
            )
            raw_snippets = snippets_by_event.get(spec.event_id, [])

            seen_list = list(rec.get("seen_keys") or [])  # 按先后顺序保存，截断时丢最旧的
            seen = set(seen_list)
            added: List[Dict[str, str]] = []
            for snip in raw_snippets:
                url, text = _extract_url_and_title(snip)
                dedup_key = url or text[:80]
                # 兼容旧数据：以前多行内容解析不出网址，用的是整段开头 80 字
                if not dedup_key or dedup_key in seen or snip.strip()[:80] in seen:
                    continue
                seen.add(dedup_key)
                seen_list.append(dedup_key)
                added.append({"timestamp": now_iso, "url": url, "summary": text, "is_new": True})

            rec["last_checked_at"] = now_iso
            rec["seen_keys"] = seen_list[-500:]

            if added:
                for old in rec["timeline"]:
                    old["is_new"] = False
                rec["timeline"].extend(added)
                rec["timeline"] = rec["timeline"][-max_timeline_items:]
                new_news_events += 1

            should_analyze = bool(added) or ((force or rec.get("pending_analysis")) and bool(rec["timeline"]))
            if added:
                rec["pending_analysis"] = True  # 分析成功后才清除，失败或没开AI下次补做
            if should_analyze and llm.available:
                timeline_lines = [
                    f"[{idx}] ({item['timestamp']}){' [最新发生]' if item.get('is_new') else ' [历史旧闻]'} {item['summary']}"
                    for idx, item in enumerate(rec["timeline"], 1)
                ]
                trig = GlobalTriggerEvent(
                    symbol=f"WATCH:{spec.event_id}",
                    name=f"分级观察({spec.horizon_tier}): {spec.title}",
                    theme=spec.theme,
                    date=now_date,
                    close=1.0,
                    daily_return_pct=0.0,
                    range_vs_atr=1.0,
                    vol_ratio=1.0,
                    direction="UP",
                    trigger_reasons=[
                        f"事件分级={spec.horizon_tier} ({spec.category})",
                        f"本轮新增 {len(added)} 条新闻，时间线共 {len(rec['timeline'])} 条",
                    ],
                    strength_score=80.0 if spec.horizon_tier == "long" else 60.0,
                    suggested_queries=[spec.query],
                )
                war_rule = (
                    "\n【战争过滤特别指令】若新闻仅涉及局部摩擦或长期胶着消耗（如常规交火/拉锯，未实质封锁霍尔木兹海峡或切断能源/工业供应链），"
                    "必须将 expectation_gap 判为『利好出尽/已知消化』；唯有大国实质卷入且冲击世界格局、能源命脉（如霍尔木兹海峡封锁）、"
                    "航运咽喉或核心工业供应链时，才可判为『结构性重估(难以一次充分定价)』或『趋势超预期加速』。"
                    if spec.event_id == "regional_war_outbreak"
                    else ""
                )
                prompt = (
                    f"【时间线连续推演模式｜事件分级：{spec.horizon_tier}｜类别：{spec.category}】{war_rule}\n"
                    f"请严格按【边际预期差优先原则】对比下面的【历史旧闻】与【最新发生】：\n"
                    f"1) 若【最新发生】属于全新重大变量，或使已发生事件出现足以改写市场原有定价的大级别拐点/二阶冲击，"
                    f"才判为『新变量首次出现』『趋势超预期加速』『预期反转』或『结构性重估(难以一次充分定价)』并更新产业链推演；\n"
                    f"2) 若【最新发生】只是已知老事件的常规延续、重复表态或影响很小的微调（没有新的大预期差），"
                    f"必须直接判为『利好出尽/已知消化』，不要过度解读。\n\n"
                    + build_chain_prompt(trig, timeline_lines)
                )
                try:
                    if hasattr(llm, "chat_and_validate"):
                        parsed: ChainAnalysisOutput = llm.chat_and_validate(
                            CHAIN_SYSTEM_PROMPT,
                            prompt,
                            parse_and_validate_chain_output,
                            max_retries=2,
                            tag=f"hourly:{spec.horizon_tier}:{spec.event_id}",
                        )
                    else:
                        parsed = parse_and_validate_chain_output(llm.chat_json(CHAIN_SYSTEM_PROMPT, prompt))
                    parsed.trigger_detail = f"整点观察({spec.horizon_tier}): {spec.title} | 新增 {len(added)} 条"
                    parsed.source_news = [
                        {
                            "title": (item.get("summary") or "")[:90],
                            "url": item.get("url") or "",
                            "snippet": (item.get("summary") or "")[:200],
                        }
                        for item in rec["timeline"][-5:]
                    ]
                    rec["latest_analysis"] = parsed.model_dump(mode="json")
                    had_new = bool(rec.get("pending_analysis"))  # 本次分析里是否含未分析过的新消息
                    rec["pending_analysis"] = False
                    analyzed_events += 1
                    gap_str = getattr(parsed.expectation_gap, "value", str(parsed.expectation_gap))
                    if had_new and gap_str in high_value_gaps:
                        impacts_txt = "、".join(
                            f"{imp.sub_sector}({imp.direction}/{imp.primary_horizon.value})"
                            for imp in (parsed.chain_impacts or [])[:4]
                        )
                        mapped_stocks = []
                        try:
                            mapped_stocks = discover_ashare_candidates_via_llm(
                                [parsed],
                                llm_client=llm,
                                max_sub_sectors=6,
                            )
                        except Exception as map_exc:
                            print(f"[WARN] 整点观察个股映射 {spec.title} 失败: {map_exc}", file=sys.stderr)

                        rec["latest_mapped_stocks"] = [
                            {
                                "code": c.code,
                                "name": c.name,
                                "sub_sectors": c.sub_sectors,
                                "impact_direction": getattr(c, "impact_direction", "利多"),
                                "impact_reason": getattr(c, "impact_reason", ""),
                            }
                            for c in mapped_stocks
                        ]
                        bulls = [c for c in mapped_stocks if getattr(c, "impact_direction", "利多") != "利空"]
                        bears = [c for c in mapped_stocks if getattr(c, "impact_direction", "利多") == "利空"]
                        bull_txt = "、".join(f"{c.name}({c.code})" for c in bulls[:6])
                        bear_txt = "、".join(f"{c.name}({c.code})" for c in bears[:4])

                        lines_block = [
                            f"• [{spec.horizon_tier}] {spec.title}｜{gap_str}",
                            f"  摘要: {parsed.event_summary}",
                            f"  传导: {impacts_txt or '待映射'}",
                        ]
                        if bull_txt:
                            lines_block.append(f"  多头关联: {bull_txt}")
                        if bear_txt:
                            lines_block.append(f"  利空/承压: {bear_txt}")
                        notified_lines.append("\n".join(lines_block))
                except Exception as exc:
                    print(f"[WARN] 时间线推演 {spec.title} 失败: {exc}", file=sys.stderr)

        state["updated_at"] = now_iso
        self.save_state(state)
        if notified_lines:
            msg = f"【整点观察新进展重估】{now_iso}\n" + "\n".join(notified_lines)
            notify_deltachat(msg, debug=debug)
        if debug:
            print(
                f"[DEBUG] 小时级观察事件巡检完成: 检查 {checked} 项 | 发现新进展 {new_news_events} 项 | 触发时间线重估 {analyzed_events} 项",
                file=sys.stderr,
            )
        return {
            "ok": True,
            "updated_at": now_iso,
            "checked": checked,
            "new_news_events": new_news_events,
            "analyzed_events": analyzed_events,
        }
