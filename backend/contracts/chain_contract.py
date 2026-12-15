"""
Stage 1B: AI 产业链传导契约与 Prompt 模板 (Chain Analysis Contract & Prompt)
强约束 AI 输出“预期差定性 -> 产业链上中下游及卡脖子环节 -> 短中长周期评估 -> 证伪条件”，
严禁 AI 自由发挥或凭空编造 A 股股票代码。
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

from datasource.global_signals import GlobalTheme, GlobalTriggerEvent


class ImpactHorizon(str, Enum):
    SHORT = "short"    # 短期：仅影响数天~数周的情绪脉冲、单次数据预期差或短暂扰动
    MID = "mid"        # 中期：改变区域政治、特定供应链或行业半年~1年景气周期（如抓捕马杜罗级区域政变、阶段性关税）
    LONG = "long"      # 长期：重塑世界秩序、能源版图、生产力范式或底层技术曲线（如俄乌冲突、ChatGPT首发、美伊大战、基因编辑突破），市场不可能一次充分定价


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


class CyclicalSupplyDemandCheck(BaseModel):
    sub_sector: str = Field(..., description="强周期细分行业，如油运与集运航运、船舶制造与海工、畜禽养殖与生猪、下游化工与航空")
    supply_cycle_stage: Literal["深度出清", "温和去化", "平衡震荡", "扩产拥挤"]
    demand_saturation: Literal["需求匮乏/刚性回补", "需求温和复苏", "需求饱和/过剩"]
    cyclical_verdict: str = Field(..., min_length=6, description="结合供给出清与当前需求饱和度的周期综合结论")


class ChainAnalysisOutput(BaseModel):
    theme: GlobalTheme
    source_type: str = Field(default="market_trigger", description="market_trigger | polymarket_scenario")
    event_summary: str = Field(..., min_length=10)
    expectation_gap: Literal["结构性重估(难以一次充分定价)", "新变量首次出现", "趋势超预期加速", "预期反转", "利好出尽/已知消化"]
    impact_source: Literal["供给端冲击", "需求端扩张", "风险溢价重估"]
    chain_impacts: List[ChainLinkImpact] = Field(..., min_length=1)
    cyclical_assessments: List[CyclicalSupplyDemandCheck] = Field(
        default_factory=list,
        description="若涉及航运、造船、养殖、化工等强周期行业，必须给出供给拥挤/出清与当前需求饱和度交叉评估",
    )
    falsification_signals: List[str] = Field(
        ..., min_length=1, description="后续若出现哪些信号则说明本逻辑证伪"
    )
    key_catalysts_ahead: List[str] = Field(
        default_factory=list, description="未来可跟踪的关键催化时间节点"
    )
    trigger_detail: str = Field(
        default="", description="触发该推演的风向标或观察事件量化详情"
    )
    source_news: List[Dict[str, str]] = Field(
        default_factory=list, description="原始新闻来源列表 [{title, url, snippet}]"
    )


# 供 Prompt 引用的标准化细分环节词典（与 chain_mapper.py 中的静态映射表严格对齐）
STANDARD_SUB_SECTORS = [
    "油气开采与油服",
    "油运与集运航运",
    "船舶制造与海工",
    "畜禽养殖与生猪",
    "黄金与贵金属",
    "下游化工与航空",
    "特高压与电网变压器",
    "燃气轮机与发电设备",
    "光模块与CPO",
    "AI服务器与PCB",
    "先进制程半导体设备",
    "可控核聚变与高温超导",
    "量子计算与前沿算力架构",
    "CXO与创新药出海",
    "基因编辑与精准医疗",
    "AI数据中心液冷与电源",
    "HBM存储与先进封装",
    "人形机器人与具身智能",
    "商业航天与低轨卫星",
    "军工电子与无人机反制",
    "煤炭开采与红利",
    "工业有色(铜与电解铝)",
    "稀土与小金属(锂/钨/锑)",
    "锂电池与储能系统",
]


CHAIN_SYSTEM_PROMPT = """你是一位服务于 A 股趋势与事件驱动交易员的全球宏观与产业链研究员，必须严格采用【由大到小（Top-Down）】的分析框架。
你的任务是根据【海外市场风向标异动】和【权威新闻摘要】，先定性事件对世界、能源、生产力与技术格局的深远度，再逐级拆解受影响的行业及整条产业链各环节受影响的大小。

