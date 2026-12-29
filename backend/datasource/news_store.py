"""中文快讯采集与存储(SQLite，不调用 AI)。时间一律为北京时间字符串。"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJ = timezone(timedelta(hours=8))
KEEP_DAYS = 90
# 来源 → (akshare 接口候选名, 采集间隔秒)
SOURCES = {
    "cls": (("stock_info_global_cls", "stock_news_global_cls"), 300),
    "sina": (("stock_info_global_sina", "stock_news_global_sina"), 300),
    "em": (("stock_info_global_em", "stock_news_global_em"), 3600),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS news(id INTEGER PRIMARY KEY, hash TEXT UNIQUE, source TEXT, published_at TEXT,
  fetched_at TEXT, content TEXT, url TEXT, analyzed INTEGER DEFAULT 0, event_id INTEGER);
CREATE INDEX IF NOT EXISTS news_pub ON news(published_at);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, title TEXT, summary TEXT, sectors TEXT, status TEXT,
  next_date TEXT, topic TEXT, first_published TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS moves(date TEXT, sector TEXT, explained INTEGER, event_ids TEXT, PRIMARY KEY(date, sector));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def now_bj() -> datetime:
    return datetime.now(BJ)


def stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def connect(root: Path) -> sqlite3.Connection:
    path = Path(root) / "topdown" / "news.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def parse_rows(source: str, records: list) -> list:
    out = []
    for r in records:
        if source == "cls":
            published = f"{r.get('发布日期')} {r.get('发布时间')}"
            content = str(r.get("内容") or r.get("标题") or "")
        elif source == "sina":
            published, content = str(r.get("时间") or ""), str(r.get("内容") or "")
        else:
            published = str(r.get("发布时间") or "")
            content = str(r.get("摘要") or r.get("标题") or "")
        if content.strip() and re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", published):
            out.append({"published_at": published[:19], "content": content.strip(), "url": str(r.get("链接") or "")})
    return out


def content_hash(content: str) -> str:
    """去掉【标题】、“财联社X月X日电”等前缀和标点后取前 60 字，用于跨源去重。"""
    body = re.sub(r"^【[^】]*】", "", content)
    body = re.sub(r"^.{0,12}?\d{1,2}月\d{1,2}日(电|讯)?[，,]?", "", body)
    body = re.sub(r"[\W_]+", "", body) or re.sub(r"[\W_]+", "", content)
    return hashlib.sha1(body[:60].encode()).hexdigest()


def insert(db: sqlite3.Connection, source: str, rows: list) -> int:
    # 缺口检测: 本批最早一条比该来源库内最新一条还晚，说明两次采集之间可能漏了
    last = db.execute("SELECT value FROM meta WHERE key=?", (f"last_{source}",)).fetchone()
    if rows and last and min(r["published_at"] for r in rows) > last[0]:
        print(f"[WARN] 快讯 {source} 可能有缺口: {last[0]} → {min(r['published_at'] for r in rows)}",
              file=sys.stderr, flush=True)
    added = 0
    for r in rows:
        cur = db.execute("INSERT OR IGNORE INTO news(hash,source,published_at,fetched_at,content,url) VALUES(?,?,?,?,?,?)",
                         (content_hash(r["content"]), source, r["published_at"], stamp(now_bj()), r["content"], r["url"]))
        added += cur.rowcount
    if rows:
        newest = max([r["published_at"] for r in rows] + ([last[0]] if last else []))
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"last_{source}", newest))
    db.commit()
    return added


def fetch_source(source: str) -> list:
    import akshare as ak

    for name in SOURCES[source][0]:
        fn = getattr(ak, name, None)
        if fn:
            return fn().to_dict("records")
    raise RuntimeError(f"akshare 没有 {source} 快讯接口")


def collect(root: Path, source: str, fetch=None) -> int:
    rows = parse_rows(source, (fetch or fetch_source)(source))
    db = connect(root)
    try:
        added = insert(db, source, rows)
        db.execute("DELETE FROM news WHERE published_at < ?", (stamp(now_bj() - timedelta(days=KEEP_DAYS)),))
        db.commit()
        return added
    finally:
        db.close()
