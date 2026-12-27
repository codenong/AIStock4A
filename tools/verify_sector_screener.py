#!/usr/bin/env python3
"""热度板块选股: 板块内排名、指数名称校验、AI 只审变化的 (不联网)。"""
import json, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import sector_screener as ss

root = pathlib.Path(tempfile.mkdtemp())
(root / "topdown").mkdir()
(root / "topdown" / "sector_heat.json").write_text(json.dumps({"asof": "2026-12-25", "sectors": [
    {"name": "软件", "state": "放量走强", "heat": 2.7, "days_in": 5},
    {"name": "稀土", "state": "放量走强", "heat": 1.8, "days_in": 2},
    {"name": "银行", "state": "未放量", "heat": 1.0, "days_in": 0}]}, ensure_ascii=False), encoding="utf-8")
codes = [f"6000{i:02d}" for i in range(10)]
cons = lambda idx: ("软件指数" if idx == "H30202" else "别的指数", codes)
snap = lambda: [{"code": "sh" + c, "name": "股" + c, "pe_ttm": 80.0, "pb": 5.0, "total_mv_yi": 100, "amount_yi": 2} for c in codes]
def ev(code, **kw):
    i = int(code[-2:])
    return {"code": code, "name": "股" + code, "price": 10.0, "pe_ttm": 80.0, "pb": 5.0, "avg_amount_20d_yi": 2,
            "actual_roe_pct": i * 3, "pe_percentile": 100 - i * 10, "pb_percentile": 100 - i * 10}
fin = lambda c: [{"report_date": "2026-09-30", "roe_pct": int(c[-2:]) * 2, "net_profit": 1.0, "debt_ratio": 30}]
class LLM:
    available, calls = True, 0
    def chat_json(self, system, user):
        LLM.calls += 1
        c = json.loads(user)["candidates"]
        return json.dumps({"items": [{"code": x["code"], "quality_tier": "核心优质", "moat_logic": "a", "profit_purity": "b"} for x in c]})
kw = dict(cons_fn=cons, snapshot_fn=snap, evaluator_fn=ev, financial_fetcher=fin, llm=LLM(),
          notice_fn=lambda c: [], news_fn=lambda n, max_results=3: [])
a = ss.run_sector_screener(root, **kw)
assert [s["name"] for s in a["sectors"]] == ["软件"] and "稀土" in a["warning"], a
assert a["sectors"][0]["passed"] == 10 and 1 <= a["count"] <= 4 and a["ai_sent"] == a["count"], a
b = ss.run_sector_screener(root, **kw)
assert b["ai_sent"] == 0 and b["ai_reused"] == b["count"] == a["count"] and LLM.calls == 1, b
print("OK", a["count"])
