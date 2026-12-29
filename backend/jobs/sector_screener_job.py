"""手动运行(先跑过 sector_heat_job): PYTHONPATH=backend python -m jobs.sector_screener_job [--no-ai]"""
import os
import sys
from pathlib import Path

from datasource.env_loader import load_dotenv_safe
from datasource.sector_screener import run_sector_screener


def main() -> int:
    load_dotenv_safe()
    env = os.getenv("ASTOCK_DATA_DIR", "").strip()
    root = Path(env) if env else Path(__file__).resolve().parents[1] / "data"
    r = run_sector_screener(root, use_llm="--no-ai" not in sys.argv)
    for s in r["sectors"]:
        print(f"\n{s['name']} 热度{s['heat']} 已{s['days_in']}天 · 成分{s['members']} 通过排雷{s['passed']} 主业相关{s['related']} 入选{len(s['picks'])}")
        for p in s["picks"]:
            ai = p.get("ai") or {}
            print(f"  {p['code']} {p['name']}  综合{p['total_score']} 质量{p['quality_score']} 性价比{p['value_score']} PE{p['pe_ttm']}  相关度{p['relevance']}  {ai.get('quality_tier', '未复核')}{'  [资讯缺失]' if ai.get('news_missing') else ''}")
        if s["rejected"]:
            print("  AI淘汰: " + "、".join(s["rejected"]))
        if s["unrelated"]:
            print("  已剔除(相关度低): " + "、".join(s["unrelated"]))
    print(f"\nAI 送审 {r['ai_sent']} 只，沿用 {r['ai_reused']} 只。{r['warning']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
