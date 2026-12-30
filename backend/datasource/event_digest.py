"""快讯归并成事件(批量送 AI)，以及按热度板块倒查原因。"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.news_store import connect, now_bj, stamp
from datasource.sector_heat import CONFIG

# 沿用原整点巡检的 9 个宏观主题
TOPICS = {
    "美国总统选举与政策": ("特朗普", "白宫", "美国总统"),
    "议会与立法": ("国会", "参议院", "众议院", "法案", "议会"),
    "各国政局": ("大选", "首相辞", "政变", "内阁"),
    "战争与能源航道": ("军事打击", "开战", "停火", "空袭", "霍尔木兹", "红海", "制裁"),
    "美联储": ("美联储", "FOMC", "降息", "加息"),
    "美国就业": ("非农",),
    "生物技术突破": ("基因编辑", "CRISPR"),
    "药品审批与BD": ("FDA", "获批上市", "首付款", "里程碑付款"),
    "物理与计算突破": ("核聚变", "超导", "量子计算", "世界模型", "人工智能突破"),
    "对华管制与反制": ("出口管制", "实体清单", "反制", "关税"),
}
# 海外源的英文关键词(按整词匹配)
EN_TOPICS = {
    "美国总统选举与政策": ("trump", "white house"),
    "议会与立法": ("congress", "senate", "house passes", "bill", "parliament"),
    "各国政局": ("election", "prime minister resigns", "coup"),
    "战争与能源航道": ("airstrike", "airstrikes", "strikes", "war", "ceasefire", "missile", "hormuz", "red sea", "sanctions"),
    "美联储": ("federal reserve", "fed", "fomc", "rate cut", "rate hike"),
    "美国就业": ("nonfarm", "payrolls", "jobs report"),
    "生物技术突破": ("crispr", "gene editing"),
    "药品审批与BD": ("fda", "drug approval", "licensing deal"),
    "物理与计算突破": ("fusion", "superconductor", "quantum", "world model", "ai breakthrough"),
    "对华管制与反制": ("export control", "export controls", "tariff", "tariffs", "entity list", "rare earth"),
}
EN_SECTORS = {
    "半导体": ("semiconductor", "chip", "chips", "chipmaker"), "稀土": ("rare earth", "rare earths"),
    "机器人": ("robot", "robots", "robotics"), "光伏": ("solar",), "电池": ("battery", "batteries"),
    "有色": ("copper", "lithium", "aluminium", "aluminum"), "煤炭": ("coal",), "通信": ("telecom", "6g"),
    "软件": ("software",), "医药": ("pharma", "drugmaker"), "银行": ("banks",), "化工": ("crude oil", "opec"),
}
EN_MOVE_RE = re.compile(r"\b(stocks?|shares|futures|markets?|index)\b.{0,40}\b(rise|rises|fall|falls|climb|climbs|slip|slips|drop|drops|surge|surges|plunge|plunges|higher|lower|close|closes)\b", re.I)


def _has_en(text: str, words: tuple) -> bool:
    return any(re.search(rf"\b{re.escape(w)}\b", text, re.I) for w in words)
SECTOR_WORDS = {
    "房地产": ("房地产", "楼市"), "半导体": ("半导体", "芯片", "光刻"), "通信": ("通信", "光模块", "6G"),
    "软件": ("软件", "操作系统"), "机器人": ("机器人",), "军工": ("军工", "航天", "导弹"),
    "光伏": ("光伏", "硅料"), "电池": ("电池", "锂电"), "有色": ("有色", "铜价", "铝价", "锂价"),
    "稀土": ("稀土", "镨钕"), "煤炭": ("煤炭", "煤价"), "消费": ("消费", "白酒", "啤酒"),
    "养殖": ("生猪", "猪价", "养殖"), "医药": ("医药", "医保", "集采"), "创新药": ("创新药", "临床试验"),
    "证券": ("券商", "证监会"), "银行": ("银行", "LPR", "降准"),
}
PROMPT = """你是财经事件编辑。把快讯归并成“事件”，只保留对 A 股板块或宏观有实质影响的。
以下一律忽略，不要建事件：
- 盘面描述：板块或个股走强、下挫、拉升、涨停、波动；行情和点位。
- 单个公司的日常消息：中标、订单、药品批件或受理、客户送样联测、股东增减持、营销榜单、例行研报。
  单个公司的消息只有在足以影响整个行业时才保留。
