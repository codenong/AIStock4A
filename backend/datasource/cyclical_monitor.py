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
from datasource.valuation_engine import load_valuations_map

CORE_CYCLICAL_SECTORS: List[str] = [
    "油运与集运航运",
    "船舶制造与海工",
    "畜禽养殖与生猪",
    "下游化工与航空",
    "煤炭开采与红利",
    "工业有色(铜与电解铝)",
    "稀土与小金属(锂/钨/锑)",
    "锂电池与储能系统",
]

STAGE_LABELS = {
    1: "第1阶段(筑底潜伏)",
    2: "第2阶段(上升趋势)",
    3: "第3阶段(高位滞涨)",
    4: "第4阶段(下跌趋势)",
}

CYCLICAL_SYSTEM_PROMPT = """你是专注于强周期行业产能周期的A股买方研究员。
你必须对给定的全部强周期行业（航运、造船、养殖、化工、煤炭、工业有色铜铝、稀土与小金属、锂电池与储能系统），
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

CYCLICAL_STOCKS_PROMPT = """你是A股强周期行业买方研究员。请为以下强周期行业（包括已出清及尚未出清但可能存在超跌高赔率错杀标的的行业），各映射 4~5 只流动性良好的A股核心标的（严禁ST股，代码必须为6位A股代码），结构上需兼顾：1~2只行业大龙头 + 1~2只估值相对便宜/高弹性的二线标的 + 复合赛道内各细分品种代表（如铜/铝、稀土/锂/钨/锑、猪/禽等）。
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
        f"【待映射核心标的的强周期行业】{', '.join(favorable_sectors)}\n"
        "请为上述每个行业给出 4~5 只兼顾龙头与低估二线/细分品种的A股观察标的。"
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
        for st in sec.stocks[:5]:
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



def _extract_stage_num(stage_label: str) -> Optional[int]:
    for num in (1, 2, 3, 4):
        if f"第{num}阶段" in str(stage_label or ""):
            return num
    return None


def merge_cyclical_watch_stocks(
    *,
    sector: str,
    new_stocks: List[Dict[str, Any]],
    prev_stocks: List[Dict[str, Any]],
    valuations_map: Optional[Dict[str, Dict[str, Any]]] = None,
    fetch_kline: bool = True,
    kline_fetcher=None,
) -> List[Dict[str, Any]]:
    """
    规则驱动的强周期标的合并与去留筛选（不靠固定个数截断，而是宁缺毋滥）：
    1. ST/退市高危 (st_risk_level == "HIGH") 直接踢出；
    2. 本轮 LLM 最新映射的行业龙头默认保留；
    3. 历史标的虽未被本轮点名，但满足任一靠谱条件即保留：
       - 赔率 >= 1.5 (高/中赔率安全垫)
       - 第2阶段上升趋势
       - 第1阶段筑底潜伏 且 赔率 >= 1.2 (或暂无估值)
    4. 同时为保留的历史标的刷新最新 Weinstein 阶段，并按赔率降序排列（上限8只防极端膨胀）。
    """
    vmap = valuations_map or {}
    new_codes = {normalize_ashare_code(str(s.get("code") or "")) for s in new_stocks}
    merged_by_code: Dict[str, Dict[str, Any]] = {}

    for st in new_stocks:
        code = normalize_ashare_code(str(st.get("code") or ""))
        if not code:
            continue
        item = dict(st)
        item["code"] = code
        if code in vmap:
            item["valuation"] = vmap[code]
        merged_by_code[code] = item

    kf = kline_fetcher or fetch_ashare_kline_tencent
    for prev in prev_stocks or []:
        code = normalize_ashare_code(str(prev.get("code") or ""))
        if not code or code in merged_by_code:
            continue
        val = vmap.get(code) or prev.get("valuation") or {}
        if val.get("st_risk_level") == "HIGH":
            continue

        # 刷新历史保留标的的 Weinstein 阶段
        stage_label = str(prev.get("weinstein_stage_label") or "")
        if fetch_kline:
            try:
                bars = kf(code, 260)
                closes = [float(b[2]) for b in bars if len(b) >= 3 and float(b[2] or 0) > 0]
                if closes:
                    st_num = _infer_weinstein_stage(closes)
                    stage_label = STAGE_LABELS.get(st_num, f"阶段{st_num}")
            except Exception:
                pass
        st_num = _extract_stage_num(stage_label)
        odds = val.get("odds")
        odds_val = float(odds) if odds is not None else None

        keep = False
        if val.get("odds_tier") in ("HIGH_ODDS", "MEDIUM_ODDS", "BELOW_FLOOR_STABLE", "BELOW_FLOOR_FALLING"):
            keep = True
        elif odds_val is not None and odds_val >= 1.5:
            keep = True
        elif st_num == 2:
            keep = True
        elif st_num == 1 and (odds_val is None or odds_val >= 1.2):
            keep = True

        if keep:
            kept_item = dict(prev)
            kept_item["code"] = code
            kept_item["weinstein_stage_label"] = stage_label
            if val:
                kept_item["valuation"] = val
            merged_by_code[code] = kept_item

    # 对本轮新增但也触发 ST_RISK HIGH 的标的也做排除
    final_list = [
        item for item in merged_by_code.values()
        if (item.get("valuation") or {}).get("st_risk_level") != "HIGH"
    ]
    final_list.sort(
        key=lambda s: (
            1 if normalize_ashare_code(str(s.get("code") or "")) in new_codes else 0,
        ),
        reverse=True,
    )
    # 最终以赔率从高到低为主序（无估值排后）
    final_list.sort(
        key=lambda s: float(
            (s.get("valuation") or {}).get("rank_score")
            if (s.get("valuation") or {}).get("rank_score") is not None
            else ((s.get("valuation") or {}).get("odds") if (s.get("valuation") or {}).get("odds") is not None else -1.0)
        ),
        reverse=True,
    )
    return final_list[:8]


