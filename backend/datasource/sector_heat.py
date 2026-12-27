"""行业 ETF 资金热度(只用日线，不调用 AI)。

热度倍数 = 近 5 日成交额占行业池比例 ÷ 之前 60 日的常态比例。
热度是活跃度，不是资金净流入，也不预测涨跌。
进入阈值 X 按历史数据选：最小的、10 日后仍高于常态的比例达到目标值的候选。
"""
from __future__ import annotations

import json
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config" / "sector_etfs.json"
SHORT, BASE, HORIZONS = 5, 60, (5, 10, 20)
MIN_DAYS = 200


def _mean(xs):
    return sum(xs) / len(xs)


def _fetch_amount(code: str) -> dict:
    """不复权价 × 不复权量(新浪)，避免拆分扭曲成交额。"""
    from datasource.tencent import _sina_kline

    return {b["date"]: b["close"] * b["volume"] * 100 for b in _sina_kline(code, 800) or []}


def _fetch_close(codes: list) -> dict:
    """前复权收盘价(腾讯)，用于涨幅。"""
    from datasource.tencent import TencentSource

    data = TencentSource().fetch_kline(codes, limit=800) or {}
    return {c: {b["date"]: b["close"] for b in bars} for c, bars in data.items()}


def compute(dates: list, amount: dict, close: dict, cfg: dict) -> dict:
    """dates 升序；amount/close: {code: {date: 值}}。"""
    etfs, bench = cfg["etfs"], cfg["bench"]
    codes = list(etfs)
    n = len(dates)
    if n < MIN_DAYS:
        raise ValueError(f"共同交易日只有 {n} 天，至少需要 {MIN_DAYS} 天")
    total = [sum(amount[c][d] for c in codes) for d in dates]
    share = {c: [amount[c][d] / total[i] for i, d in enumerate(dates)] for c in codes}
    start = BASE + SHORT - 1
    heat, base = {c: {} for c in codes}, {c: {} for c in codes}
    strong = {c: {} for c in codes}
    for t in range(start, n):
        ret5 = {c: close[c][dates[t]] / close[c][dates[t - SHORT]] - 1 for c in codes}
        top = set(sorted(codes, key=ret5.get, reverse=True)[: max(1, round(len(codes) * 0.3))])
        for c in codes:
            base[c][t] = _mean(share[c][t - SHORT - BASE + 1 : t - SHORT + 1])
            heat[c][t] = _mean(share[c][t - SHORT + 1 : t + 1]) / base[c][t]
            strong[c][t] = c in top

    def persist(c, t, h):  # 之后 h 日均占比仍高于当时的常态；未走完返回 None
        return None if t + h >= n else _mean(share[c][t + 1 : t + h + 1]) > base[c][t]

    def rate(samples, h):
        vals = [v for c, t in samples if (v := persist(c, t, h)) is not None]
        return (round(sum(vals) / len(vals), 3) if vals else None), len(vals)

    table = []
    for x in cfg["enter_candidates"]:
        samples = [(c, t) for c in codes for t in heat[c] if heat[c][t] >= x]
        row = {"x": x, "avg_count": round(len(samples) / max(1, n - start), 1)}
        for h in HORIZONS:
            row[f"p{h}"], row[f"n{h}"] = rate(samples, h)
        table.append(row)
    enter = next((r["x"] for r in table if (r["p10"] or 0) >= cfg["target_persist_10d"]), table[-1]["x"])

    # 按进入/退出两道线回放历史，得到每天是否处于放量状态(不依赖状态文件)
    active, days_in = {c: {} for c in codes}, {c: {} for c in codes}
    for c in codes:
        run = 0
        for t in range(start, n):
            on = heat[c][t] >= enter or (run > 0 and heat[c][t] >= cfg["exit"])
            run = run + 1 if on else 0
            active[c][t], days_in[c][t] = on, run

    groups = {}
    for flag, name in ((True, "放量走强"), (False, "放量不强")):
        samples = [(c, t) for c in codes for t in heat[c] if active[c][t] and strong[c][t] is flag]
        groups[name] = {f"p{h}": rate(samples, h)[0] for h in HORIZONS}

    last = n - 1

    def pct(c, k):
        return (close[c][dates[last]] / close[c][dates[last - k]] - 1) * 100

    bench_ret = {k: (close[bench][dates[last]] / close[bench][dates[last - k]] - 1) * 100 for k in (5, 20)}
    sectors = []
    for c in codes:
        state = ("放量走强" if strong[c][last] else "放量不强") if active[c][last] else "未放量"
        sectors.append({
            "code": c, "name": etfs[c], "state": state,
            "heat": round(heat[c][last], 2), "days_in": days_in[c][last],
            "excess_5d": round(pct(c, 5) - bench_ret[5], 2),
            "excess_20d": round(pct(c, 20) - bench_ret[20], 2),
            "persist": groups.get(state),
            "is_new": days_in[c][last] == 1,
            "just_exited": not active[c][last] and active[c].get(last - 1, False),
        })
    sectors.sort(key=lambda s: (s["state"] == "未放量", -s["heat"]))
    return {"asof": dates[last], "enter": enter, "exit": cfg["exit"], "history_days": n,
            "sectors": sectors, "threshold_table": table}


def run_sector_heat(data_root: Path, *, amount_fn=None, close_fn=None, config: Path = CONFIG) -> dict:
    cfg = json.loads(Path(config).read_text(encoding="utf-8"))
    codes = list(cfg["etfs"])
    wanted = codes + [cfg["bench"]]
    amount = {c: (amount_fn or _fetch_amount)(c) for c in codes}
    close = (close_fn or _fetch_close)(wanted)
    # 缺任何一只都会改变占比，直接报错，不出半套结果
    missing = [c for c in wanted if not close.get(c)] + [c for c in codes if not amount.get(c)]
    if missing:
        raise RuntimeError(f"ETF 日线缺失: {sorted(set(missing))}")
    latest = {c: max(set(close[c]) & set(amount.get(c, close[c]))) for c in wanted}
    stale = [c for c in wanted if latest[c] < max(latest.values())]
    if stale:
        raise RuntimeError(f"ETF 日线未更新到 {max(latest.values())}: {stale}")
    common = set(close[cfg["bench"]])
    for c in codes:
        common &= set(close[c]) & set(amount[c])
    result = compute(sorted(common), amount, close, cfg)
    result["count"] = sum(s["state"] != "未放量" for s in result["sectors"])
    out = Path(data_root) / "topdown" / "sector_heat.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
