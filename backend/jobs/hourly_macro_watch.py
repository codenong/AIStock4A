"""
Stage 22: 分级观察事件每小时 Tavily 增量巡检任务
用法：
  单次执行（适合 crontab `0 * * * *`）：
    PYTHONPATH=backend .venv/bin/python -m jobs.hourly_macro_watch --debug
  每小时常驻循环：
    PYTHONPATH=backend .venv/bin/python -m jobs.hourly_macro_watch --loop --interval 3600 --debug
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Optional

from datasource.env_loader import load_dotenv_safe
from datasource.hourly_event_timeline import HourlyEventTimelineTracker

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def run_once(
    *,
    data_root: Optional[Path] = None,
    max_events: Optional[int] = None,
    force: bool = False,
    debug: bool = False,
) -> dict:
    load_dotenv_safe()
    env_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
    root = data_root or (Path(env_dir) if env_dir else BACKEND_ROOT / "data")
    tracker = HourlyEventTimelineTracker(root / "topdown" / "event_timeline.json")
    return tracker.run_hourly_cycle(
        max_events_per_run=max_events,
        force=force,
        debug=debug,
    )


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description="Hourly Tavily timeline tracker for tiered macro/political events")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--max-events", type=int, default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--loop", action="store_true", help="Run continuously every --interval seconds")
    parser.add_argument("--interval", type=int, default=3600)
    args = parser.parse_args(argv)

    root = Path(args.data_root) if args.data_root else None
    while True:
        res = run_once(data_root=root, max_events=args.max_events, force=args.force, debug=args.debug)
        print(json.dumps(res, ensure_ascii=False))
        if not args.loop:
            return res
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    main()
