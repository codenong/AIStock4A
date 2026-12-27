"""手动运行: PYTHONPATH=backend python -m jobs.sector_heat_job"""
from pathlib import Path
import os

from datasource.env_loader import load_dotenv_safe
from datasource.sector_heat import run_sector_heat


def main() -> int:
    load_dotenv_safe()
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    r = run_sector_heat(Path(env) if env else Path(__file__).resolve().parents[1] / "data")
    print(f"数据日期 {r['asof']} · 进入阈值 {r['enter']} · 退出 {r['exit']} · 历史 {r['history_days']} 天")
    for t in r["threshold_table"]:
        print(f"  X={t['x']}: 日均 {t['avg_count']} 个, 仍高于常态 5日{t['p5']} 10日{t['p10']} 20日{t['p20']}")
    for s in r["sectors"]:
        print(f"{s['name']}\t{s['state']}\t热度{s['heat']}\t已{s['days_in']}天\t5日超额{s['excess_5d']}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
