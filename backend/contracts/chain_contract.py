"""
Stage 1B: AI 产业链传导契约与 Prompt 模板 (Chain Analysis Contract & Prompt)
强约束 AI 输出“预期差定性 -> 产业链上中下游及卡脖子环节 -> 短中长周期评估 -> 证伪条件”，
严禁 AI 自由发挥或凭空编造 A 股股票代码。
"""

from __future__ import annotations

import json
from enum import Enum
from typing import List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

from datasource.global_signals import GlobalTheme, GlobalTriggerEvent


class ImpactHorizon(str, Enum):
    SHORT = "short"    # 1天~2周：情绪与风险溢价脉冲
    MID = "mid"        # 1~6个月：订单、涨价与景气度验证
    LONG = "long"      # 6个月~3年：产业周期与格局重塑


class ChainLinkImpact(BaseModel):
    stage: Literal["上游资源与核心设备", "中游制造与研发", "下游应用与运营", "替代品与受损方"]
    sub_sector: str = Field(..., description="标准化的细分行业/产业链环节标签，用于映射静态股票池")
    direction: Literal["利多", "利空", "分化"]
    mechanism: str = Field(..., min_length=6, description="具体传导机制（如：量增/价涨/成本降/风险溢价回落）")
    is_bottleneck: bool = Field(default=False, description="是否为产能或技术卡脖子环节（弹性最大）")
    primary_horizon: ImpactHorizon = Field(..., description="主导影响周期：short/mid/long")
    drive_type: Literal["情绪溢价", "涨价订单", "格局重塑"]
    confidence: Literal["高", "中", "低"]

    @field_validator("sub_sector")
    @classmethod
    def no_stock_codes(cls, v: str) -> str:
        # 防幻觉守卫：禁止 AI 在环节标签中夹带 6 位 A 股代码
        digits = "".join(ch for ch in v if ch.isdigit())
        if len(digits) >= 6:
            raise ValueError(f"sub_sector 不应包含股票代码: {v}")
        return v.strip()


class ChainAnalysisOutput(BaseModel):
    theme: GlobalTheme
    event_summary: str = Field(..., min_length=10)
    expectation_gap: Literal["新变量首次出现", "趋势超预期加速", "预期反转", "利好出尽/已知消化"]
    impact_source: Literal["供给端冲击", "需求端扩张", "风险溢价重估"]
    chain_impacts: List[ChainLinkImpact] = Field(..., min_length=1)
    falsification_signals: List[str] = Field(
        ..., min_length=1, description="后续若出现哪些信号则说明本逻辑证伪"
    )
    key_catalysts_ahead: List[str] = Field(
        default_factory=list, description="未来可跟踪的关键催化时间节点"
    )


# 供 Prompt 引用的标准化细分环节词典（与 chain_mapper.py 中的静态映射表严格对齐）
STANDARD_SUB_SECTORS = [
    "油气开采与油服",
    "油运与集运航运",
    "黄金与贵金属",
    "下游化工与航空",
    "特高压与电网变压器",
    "燃气轮机与发电设备",
    "光模块与CPO",
    "AI服务器与PCB",
    "先进制程半导体设备",
    "CXO与创新药出海",
    "基因编辑与精准医疗",
]


CHAIN_SYSTEM_PROMPT = """你是一位服务于 A 股趋势与事件驱动交易员的全球产业链研究员。
你的任务是根据【海外市场风向标异动】和【权威新闻摘要】，推演事件对全球产业链各环节的传导影响。

必须严格遵守以下原则：
1. 股价永远领先于新闻。如果市场已大涨后才出利好，需诚实评估是否属于“利好出尽/已知消化”。
2. 必须覆盖“上游资源与核心设备 -> 中游制造与研发 -> 下游应用与运营 -> 替代品与受损方”全景视角，并明确指出“卡脖子环节”。
3. 严禁输出任何 A 股公司名称或股票代码！sub_sector 必须从系统给定的标准细分环节列表中选取。
4. 必须给出明确的“证伪条件（Pre-mortem）”，说明未来出现什么反向信号时该逻辑失效。
5. 只输出合法的 JSON，不要包含 Markdown 代码块或多余解释。"""


def build_chain_prompt(
    trigger: GlobalTriggerEvent,
    news_snippets: List[str],
    allowed_sub_sectors: Optional[List[str]] = None,
) -> str:
    sectors = allowed_sub_sectors or STANDARD_SUB_SECTORS
    news_block = "\n".join(f"- {s}" for s in news_snippets) if news_snippets else "- （暂无明确新闻归因，处于不明朗期，请基于市场资产价格异动本身推演潜在预期变化）"

    schema_hint = json.dumps(ChainAnalysisOutput.model_json_schema(), ensure_ascii=False, indent=2)

    return f"""【海外市场风向标异动】
- 标的: {trigger.name} ({trigger.symbol})
- 所属主线: {trigger.theme.value}
- 日期: {trigger.date}
- 涨跌幅: {trigger.daily_return_pct:+.2f}% (方向: {trigger.direction})
- 触发依据: {"; ".join(trigger.trigger_reasons)}

【辅助新闻与先行信息】
{news_block}

【允许使用的标准细分环节 (sub_sector)】
{", ".join(sectors)}

【输出 JSON Schema 约束】
{schema_hint}
"""


def parse_and_validate_chain_output(raw_json_str: str) -> ChainAnalysisOutput:
    cleaned = raw_json_str.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
    return ChainAnalysisOutput.model_validate_json(cleaned)