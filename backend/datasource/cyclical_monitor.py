"""
Stage 25: 强周期行业供需与出清专项监控 (Cyclical Supply-Demand Monitor)
专门跟踪具有明显“拥挤/出清”周期特征的行业：油运与集运航运、船舶制造与海工、畜禽养殖与生猪、下游化工与航空。
结合供给侧出清程度与当前市场需求饱和度，输出独立面板数据 cyclical_status.json。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from contracts.chain_contract import CyclicalSupplyDemandCheck
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.global_signals import GlobalTheme, search_global_news

CORE_CYCLICAL_SECTORS: List[str] = [
    "油运与集运航运",
    "船舶制造与海工",
    "畜禽养殖与生猪",
    "下游化工与航空",
]

CYCLICAL_SYSTEM_PROMPT = """你是专注于强周期行业产能周期的A股买方研究员。
你必须对给定的强周期行业（油运与集运航运、船舶制造与海工、畜禽养殖与生猪、下游化工与航空），
严格结合【供给侧拥挤/出清阶段】与【当前市场需求是否饱和/匮乏】做交叉评估。
只输出合法 JSON 对象：
{
  "assessments": [
    {
      "sub_sector": "行业名称（与输入一致）",
      "supply_cycle_stage": "深度出清 | 温和去化 | 平衡震荡 | 扩产拥挤",
      "demand_saturation": "需求匮乏/刚性回补 | 需求温和复苏 | 需求饱和/过剩",
      "cyclical_verdict": "结合供给与需求给出的一句明确周期研判"
    }
  ]
}"""


class CyclicalMonitorOutput(BaseModel):
    assessments: List[CyclicalSupplyDemandCheck] = Field(..., min_length=1)


def run_cyclical_sector_monitor(
    *,
    date: str,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    search_fn=None,
    debug: bool = False,
) -> List[Dict[str, Any]]:
    llm = llm_client or OpenAICompatibleLLMClient()
    if not llm.available:
        return []

    searcher = search_fn or search_global_news
    snippets: List[str] = []
    try:
        snippets = searcher(
            "(tanker shipping freight rate OR shipbuilding orderbook) OR (China hog breeding capacity OR chemical demand)",
            theme=GlobalTheme.ENERGY_OIL,
            override_domains=["reuters.com", "ft.com", "bloomberg.com", "oilprice.com"],
            max_results=6,
        )
    except Exception:
        pass

    news_text = "\n".join(f"- {s}" for s in snippets) if snippets else "- （暂无最新外媒摘要，请结合当前全球航运运价、造船在手订单、生猪能繁母猪产能与化工开工率做基准周期评估）"
    user_prompt = (
        f"【评估日期】{date}\n"
        f"【待评估强周期行业】{', '.join(CORE_CYCLICAL_SECTORS)}\n"
        f"【近期行业线索】\n{news_text}"
    )

    try:
        if hasattr(llm, "chat_and_validate"):
            parsed: CyclicalMonitorOutput = llm.chat_and_validate(
                CYCLICAL_SYSTEM_PROMPT,
                user_prompt,
                CyclicalMonitorOutput.model_validate_json,
                max_retries=2,
                tag="cyclical:core_sectors",
            )
        else:
            parsed = CyclicalMonitorOutput.model_validate_json(llm.chat_json(CYCLICAL_SYSTEM_PROMPT, user_prompt))
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        res = []
        for item in parsed.assessments:
            row = item.model_dump(mode="json")
            row["updated_at"] = now_iso
            row["source"] = "专项周期监控"
            res.append(row)
        if debug:
            print(f"[DEBUG] 强周期行业供需出清评估完成: {len(res)} 个行业", file=sys.stderr)
        return res
    except Exception as exc:
        print(f"[WARN] 强周期行业评估失败: {exc}", file=sys.stderr)
        return []
