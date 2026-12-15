"""
Stage 25 + Stage 34: 强周期行业供需与出清专项监控 (Cyclical Supply-Demand Monitor)
专门跟踪具有明显“拥挤/出清”周期特征的行业：航运、造船、养殖、化工、煤炭、铜铝工业有色、稀土与小金属。
结合供给侧出清程度与当前市场需求饱和度，输出独立面板数据 cyclical_status.json，
并对处于「深度出清/温和去化」且「需求未过剩」的强周期行业自动映射 2~3 只核心A股观察标的。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from contracts.chain_contract import CyclicalSupplyDemandCheck
from datasource.global_market_fetcher import (
    OpenAICompatibleLLMClient,
    fetch_ashare_kline_tencent,
    normalize_ashare_code,
)
from datasource.global_signals import GlobalTheme, search_global_news
from datasource.local_data_adapter import _infer_weinstein_stage

CORE_CYCLICAL_SECTORS: List[str] = [
    "油运与集运航运",
    "船舶制造与海工",
    "畜禽养殖与生猪",
    "下游化工与航空",
    "煤炭开采与红利",
    "工业有色(铜与电解铝)",
    "稀土与小金属(锂/钨/锑)",
]

STAGE_LABELS = {
    1: "第1阶段(筑底潜伏)",
    2: "第2阶段(上升趋势)",
    3: "第3阶段(高位滞涨)",
    4: "第4阶段(下跌趋势)",
}

CYCLICAL_SYSTEM_PROMPT = """你是专注于强周期行业产能周期的A股买方研究员。
你必须对给定的全部强周期行业（航运、造船、养殖、化工、煤炭、工业有色铜铝、稀土与小金属），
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

CYCLICAL_STOCKS_PROMPT = """你是A股强周期行业买方研究员。请为以下【已处于供给出清/温和去化且需求未过剩】的强周期行业，各映射 2~3 只最核心、流动性良好的A股上市龙头标的（严禁ST股，代码必须为6位A股代码）。
只输出合法 JSON 对象：
{
  "sectors": [
    {
      "sub_sector": "行业名称（与输入严格一致）",
      "stocks": [
        {
          "code": "sh600026",
          "name": "中远海能",
          "reason": "一句话说明该股在周期反转时的核心弹性/卡位逻辑"
        }
      ]
    }
  ]
}"""


class CyclicalMonitorOutput(BaseModel):
    assessments: List[CyclicalSupplyDemandCheck] = Field(..., min_length=1)


class CyclicalStockItem(BaseModel):
    code: str
    name: str
    reason: str = ""


class CyclicalSectorStocks(BaseModel):
    sub_sector: str
    stocks: List[CyclicalStockItem] = Field(default_factory=list)


class CyclicalWatchOutput(BaseModel):
    sectors: List[CyclicalSectorStocks] = Field(default_factory=list)


def is_favorable_cyclical(row: Dict[str, Any]) -> bool:
    demand_ok = (
        "饱和" not in str(row.get("demand_saturation") or "")
        and "过剩" not in str(row.get("demand_saturation") or "")
    )
    if not demand_ok:
        return False
    if row.get("supply_cycle_stage") in ("深度出清", "温和去化"):
        return True
    # 红利/高股息防守板块在供需“平衡震荡”时也允许映射标的，以便参与估值赔率横向对比
    return "红利" in str(row.get("sub_sector") or "") and row.get("supply_cycle_stage") == "平衡震荡"


def discover_cyclical_watch_stocks(
    favorable_sectors: List[str],
    *,
    llm_client: OpenAICompatibleLLMClient,
    fetch_kline: bool = True,
) -> Dict[str, List[Dict[str, str]]]:
    if not favorable_sectors or not llm_client.available:
        return {}

    user_prompt = (
        f"【符合供给出清条件的强周期行业】{', '.join(favorable_sectors)}\n"
        "请为上述每个行业给出 2~3 只核心A股观察标的。"
    )
    try:
        if hasattr(llm_client, "chat_and_validate"):
            parsed: CyclicalWatchOutput = llm_client.chat_and_validate(
                CYCLICAL_STOCKS_PROMPT,
                user_prompt,
                CyclicalWatchOutput.model_validate_json,
                max_retries=2,
                tag="cyclical:watch_stocks",
            )
        else:
            parsed = CyclicalWatchOutput.model_validate_json(
                llm_client.chat_json(CYCLICAL_STOCKS_PROMPT, user_prompt)
            )
    except Exception as exc:
        print(f"[WARN] 强周期核心标的映射失败: {exc}", file=sys.stderr)
        return {}

    result: Dict[str, List[Dict[str, str]]] = {}
    for sec in parsed.sectors:
        items: List[Dict[str, str]] = []
        for st in sec.stocks[:3]:
            norm = normalize_ashare_code(st.code)
            if not norm or "ST" in st.name.upper():
                continue
            stage_label = ""
            if fetch_kline:
                try:
                    bars = fetch_ashare_kline_tencent(norm, lookback=260)
                    closes = [float(b[2]) for b in bars if len(b) >= 3 and float(b[2] or 0) > 0]
                    if closes:
                        st_num = _infer_weinstein_stage(closes)
                        stage_label = STAGE_LABELS.get(st_num, f"阶段{st_num}")
                except Exception:
                    stage_label = ""
            items.append(
                {
                    "code": norm,
                    "name": st.name.strip(),
                    "reason": st.reason.strip(),
                    "weinstein_stage_label": stage_label,
                }
            )
        if items:
            result[sec.sub_sector.strip()] = items
    return result


def run_cyclical_sector_monitor(
    *,
    date: str,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    search_fn=None,
    fetch_kline: bool = True,
    debug: bool = False,
) -> List[Dict[str, Any]]:
    llm = llm_client or OpenAICompatibleLLMClient()
    if not llm.available:
        return []

    searcher = search_fn or search_global_news
    snippets: List[str] = []
    try:
        snippets = searcher(
            "(tanker shipping freight OR shipbuilding orderbook OR China hog breeding) OR (coal price OR copper aluminum supply OR rare earth lithium tungsten)",
            theme=GlobalTheme.ENERGY_OIL,
            override_domains=["reuters.com", "ft.com", "bloomberg.com", "oilprice.com"],
            max_results=6,
        )
    except Exception:
        pass

    news_text = "\n".join(f"- {s}" for s in snippets) if snippets else "- （暂无最新外媒摘要，请结合当前全球航运运价、造船在手订单、生猪能繁母猪产能、化工开工率、煤炭安监供给与高股息、铜铝资本开支及稀土/锂/钨小金属出清与配额做基准周期评估）"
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
            row["watch_stocks"] = []
            res.append(row)

        favorable_sectors = [r["sub_sector"] for r in res if is_favorable_cyclical(r)]
        stocks_map = discover_cyclical_watch_stocks(
            favorable_sectors,
            llm_client=llm,
            fetch_kline=fetch_kline,
        )
        for r in res:
            if is_favorable_cyclical(r):
                r["watch_stocks"] = stocks_map.get(r["sub_sector"], [])

        if debug:
            print(
                f"[DEBUG] 强周期行业供需出清评估完成: {len(res)} 个行业 (出清达标 {len(favorable_sectors)} 个)",
                file=sys.stderr,
            )
        return res
    except Exception as exc:
        print(f"[WARN] 强周期行业评估失败: {exc}", file=sys.stderr)
        return []
