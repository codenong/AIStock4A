"""国内舆情审计的输入：按主线收集资讯、小作文，并计算板块高位放量滞涨。

资讯: data/news/{date}.json；没有匹配时用东财免费搜索兜底
传闻: data/inbox/rumors/{date}-HHMM.json，剔除早报里已辟谣的
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path

LOOKBACK_DAYS = 3
MAX_ITEMS = 8
# 高位放量滞涨阈值(经验值，可调)
HIGH_RATIO, VOL_RATIO, MAX_GAIN = 0.90, 1.5, 0.02
MIN_HITS, MIN_SHARE = 2, 1 / 3


def sector_words(sub_sectors) -> list[str]:
    words = []
    for s in sub_sectors:
        for w in re.split(r"[与和及、/（）()\s]+", s):
            w = re.sub(r"^(上游|中游|下游|先进制程|前沿)", "", w)
            if len(w) >= 2 and w not in words:
                words.append(w)
    return words


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _days(run_date: str) -> list[str]:
    """run_date 前后各 3 天(覆盖周末)；更晚的不读，避免补跑历史日期时串入太新的消息。"""
    day = date.fromisoformat(run_date)
    return [(day + timedelta(i)).isoformat() for i in range(-LOOKBACK_DAYS, LOOKBACK_DAYS + 1)]


def _line(item: dict) -> str:
    text = f"{item.get('time') or ''} {item.get('title') or ''}"
    summary = str(item.get("summary") or item.get("raw_summary") or "")[:100]
    return f"{text.strip()}：{summary}" if summary else text.strip()


def normalize(text: str) -> str:
    """匹配用归一化：全角转半角，去掉空白和 *(*ST)，忽略大小写。"""
    return re.sub(r"[\s*]+", "", unicodedata.normalize("NFKC", str(text))).casefold()


def _match(item: dict, words: list[str]) -> bool:
    text = f"{item.get('title') or ''} {item.get('summary') or item.get('raw_summary') or ''}"
    text = normalize(text)
    return any(n and n in text for n in map(normalize, words))


def _newest(items: list[dict]) -> list[str]:
    seen, out = set(), []
    for it in sorted(items, key=lambda x: str(x.get("time") or ""), reverse=True):
        if it.get("title") and it["title"] not in seen:
            seen.add(it["title"])
            out.append(_line(it))
    return out[:MAX_ITEMS]


def local_news(root: Path, run_date: str, words: list[str]) -> list[str]:
    items = [it for d in _days(run_date) for it in _read(root / "news" / f"{d}.json").get("items") or []]
    return _newest([it for it in items if _match(it, words)])


def local_rumors(root: Path, run_date: str, words: list[str]) -> list[str]:
    items, debunked = [], set()
    for d in _days(run_date):
        debunked |= {x.get("title") for x in
                     _read(root / "snapshot" / "rumors" / f"{d}.json").get("debunked") or []}
        for f in sorted((root / "inbox" / "rumors").glob(f"{d}-*.json")):
            items += (_read(f).get("patch") or {}).get("items") or []
    keep = [it for it in items if it.get("title") not in debunked and _match(it, words)]
    return _newest([{**it, "title": f"[热度{it.get('heat') or 'low'}] {it.get('title')}"} for it in keep])


def online_news(run_date: str, words: list[str]) -> list[str]:
    from jobs.fetch_news import _eastmoney

    days, items = set(_days(run_date)), []
    for w in words[:3]:
        try:
            items += [it for it in _eastmoney(w, 10, "东财") if str(it.get("time"))[:10] in days]
        except Exception as exc:
            print(f"[WARN] 国内资讯搜索失败({w}): {type(exc).__name__}: {exc}", flush=True)
    return _newest(items)


def _bars(entry) -> list[tuple[float, float, float]]:
    """(close, high, volume)；兼容 {"nodes": [...]}、dict 行和 list 行。"""
    rows = entry.get("nodes") if isinstance(entry, dict) else entry
    out = []
    for r in rows or []:
        c, h, v = ((r.get("close"), r.get("high"), r.get("volume")) if isinstance(r, dict)
                   else (r[2], r[3], r[5]))
        if c and h and v:
            out.append((float(c), float(h), float(v)))
    return out


def is_stagnating(codes, klines: dict) -> bool:
    """高位(近60日高点90%以上) + 近3日放量1.5倍 + 3日涨幅不超过2%。"""
    hits = total = 0
    for code in codes:
        bars = _bars(klines.get(code) or [])
        if len(bars) < 60:
            continue
        total += 1
        close = bars[-1][0]
        high = max(b[1] for b in bars[-60:])
        recent = sum(b[2] for b in bars[-3:]) / 3
        base = sum(b[2] for b in bars[-23:-3]) / 20
        hits += (close >= high * HIGH_RATIO and recent >= base * VOL_RATIO
                 and close / bars[-4][0] - 1 <= MAX_GAIN)
    return hits >= MIN_HITS and hits >= total * MIN_SHARE


def audit_themes(*, root: Path, run_date: str, chain_analyses, universe, klines, llm_client):
    """返回 (审计结果, 审计失败的主线)。没有任何输入的主线不产出结果。"""
    from datasource.global_market_fetcher import run_domestic_audits_for_themes

    sectors: dict[str, set] = {}
    for a in chain_analyses:
        sectors.setdefault(a.theme.value, set()).update(
            i.sub_sector for i in a.chain_impacts if i.direction != "利空")
    audits, failed = [], []
    for theme, subs in sectors.items():
        stocks = [s for s in universe if subs & set(s.sub_sectors)]
        words = sector_words(sorted(subs))
        match_words = words + [s.name for s in stocks]
        news = local_news(root, run_date, match_words) or online_news(run_date, words)
        rumors = local_rumors(root, run_date, match_words)
        if not news and not rumors:
            print(f"[WARN] {theme} 没有国内资讯，未做舆情审计", flush=True)
            continue
        got = run_domestic_audits_for_themes(
            themes=[theme], domestic_headlines=news, rumor_items=rumors, llm_client=llm_client,
            sector_high_stagnation=is_stagnating([s.code for s in stocks], klines))
        if got:
            audits += got
        else:
            failed.append(theme)
    return audits, failed
