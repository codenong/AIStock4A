#!/usr/bin/env python3
"""RSS 解析、时区换算、英文筛选 (不联网)。"""
import pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from datasource import news_store as ns, event_digest as ed

rss = b"""<rss><channel><item><title>Trump lets chip export bill become law</title><description>&lt;p&gt;Details&lt;/p&gt;</description>
<link>https://x/1</link><pubDate>Sun, 27 Dec 2026 22:40:00 GMT</pubDate></item><item><title>no date</title></item></channel></rss>"""
atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>US airstrikes on Cuba</title><link href="https://x/2"/>
<updated>2026-12-28T12:00:00Z</updated></entry></feed>"""
a, b = ns.parse_feed(rss), ns.parse_feed(atom)
assert len(a) == 1 and a[0]["published_at"] == "2026-12-28 06:40:00" and "<p>" not in a[0]["content"], a
assert b[0]["published_at"] == "2026-12-28 20:00:00" and b[0]["url"] == "https://x/2", b
root = pathlib.Path(tempfile.mkdtemp())
assert ns.collect(root, "cnbc_top", lambda s: a) == 1 and ns.collect(root, "cnbc_top", lambda s: a) == 0
assert ed.topic_of(a[0]["content"], []) and ed.topic_of(b[0]["content"], []) == "战争与能源航道"
assert ed.topic_of("Company wins an award for design", []) == ""      # war/fed 按整词匹配
assert ed.is_market_move("US stocks fall as investors weigh data")
assert set(ns.SOURCES) >= {"cls", "cnbc_top", "bbc_world"} and "sina" not in ns.SOURCES
print("OK")
