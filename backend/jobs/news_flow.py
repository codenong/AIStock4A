"""快讯后台(来源见 config/news_feeds.json): 按间隔采集；08:30 归并，19:30 归并并倒查热度板块。
手动: PYTHONPATH=backend python -m jobs.news_flow [collect|digest|merge]"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from datasource.env_loader import load_dotenv_safe
from datasource.event_digest import digest, merge_events, trace_moves
from datasource.global_market_fetcher import OpenAICompatibleLLMClient
from datasource.job_run_logger import run_with_job_log
from datasource.news_store import SOURCES, collect, connect, now_bj

SLOTS = {"08:30": False, "19:30": True}  # 时间 → 是否倒查


def due_slot(root: Path, now) -> str:
    """返回现在该跑且今天还没跑过的最晚一档；没有返回空串。"""
    hm = now.strftime("%H:%M")
    passed = [s for s in SLOTS if hm >= s]
    if not passed:
        return ""
    slot = max(passed)
    db = connect(root)
    try:
        row = db.execute("SELECT value FROM meta WHERE key=?", (f"digest_{slot}",)).fetchone()
        return "" if row and row[0] == now.strftime("%Y-%m-%d") else slot
    finally:
        db.close()


def run_digest(root: Path, trace: bool, llm=None) -> dict:
    res = digest(root, llm=llm)
    res["unexplained"] = [m["sector"] for m in trace_moves(root) if not m["explained"]] if trace else []
    return res


def run_forever(root: Path) -> None:
    next_at = {s: 0.0 for s in SOURCES}
    while True:
        for source, (_, interval) in SOURCES.items():
            if time.time() >= next_at[source]:
                next_at[source] = time.time() + interval
                try:
                    collect(root, source)
                except Exception as exc:
                    print(f"[WARN] 快讯 {source} 采集失败: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                time.sleep(2)  # 来源之间错开
        try:
            now = now_bj()
            slot = due_slot(root, now)
            if slot:
                db = connect(root)
                db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"digest_{slot}", now.strftime("%Y-%m-%d")))
                db.commit()
                db.close()
                run_with_job_log(
                    root, "news_digest", lambda: run_digest(root, SLOTS[slot]), trigger="schedule",
                    summary_fn=lambda r: f"新快讯 {r['new_news']} → 送审 {r['filtered']} → 新事件 {r['events']}"
                    + (f" · 无解释异动 {'、'.join(r['unexplained'])}" if r["unexplained"] else ""))
        except Exception as exc:
            print(f"[WARN] 事件归并异常: {exc}", file=sys.stderr, flush=True)
        time.sleep(30)


def main() -> int:
    load_dotenv_safe()
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    root = Path(env) if env else Path(__file__).resolve().parents[1] / "data"
    if "collect" in sys.argv:
        for s in SOURCES:
            try:
                print(s, "新增", collect(root, s))
            except Exception as exc:
                print(s, "失败", type(exc).__name__, exc)
    elif "merge" in sys.argv:
        db = connect(root)
        print("合并掉", merge_events(db, OpenAICompatibleLLMClient()), "个事件")
        db.close()
    elif "digest" in sys.argv:
        r = run_digest(root, trace=True)
        print(r)
    else:
        run_forever(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
