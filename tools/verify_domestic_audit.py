"""国内舆情审计输入的离线测试：python tools/verify_domestic_audit.py"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

# 测试只用临时目录和文件读路径，不碰真实数据与 SQLite(须在导入项目模块之前设置)
os.environ["ASTOCK_DATA_DIR"] = tempfile.mkdtemp()
os.environ["STORAGE_READ"] = "files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from contracts.domestic_sentiment import DomesticSentimentAudit
from datasource import domestic_feed as f
from jobs import fetch_news

root = Path(tempfile.mkdtemp())
for sub in ["news", "inbox/rumors", "snapshot/rumors"]:
    (root / sub).mkdir(parents=True)
write = lambda p, d: (root / p).write_text(json.dumps(d), encoding="utf-8")
write("news/2026-12-24.json", {"items": [
    {"title": "光模块订单增长", "time": "2026-12-24 10:00"}, {"title": "生猪价格", "time": "2026-12-24 09:00"}]})
write("news/2026-12-31.json", {"items": [{"title": "光模块未来消息"}]})
write("inbox/rumors/2026-12-25-1000.json", {"patch": {"items": [
    {"title": "光模块翻倍传闻", "heat": "high"}, {"title": "CPO假消息"}]}})
write("snapshot/rumors/2026-12-25.json", {"debunked": [{"title": "CPO假消息"}]})

assert f.sector_words(["光模块与CPO"]) == ["光模块", "CPO"]

# 高位放量滞涨
flat = [{"close": 10, "high": 10.2, "volume": 100}] * 60
stall = flat[:-3] + [{"close": 10, "high": 10.2, "volume": 300}] * 3
assert f.is_stagnating(["a", "b"], {"a": {"nodes": stall}, "b": {"nodes": stall}})
assert not f.is_stagnating(["a", "b"], {"a": {"nodes": flat}, "b": {"nodes": flat}})
rows = [["d", b["close"], b["close"], b["high"], 9, b["volume"]] for b in stall]
assert f.is_stagnating(["a", "b"], {"a": rows, "b": rows})


class LLM:
    available, fail, prompts = True, False, []

    def chat_json(self, system, prompt):
        if self.fail:
            raise RuntimeError("boom")
        self.prompts.append(prompt)
        return DomesticSentimentAudit(theme="模型乱写", rumor_density="全网刷屏",
                                      consensus_tone="一致狂热看多").model_dump_json()


analysis = NS(theme=NS(value="ai_race"),
              chain_impacts=[NS(sub_sector="光模块与CPO", direction="利多")])
universe = [NS(code=c, name="测试" + c, sub_sectors=["光模块与CPO"]) for c in "ab"]
klines = {"a": {"nodes": stall}, "b": {"nodes": stall}}
run = lambda llm: f.audit_themes(root=root, run_date="2026-12-25", chain_analyses=[analysis],
                                 universe=universe, klines=klines, llm_client=llm)

llm = LLM()
audits, failed = run(llm)
prompt = llm.prompts[0]
assert "光模块订单增长" in prompt and "[热度high] 光模块翻倍传闻" in prompt
assert not any(x in prompt for x in ["生猪", "未来消息", "假消息"])
assert audits[0].theme == "ai_race" and audits[0].is_overheat_trap and not failed

llm.fail = True
assert run(llm) == ([], ["ai_race"])                 # 失败不伪造“通过”

# 本地没有资讯时走在线兜底，仍按日期过滤
(root / "news/2026-12-24.json").unlink()
fetch_news._eastmoney = lambda q, n, label: [
    {"title": q + "在线", "time": "2026-12-25 08:00"}, {"title": q + "过旧", "time": "2026-01-01"}]
llm = LLM()
run(llm)
assert "光模块在线" in llm.prompts[-1] and "过旧" not in llm.prompts[-1]
print("OK")
