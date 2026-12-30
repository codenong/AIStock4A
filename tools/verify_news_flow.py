#!/usr/bin/env python3
"""快讯入库去重、归并、倒查 (不联网)。"""
import datetime as dt, json, os, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import news_store as ns, event_digest as ed
from jobs import news_flow

root = pathlib.Path(tempfile.mkdtemp())
now = ns.now_bj(); t = ns.stamp(now); d, hm = t[:10], t[11:]
cls = [{"标题": "x", "内容": "【稀土】财联社12月29日电，中方考虑收紧稀土出口。", "发布日期": dt.date.fromisoformat(d), "发布时间": hm}]
sina = [{"时间": t, "内容": "12月29日电，中方考虑收紧稀土出口。"}, {"时间": t, "内容": "天普股份触及涨停。"}]
assert ns.collect(root, "cls", lambda s: cls) == 1
assert ns.collect(root, "sina", lambda s: sina) == 1            # 跨源重复只留一条
class Off: available = False
r = ed.digest(root, llm=Off())
assert r["filtered"] == 1 and "未配置" in r["warning"], r
class LLM:
    available = True
    def chat_json(self, s, u, timeout=0):
        if "events" in json.loads(u):          # 二次合并请求
            return json.dumps({"groups": []})
        ids = [n["id"] for n in json.loads(u)["news"]]
        return json.dumps({"events": [{"event_id": 0, "news_ids": ids, "title": "稀土出口或收紧", "summary": "s",
                                       "sectors": ["稀土", "不存在"], "status": "单一来源", "next_date": ""}]})
(root / "topdown" / "sector_heat.json").write_text(json.dumps({"asof": d, "sectors": [
    {"name": "稀土", "state": "放量走强", "days_in": 1}, {"name": "软件", "state": "放量走强", "days_in": 1},
    {"name": "银行", "state": "未放量", "days_in": 0}]}, ensure_ascii=False), encoding="utf-8")
r = news_flow.run_digest(root, True, llm=LLM())
assert r["events"] == 1 and r["unexplained"] == ["软件"], r
snap = ed.snapshot(root)
assert snap["events"][0]["sectors"] == ["稀土"] and len(snap["moves"]) == 2
assert ed.digest(root, llm=LLM())["filtered"] == 0              # 不重复分析
eight = now.replace(hour=9, minute=0)
assert news_flow.due_slot(root, eight) == "08:30" and news_flow.due_slot(root, now.replace(hour=1)) == ""
for bad in ("稀土永磁板块午后拉升，多股涨停。", "【房地产板块震荡下挫】财联社电，多股跌停。", "东山精密盘中涨超10%。"):
    assert ed.is_market_move(bad), bad
for good in ("广东2027年度中长期电价涨近25%。", "六部门延续贷款贴息政策。", "能源局印发电力并网规范。"):
    assert not ed.is_market_move(good), good
ns.collect(root, "sina", lambda s: [{"时间": "2020-01-01 00:00:00", "内容": "国会通过旧法案。"}])
assert ed.digest(root, llm=LLM())["filtered"] == 0               # 超过 48 小时不送 AI
# 第一批一直失败: 后面的批次照常处理，失败的留到下次
ed.RETRY_WAIT_SEC, ed.BATCH = 0, 2
ns.collect(root, "sina", lambda s: [{"时间": ns.stamp(ns.now_bj()), "内容": f"国会通过法案{i}号，内容{i}。"} for i in range(4)])
class Flaky(LLM):
    n = 0
    def chat_json(self, s, u, timeout=0):
        Flaky.n += 1
        if Flaky.n <= 3:
            raise RuntimeError("HTTP 500")
        return super().chat_json(s, u)
r = ed.digest(root, llm=Flaky())
assert r["events"] == 1 and r["left"] == 2 and "500" in r["warning"], r
assert ed.digest(root, llm=LLM())["filtered"] == 2
# 内容审核 400: 拆批后只跳过那一条；其他 400 不丢快讯
from datasource.global_market_fetcher import LLMError, OpenAICompatibleLLMClient as C
ed.BATCH = 8
def feed(tag):
    ns.collect(root, "sina", lambda s: [{"时间": ns.stamp(ns.now_bj()), "内容": f"国会通过{tag}法案{i}号{'坏词' if i == 2 else ''}。"} for i in range(4)])
class Filt(LLM):
    def chat_json(self, s, u, timeout=0):
        if "坏词" in u:
            raise LLMError(400, '{"error":{"code":"1301","message":"敏感内容"}}')
        return super().chat_json(s, u)
feed("甲")
r = ed.digest(root, llm=Filt())
assert r["left"] == 0 and not r["warning"] and ed.digest(root, llm=LLM())["filtered"] == 0, r
class Bad(LLM):
    def chat_json(self, s, u, timeout=0):
        raise LLMError(400, "invalid parameter")
feed("乙")
assert ed.digest(root, llm=Bad())["left"] == 4 and ed.digest(root, llm=LLM())["filtered"] == 4
# 备用模型
os.environ.update(LLM_API_KEY="k", LLM_MODEL="glm-5.3-flash", LLM_FALLBACK_MODEL="glm-4.7-flash")
sent = []
def post(self, url, payload, headers, timeout=0):
    sent.append(payload)
    if payload["model"] == "glm-5.3-flash":
        raise TimeoutError()
    return {"choices": [{"message": {"content": "{}"}}]}
C._post_json = post
assert C().chat_json("s", "u") == "{}" and sent[0]["reasoning_effort"] == "low" and sent[1]["thinking"] == {"type": "disabled"}
# 二次合并: 快讯多的保留，板块取并集，忽略不存在的 id
db = ns.connect(root)
db.execute("DELETE FROM events"); db.execute("UPDATE news SET event_id=NULL")
now_s = ns.stamp(ns.now_bj())
for i, sec in ((101, '["稀土"]'), (102, '["军工"]'), (103, '[]')):
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (i, f"e{i}", "", sec, "", "", "", now_s, now_s))
db.execute("UPDATE news SET event_id=102 WHERE id IN (SELECT id FROM news LIMIT 3)")
class Merge:
    def chat_json(self, s, u, timeout=0):
        return json.dumps({"groups": [{"ids": [101, 102, 999], "title": "合并"}]})
assert ed.merge_events(db, Merge()) == 1
rows = {e["id"]: dict(e) for e in db.execute("SELECT * FROM events")}
assert set(rows) == {102, 103} and json.loads(rows[102]["sectors"]) == ["稀土", "军工"] and rows[102]["title"] == "合并", rows
db.close()
print("OK")
