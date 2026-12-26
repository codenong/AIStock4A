"""补齐候选股财报缓存中的 BPS/净资产/扣非（新浪数据，经 akshare）。
在仓库根目录运行：PYTHONPATH=backend .venv/bin/python fill_bps.py
"""
import json
import sys

from datasource import valuation_engine as ve
from datasource.composite_screener import prefilter_three_tracks
from jobs.data_audit import _load_json, _resolve_data_root, load_dotenv_safe


def main() -> int:
    load_dotenv_safe()
    td = _resolve_data_root() / "topdown"
    items = _load_json(td / "market_snapshot_cache.json", {}).get("items") or []
    codes = [c["code"] for c in prefilter_three_tracks(items)]
    if not codes:
        print("没有候选股，请先运行一次 composite_job")
        return 1

    # 先试一只：环境或网络有问题就立刻报错，避免白跑并打上 24 小时冷却标记
    try:
        if not ve.fetch_sina_financial_abstract(codes[0]):
            print(f"{codes[0]} 返回空数据，接口字段可能变了")
            return 1
    except Exception as exc:
        print(f"新浪接口不可用：{type(exc).__name__}: {exc}")
        return 1

    ok = 0
    for i, code in enumerate(codes, 1):
        path = td / "financial_cache" / f"{ve.normalize_ashare_code(code)}.json"
        cache = _load_json(path, {})
        reps = cache.get("data") or []
        if reps and reps[0].get("bps") is None:
            for r in reps:
                r.pop("sina_checked", None)  # 清掉上次失败留下的冷却标记
            path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        reps = ve.fetch_financial_reports(code)
        ok += bool(reps and reps[0].get("bps") is not None)
        if i % 20 == 0 or i == len(codes):
            print(f"{i}/{len(codes)}，已有最新期 BPS：{ok}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