同一行动引发的回应、谴责、后续进展归入原事件，不另建。美联储的支付服务、机构审批等行政公告，以及外国地方性民生政策忽略。
一个事件只讲一件具体的事(一项政策、一次行动、一项突破)；不要把同一行业的多件事打包成“进展密集”“板块动态”之类。
以下必须保留，即使没有对应板块(sectors 留空)：军事打击与冲突升级、大国政策与立法、央行与财政政策、制裁与出口管制。
行业里重大的量产、融资或技术突破要单独建事件，不能因为“不打包”而丢掉。
sectors 只填直接受影响的板块，拿不准就留空。例如核聚变不算军工，他国之间的军事行动不自动算军工。
同一件事归到同一个事件；能归到 open_events 就填它的 id。标题按事件内容写(25字内)，不要套固定主题名。
只依据快讯原文，不补充快讯里没有的事实。sectors 只能从 sector_list 里选，没有就留空。
status 只能是：已确认、单一来源、传闻。next_date 是原文明确提到的下一个时间节点(YYYY-MM-DD)，没有填空串。
快讯有中文也有英文；title 和 summary 一律用中文；不同语言、不同来源报道的同一件事归为一个事件。
只输出 JSON：{"events":[{"event_id":0,"news_ids":[1],"title":"","summary":"80字内","sectors":[],"status":"","next_date":""}]}
新事件的 event_id 填 0。"""
BATCH, MAX_PER_RUN = 40, 240
MERGE_HOURS = 48
MERGE_PROMPT = """下面是财经事件标题列表。找出讲同一件事的事件：同一行动本身及其引发的回应、谴责、抗议、听证、后续进展算同一件事。
只是同一行业或同一国家的不同事情，不要合并。拿不准就不合并。
只输出 JSON：{"groups":[{"ids":[1,2],"title":"合并后的标题(25字内)"}]}，没有可合并的输出 {"groups":[]}。"""


def merge_events(db, llm) -> int:
    """归并分批进行，同一件事可能被拆开；这里只送标题再合并一次。返回并掉的事件数。"""
    since = stamp(now_bj() - timedelta(hours=MERGE_HOURS))
    events = {e["id"]: dict(e) for e in db.execute("SELECT * FROM events WHERE updated_at>=?", (since,))}

    def ask(items):
        payload = {"events": [{"id": e["id"], "title": e["title"]} for e in items]}
        try:
            raw = llm.chat_json(MERGE_PROMPT, json.dumps(payload, ensure_ascii=False), timeout=180)
            return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["groups"]
        except Exception as exc:
            if is_content_rejected(exc) and len(items) > 3:  # 对半分开，跳过被拒的标题
                return ask(items[:len(items) // 2]) + ask(items[len(items) // 2:])
            if is_content_rejected(exc):
                return []
            raise

    if len(events) < 2:
        return 0
    merged = 0
    for group in ask(list(events.values())):
        ids = [i for i in dict.fromkeys(group.get("ids", [])) if i in events]
        if len(ids) < 2:
            continue
        counts = {i: db.execute("SELECT COUNT(*) FROM news WHERE event_id=?", (i,)).fetchone()[0] for i in ids}
        keep = max(ids, key=counts.get)  # 保留快讯最多的那条
        sectors = list(dict.fromkeys(s for i in ids for s in json.loads(events[i]["sectors"])))
        first = min(events[i]["first_published"] for i in ids)
        db.execute("UPDATE events SET title=?, sectors=?, first_published=?, updated_at=? WHERE id=?",
                   (str(group.get("title") or events[keep]["title"])[:60], json.dumps(sectors, ensure_ascii=False),
                    first, stamp(now_bj()), keep))
        for i in ids:
            if i != keep:
                db.execute("UPDATE news SET event_id=? WHERE event_id=?", (keep, i))
                db.execute("DELETE FROM events WHERE id=?", (i,))
                events.pop(i)
                merged += 1
        db.commit()
    return merged
RETRIES, RETRY_WAIT_SEC = 3, 10
MAX_AGE_HOURS = 48  # RSS 里带历史条目；周末两天的消息仍能覆盖
MOVE_RE = re.compile(r"涨超|跌超|涨停|跌停|拉升|走强|走弱|下挫|冲高|回落|异动|震荡|领涨|领跌|高开|低开|收涨|收跌")


def is_market_move(text: str) -> bool:
    """盘面播报(看开头一段)。涨跌由行情数据回答，不送 AI。"""
    head = re.sub(r"^【([^】]*)】.*", r"\1", text, flags=re.S)[:40]
    return bool(MOVE_RE.search(head) or EN_MOVE_RE.search(text[:80]))


def sector_names(config: Path = CONFIG) -> list:
    return list(json.loads(Path(config).read_text(encoding="utf-8"))["etfs"].values())


def words_of(sector: str) -> tuple:
    return SECTOR_WORDS.get(sector, (sector,))


def topic_of(text: str, sectors: list) -> str:
    """命中宏观主题返回主题名；只命中板块返回板块名；都没有返回空串(不送 AI)。"""
    for topic, words in TOPICS.items():
        if any(w in text for w in words) or _has_en(text, EN_TOPICS[topic]):
            return topic
    for s in sectors:
        if any(w in text for w in words_of(s)) or _has_en(text, EN_SECTORS.get(s, ())):
            return s
    return ""


def is_content_rejected(exc: Exception) -> bool:
    """只认内容审核类的 400；参数错误等其他 400 不能跳过快讯。"""
    body = str(getattr(exc, "body", ""))
    return getattr(exc, "status", None) == 400 and any(k in body for k in ("1301", "敏感", "contentFilter"))


def digest(root: Path, *, llm=None) -> dict:
    db = connect(root)
    try:
        sectors = sector_names()
        rows = db.execute("SELECT id,published_at,content FROM news WHERE analyzed=0 ORDER BY published_at DESC").fetchall()
        picked, skipped = [], []
        cutoff = stamp(now_bj() - timedelta(hours=MAX_AGE_HOURS))
        for r in rows:
            if r["published_at"] < cutoff:
                skipped.append((r, ""))
                continue
            topic = "" if is_market_move(r["content"]) else topic_of(r["content"], sectors)
            (picked if topic else skipped).append((r, topic))
        db.executemany("UPDATE news SET analyzed=1 WHERE id=?", [(r["id"],) for r, _ in skipped])
        db.commit()
        stats = {"new_news": len(rows), "filtered": len(picked), "events": 0, "left": 0, "warning": ""}
        picked, stats["left"] = picked[:MAX_PER_RUN][::-1], max(0, len(picked) - MAX_PER_RUN)
        llm = llm or OpenAICompatibleLLMClient()
        if picked and not llm.available:
            stats["warning"] = "未配置 LLM_API_KEY，快讯已入库但未归并"
            return stats
        since = stamp(now_bj() - timedelta(days=7))
        failed_in_row = 0
        queue = [picked[i:i + BATCH] for i in range(0, len(picked), BATCH)]
        batch_no = 0
        while queue:
            chunk = queue.pop(0)
            batch_no += 1
            open_events = [dict(e) for e in db.execute(
                "SELECT id,title FROM events WHERE updated_at>=? ORDER BY updated_at DESC LIMIT 60", (since,))]
            payload = {"sector_list": sectors, "open_events": open_events,
                       "news": [{"id": r["id"], "time": r["published_at"][5:16], "text": r["content"][:260]} for r, _ in chunk]}
            events, rejected = None, False
            for attempt in range(1, RETRIES + 1):
                try:
                    raw = llm.chat_json(PROMPT, json.dumps(payload, ensure_ascii=False), timeout=180)
                    events = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["events"]
                    break
                except Exception as exc:
                    error = f"{type(exc).__name__}: {str(exc)[:300]}"
                    print(f"[WARN] 归并第 {batch_no} 批第 {attempt} 次失败: {error}", file=sys.stderr, flush=True)
                    rejected = is_content_rejected(exc)
                    if rejected:  # 重试没有意义
                        break
                    if attempt < RETRIES:
                        time.sleep(RETRY_WAIT_SEC * attempt)
            if events is None and rejected:  # 内容审核拒收: 对半拆开，只跳过出问题的那条
                if len(chunk) > 1:
                    queue[:0] = [chunk[:len(chunk) // 2], chunk[len(chunk) // 2:]]
                else:
                    r = chunk[0][0]
                    print(f"[WARN] 内容审核拒收，跳过: {r['content'][:60]}", file=sys.stderr, flush=True)
                    db.execute("UPDATE news SET analyzed=1 WHERE id=?", (r["id"],))
                    db.commit()
                continue
            if events is None:  # 这批保持未分析，下次再试
                stats["left"] += len(chunk)
                stats["warning"] = f"归并失败: {error[:120]}"
                failed_in_row += 1
                if failed_in_row >= 2:  # 服务端持续异常，不再消耗
                    stats["left"] += sum(len(c) for c in queue)
                    break
                continue
            failed_in_row = 0
            by_id = {r["id"]: (r, t) for r, t in chunk}
            open_ids = {e["id"] for e in open_events}
            for ev in events:
                ids = [n for n in ev.get("news_ids", []) if n in by_id]
                if not ids:
                    continue
                first = min(by_id[n][0]["published_at"] for n in ids)
                values = (str(ev.get("title", ""))[:60], str(ev.get("summary", ""))[:200],
                          json.dumps([s for s in ev.get("sectors", []) if s in sectors], ensure_ascii=False),
                          str(ev.get("status", "")), str(ev.get("next_date", ""))[:10], by_id[ids[0]][1], stamp(now_bj()))
                eid = ev.get("event_id")
                if eid in open_ids:
                    db.execute("UPDATE events SET title=?,summary=?,sectors=?,status=?,next_date=?,topic=?,updated_at=? WHERE id=?",
                               values + (eid,))
                else:
                    eid = db.execute("INSERT INTO events(title,summary,sectors,status,next_date,topic,updated_at,first_published)"
                                     " VALUES(?,?,?,?,?,?,?,?)", values + (first,)).lastrowid
                    stats["events"] += 1
                db.executemany("UPDATE news SET event_id=? WHERE id=?", [(eid, n) for n in ids])
            db.executemany("UPDATE news SET analyzed=1 WHERE id=?", [(n,) for n in by_id])
            db.commit()
        if picked:
            try:
                stats["merged"] = merge_events(db, llm)
            except Exception as exc:
                stats["warning"] = stats["warning"] or f"合并失败: {str(exc)[:120]}"
        return stats
    finally:
        db.close()


def trace_moves(root: Path) -> list:
    """热度新进入的板块，找当天前后的相关事件；找不到记为无解释异动，之后 5 天内可回补。"""
    try:
        heat = json.loads((Path(root) / "topdown" / "sector_heat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    db = connect(root)
    try:
        day = heat["asof"]
        day = day if "-" in day else f"{day[:4]}-{day[4:6]}-{day[6:]}"
        for s in heat["sectors"]:
            if s["state"] != "未放量" and s["days_in"] <= 1:
                db.execute("INSERT OR IGNORE INTO moves VALUES(?,?,0,'[]')", (day, s["name"]))
        since = stamp(now_bj() - timedelta(days=7))[:10]
        for m in db.execute("SELECT date,sector FROM moves WHERE date>=?", (since,)).fetchall():
            start = stamp(now_bj().fromisoformat(m["date"]) - timedelta(days=2))
            ids = [e["id"] for e in db.execute("SELECT id,sectors FROM events WHERE updated_at>=?", (start,))
                   if m["sector"] in json.loads(e["sectors"])]
            db.execute("UPDATE moves SET explained=?, event_ids=? WHERE date=? AND sector=?",
                       (int(bool(ids)), json.dumps(ids), m["date"], m["sector"]))
        db.commit()
        return [dict(m) for m in db.execute("SELECT * FROM moves WHERE date>=? ORDER BY date DESC", (since,))]
    finally:
        db.close()


def snapshot(root: Path, days: int = 5) -> dict:
    """页面用: 近几天的事件和异动。"""
    db = connect(root)
    try:
        since = stamp(now_bj() - timedelta(days=days))
        events = []
        for e in db.execute("SELECT * FROM events WHERE updated_at>=? ORDER BY updated_at DESC LIMIT 100", (since,)):
            item = dict(e, sectors=json.loads(e["sectors"]))
            item["news_count"] = db.execute("SELECT COUNT(*) FROM news WHERE event_id=?", (e["id"],)).fetchone()[0]
            events.append(item)
        moves = [dict(m, event_ids=json.loads(m["event_ids"])) for m in
                 db.execute("SELECT * FROM moves WHERE date>=? ORDER BY date DESC", (since[:10],))]
        return {"events": events, "moves": moves}
    finally:
        db.close()
