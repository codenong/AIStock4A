"""TopDown LLM 缓存过期逻辑的离线测试：python tools/verify_topdown_cache.py"""
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["ASTOCK_DATA_DIR"] = str(TMP)
os.environ["STORAGE_READ"] = "files"      # 不接真实 SQLite
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from jobs import topdown_daily as td

d = TMP / "topdown"
d.mkdir()
S = td._CacheStamps
s = S(d, "2026-12-25", force=False, dry_run=False)
assert s.stale("x", [1])                      # 没有标记的旧缓存 = 过期
s.mark("x")
assert not S(d, "2026-12-25", False, False).stale("x", [1])
assert S(d, "2026-12-28", False, False).stale("x", [1])     # 行情日变化
assert S(d, "2026-12-25", True, False).stale("x", [1])      # --force
assert s.stale("x", [])                                     # 空缓存

# 接入检查：周期状态与 Polymarket 走完整流程
calls = {"cyc": 0, "pm": 0}
result = {"cyc": [{"v": 1}], "pm": [{"v": 1}]}


def cyc(**kw):
    calls["cyc"] += 1
    return result["cyc"]


class Radar:
    def build_scenario_plans(self, **kw):
        calls["pm"] += 1
        return result["pm"]


td.load_dotenv_safe = lambda: None
td.OpenAICompatibleLLMClient = lambda: object()
td.run_global_source_pipeline = lambda **kw: ([], [])
td.run_cyclical_sector_monitor = cyc
td.PolymarketWorldRadar = Radar
td.evaluate_polymarket_inflections = lambda *a, **kw: {}
td.run_valuation_daily = lambda **kw: None
td.save_llm_sessions_to_disk = lambda **kw: 0
td.notify_deltachat = lambda *a, **kw: None


def go():
    td.run_from_disk(date="2026-12-25", data_root=TMP)


read = lambda n: json.loads((d / n).read_text())
go(); go()
assert calls == {"cyc": 1, "pm": 1}            # 同一批次复用，不重复花钱

(d / "cache_meta.json").write_text("{}")       # 模拟过期且刷新失败
result.update(cyc=[], pm=[])
go()
assert read("cyclical_status.json") == [{"v": 1}] and read("polymarket_plans.json") == [{"v": 1}]
assert "cyclical_status" not in read("cache_meta.json")

result.update(cyc=[{"v": 2}], pm=[{"v": 2}])   # 下次自动重试
go()
assert read("cyclical_status.json") == [{"v": 2}] and read("polymarket_plans.json") == [{"v": 2}]

# 主线分析 → 候选股 → 舆情审计
from dataclasses import dataclass
from types import SimpleNamespace as NS


@dataclass
class Cand:
    code: str
    impact_direction: str = "利多"


class Theme(str):
    value = "AI"

    def __new__(cls):
        return str.__new__(cls, "AI")


class Model:
    def __init__(self, n):
        self.n, self.theme = n, Theme()
        self.trigger_detail, self.event_summary, self.expectation_gap = "", str(n), "x"

    def model_dump(self, **kw):
        return {"n": self.n}


def loader(path):
    return [Model(x["n"]) for x in read(path.name)] if path.exists() else []


ver = {"n": 1}
hits = {"chain": 0, "cand": 0, "audit": 0}


def hit(key, value):
    hits[key] += 1
    return value


td.load_chain_analyses = td.load_domestic_audits = loader
td.run_global_source_pipeline = lambda **kw: ([], hit("chain", [Model(ver["n"])] if ver["n"] else []))
td.discover_ashare_candidates_via_llm = lambda *a, **kw: hit("cand", [Cand(f"v{ver['n']}")] if ver["n"] else [])
td.audit_themes = lambda **kw: hit("audit", ([Model(ver["n"])], []) if ver["n"] else ([], ["AI"]))
td.SectorMemberMeta = Cand
td.verify_and_enrich_dynamic_candidates = lambda c, k, **kw: ([], k)
td.run = lambda **kw: None
td.summary_to_api_payload = lambda s: {}
td.AutoPoolManager = lambda: NS(
    load_previous_entries=lambda p: [], save_snapshot=lambda *a: None,
    refresh_pool=lambda **kw: NS(focus_waiting=[], held_protected=[], watchlist_by_horizon={}))

go(); go()
assert hits == {"chain": 1, "cand": 1, "audit": 1}
(d / "cache_meta.json").write_text("{}")
ver["n"] = 0                                    # 刷新失败：保留旧缓存
go()
assert read("chain_analyses.json") == [{"n": 1}] and read("dynamic_candidates.json")[0]["code"] == "v1"
assert read("domestic_audits.json") == [{"n": 1}]
ver["n"] = 2
go()
assert read("chain_analyses.json") == [{"n": 2}] and read("dynamic_candidates.json")[0]["code"] == "v2"
assert read("domestic_audits.json") == [{"n": 2}]
print("OK")