def run_cyclical_sector_monitor(
    *,
    date: str,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    search_fn=None,
    fetch_kline: bool = True,
    prev_cyclical_path: Optional[Path] = None,
    valuations_path: Optional[Path] = None,
    debug: bool = False,
) -> List[Dict[str, Any]]:
    llm = llm_client or OpenAICompatibleLLMClient()
    if not llm.available:
        return []

    searcher = search_fn or search_global_news
    snippets: List[str] = []
    try:
        snippets = searcher(
            "(tanker shipping freight OR shipbuilding orderbook OR China hog breeding) OR (coal price OR copper aluminum supply OR rare earth lithium tungsten OR battery energy storage BESS)",
            theme=GlobalTheme.ENERGY_OIL,
            override_domains=["reuters.com", "ft.com", "bloomberg.com", "oilprice.com"],
            max_results=6,
        )
    except Exception:
        pass

    news_text = "\n".join(f"- {s}" for s in snippets) if snippets else "- （暂无最新外媒摘要，请结合当前全球航运运价、造船在手订单、生猪能繁母猪产能、化工开工率、煤炭安监供给与高股息、铜铝资本开支、稀土/锂/钨小金属及锂电池与储能系统产能出清做基准周期评估）"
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
            row["is_favorable_cycle"] = is_favorable_cyclical(row)
            row["watch_stocks"] = []
            res.append(row)

        favorable_sectors = [r["sub_sector"] for r in res if r["is_favorable_cycle"]]
        all_sectors = [r["sub_sector"] for r in res if r.get("sub_sector")]
        stocks_map = discover_cyclical_watch_stocks(
            all_sectors,
            llm_client=llm,
            fetch_kline=fetch_kline,
        )
        prev_by_sector: Dict[str, List[Dict[str, Any]]] = {}
        if prev_cyclical_path and Path(prev_cyclical_path).exists():
            try:
                prev_raw = json.loads(Path(prev_cyclical_path).read_text(encoding="utf-8"))
                if isinstance(prev_raw, list):
                    for pr in prev_raw:
                        sec_key = str(pr.get("sub_sector") or "")
                        if sec_key:
                            prev_by_sector[sec_key] = pr.get("watch_stocks") or []
            except Exception:
                pass
        vmap_local = load_valuations_map(Path(valuations_path)) if valuations_path else {}

        for r in res:
            sec_name = r["sub_sector"]
            r["watch_stocks"] = merge_cyclical_watch_stocks(
                sector=sec_name,
                new_stocks=stocks_map.get(sec_name, []),
                prev_stocks=prev_by_sector.get(sec_name, []),
                valuations_map=vmap_local,
                fetch_kline=fetch_kline,
            )

        if debug:
            print(
                f"[DEBUG] 强周期行业供需出清评估完成: {len(res)} 个行业 (出清达标 {len(favorable_sectors)} 个)",
                file=sys.stderr,
            )
        return res
    except Exception as exc:
        print(f"[WARN] 强周期行业评估失败: {exc}", file=sys.stderr)
        return []