必须严格遵守以下原则：
0. 【边际预期差优先原则（市场只看新预期，不炒冷饭）】：
   - 新发重大事件：重点评估它带来的全新增量预期、二阶/三阶冲击与产业链重定价空间。
   - 已发生过、市场已充分消化或延续中的老事件：重点只审查“本次是否出现了足以打破原有定价的【新的大变量】”。
   - 若只是常规表态、老调重弹、或影响轻微的小扰动（无新预期/无大变量），必须果断在 expectation_gap 中判为“利好出尽/已知消化”，严禁强行拔高或过度解读！
1. 【由大到小界定长/中/短期与定价充分度】：
   - long（长期）：对世界秩序、全球能源格局、社会生产力范式或底层科学技术具有长远、深远影响的重大事件（例如：封锁霍尔木兹海峡/切断全球能源大动脉、OpenAI首次发布ChatGPT、大国全面直接冲突、基因编辑/生物医药底层技术突破）。此类事件跨度数年且会不断衍生二阶/三阶冲击，金融市场在当下【不可能充分定价】，若本次确实出现了颠覆性新变量或二阶扩散，才定性为“结构性重估(难以一次充分定价)”或“趋势超预期加速”；若只是老事件无新变量的常规波动，仍应判为“利好出尽/已知消化”。
   - 【战争与地缘冲突分级过滤铁律】：
     (a) 无大国实质参与的局部摩擦：对全球无外溢，直接定性为“利好出尽/已知消化”；
     (b) 长期胶着消耗的战事（如俄乌常规拉锯、美伊前期未伤及能源/航道的零星袭击）：市场早已消化，严禁炒冷饭，必须定性为“利好出尽/已知消化”；
     (c) 唯有同时满足【大国实质参与 + 触及世界格局/全球能源命脉/核心工业供应链或航运咽喉】（如封锁霍尔木兹海峡、袭击主产区油田或LNG设施、切断红海/马六甲航道、触发工业原料断供），才定性为“结构性重估(难以一次充分定价)”或“趋势超预期加速”并穿透推演全产业链！
   - mid（中期）：重塑区域格局、特定国家政治/资源供应链或行业半年至1年景气周期的事件（例如：美国抓捕马杜罗这类区域政局突变、阶段性制裁/关税切换）。
   - short（短期）：仅影响数天至数周的情绪脉冲、单一数据预期差或短暂事件扰动，此时才重点警惕“利好出尽/已知消化”。
2. 【行业与产业链传导穿透】：先锁定直接受影响的核心行业，再由大到小覆盖“上游资源与核心设备 -> 中游制造与研发 -> 下游应用与运营 -> 替代品与受损方”，评估每个环节受影响的大小、驱动类型与“卡脖子环节”。
   - 若涉及强周期行业（如航运、造船、养殖、化工等），必须在 cyclical_assessments 中明确评估【供给侧处于深度出清/扩产拥挤】与【当前市场需求处于匮乏回补/饱和过剩】：只有“出清+需求不饱和”才具强周期弹性；若扩产拥挤且需求已饱和，必须提示周期下行风险。
3. 严禁输出任何 A 股公司名称或股票代码！sub_sector 必须从系统给定的标准细分环节列表中选取。
4. 必须给出明确的“证伪条件（Pre-mortem）”，说明未来出现什么反向信号时该逻辑失效。
5. 只输出合法的 JSON，不要包含 Markdown 代码块或多余解释，字符串内部禁止出现未转义的英文双引号。"""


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