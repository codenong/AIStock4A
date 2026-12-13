"""
Stage 2B: 国内新闻与 #rumors 小作文反向风控模块 (防迷魂药警报器)
在 A 股，国内小作文漫天飞往往对应一致预期狂热期或派发期，而非买点。
本模块将国内新闻与小作文转化为两类反向风控信号：
1. overheat_alert (迷魂药/过热警报): 全网一致看多 + 高位放量滞涨 -> 禁止追买，收紧止盈。
2. regulatory_cooling (监管降温): 严重异动停牌提示、问询函、行业整顿 -> 禁止新开仓，触发减仓预警。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

from engines.regime_gate import MarketRegime, RegimeDecision


class DomesticSentimentAudit(BaseModel):
    theme: str = Field(..., description="关联主线或板块名称")
    rumor_density: Literal["稀疏", "升温", "全网刷屏"]
    consensus_tone: Literal["分歧较大", "偏多", "一致狂热看多", "恐慌悲观"]
    sector_high_stagnation: bool = Field(
        default=False, description="对应板块是否已出现高位放巨量滞涨或高开低走"
    )
    regulatory_cooling: bool = Field(
        default=False, description="是否出现监管降温信号（异动停牌提示、问询函、窗口指导、行业整顿）"
    )
    cooling_evidence: List[str] = Field(default_factory=list)
    overheat_evidence: List[str] = Field(default_factory=list)

    @property
    def is_overheat_trap(self) -> bool:
        """迷魂药陷阱：小作文全网刷屏 + 一致狂热看多 + 伴随高位滞涨。"""
        return (
            self.rumor_density == "全网刷屏"
            and self.consensus_tone == "一致狂热看多"
            and self.sector_high_stagnation
        )


DOMESTIC_AUDIT_SYSTEM_PROMPT = """你是一位专门负责 A 股“反情绪陷阱与监管排雷”的风控审计员。
记住：国内媒体与“小作文”漫天飞时，往往是先知资金派发或制造接力陷阱的“迷魂药”，绝不能当成追高买入的理由。
请结合输入的【国内新闻与小作文摘要】及【板块近期涨跌/量能状态】，客观输出 JSON 审计结果：
1. 判断 rumor_density（稀疏 / 升温 / 全网刷屏）与 consensus_tone（是否一致狂热看多）。
2. 检查是否存在监管降温信号（如严重异动停牌提示、交易所问询、行业整顿或窗口指导）。
3. 只输出合法 JSON，不要包含 Markdown 代码块或多余文字。"""


def build_domestic_audit_prompt(
    theme: str,
    domestic_headlines: List[str],
    rumor_items: List[str],
    sector_high_stagnation: bool,
) -> str:
    news_txt = "\n".join(f"- {x}" for x in domestic_headlines) if domestic_headlines else "- （无）"
    rumor_txt = "\n".join(f"- {x}" for x in rumor_items) if rumor_items else "- （无）"
    schema = json.dumps(DomesticSentimentAudit.model_json_schema(), ensure_ascii=False, indent=2)
    return f"""【审计主线】{theme}
【板块盘口是否已出现高位放量滞涨】{sector_high_stagnation}

【国内财经新闻】
{news_txt}

【近期市场小作文 (#rumors)】
{rumor_txt}

【输出 JSON Schema】
{schema}
"""


@dataclass
class ThemeGateStatus:
    theme: str
    allow_new_buy: bool
    tighten_trailing_stop: bool
    reasons: List[str] = field(default_factory=list)


def combine_regime_and_sentiment(
    regime_decision: RegimeDecision,
    audits: List[DomesticSentimentAudit],
) -> Dict[str, ThemeGateStatus]:
    """
    将全局“疯狗市”闸门与各主线的国内防迷魂药审计合并，
    输出每个主线最终的准入权限。
    """
    results: Dict[str, ThemeGateStatus] = {}
    for audit in audits:
        reasons: List[str] = []
        allow_buy = regime_decision.allow_new_buy
        tighten_stop = regime_decision.regime == MarketRegime.CRASH_FRENZY

        if not regime_decision.allow_new_buy:
            reasons.append(f"全局闸门处于 {regime_decision.regime.value}，一票否决买入")

        if audit.regulatory_cooling:
            allow_buy = False
            tighten_stop = True
            reasons.append(f"触发监管降温预警: {', '.join(audit.cooling_evidence) or '监管/停牌风险'}")

        if audit.is_overheat_trap:
            allow_buy = False
            tighten_stop = True
            reasons.append(
                f"触发“迷魂药”过热陷阱（小作文{audit.rumor_density}+一致狂热+高位滞涨），禁止追高并收紧止盈"
            )

        if allow_buy and not reasons:
            reasons.append("全局闸门与国内舆情审计均通过")

        results[audit.theme] = ThemeGateStatus(
            theme=audit.theme,
            allow_new_buy=allow_buy,
            tighten_trailing_stop=tighten_stop,
            reasons=reasons,
        )
    return results
