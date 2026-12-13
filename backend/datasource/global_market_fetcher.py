"""
Stage 11/12/13: 全自动源头拉取与 AI 推演客户端（多源自动降级版）
1. MultiSourceQuoteProvider:
   - 国内直连低风控源：腾讯财经 (美股ETF) + 新浪财经 (美股ETF/布伦特原油/COMEX黄金/外汇)
   - 海外原生口径源：Stooq (纯CSV无429) + Yahoo Finance (query1/query2)，支持 GLOBAL_QUOTE_PROXY 独立代理（不影响 DeepSeek 直连）
   - 本地缓存兜底：每次成功自动写入 global_quotes_cache.json
2. OpenAICompatibleLLMClient: 复用 .env 中的 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL 自动推演产业链与国内防迷魂药审计。
3. DEFAULT_SEED_MEMBERS: 当本地尚无 sector_members.json 时提供五大主线核心映射种子池，结合 klines.json 自动选股入池。
"""

from __future__ import annotations

import csv
import http.client
import io
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from contracts.chain_contract import (
    CHAIN_SYSTEM_PROMPT,
    ChainAnalysisOutput,
    build_chain_prompt,
    parse_and_validate_chain_output,
)
from contracts.domestic_sentiment import (
    DOMESTIC_AUDIT_SYSTEM_PROMPT,
    DomesticSentimentAudit,
    build_domestic_audit_prompt,
)
from datasource.global_signals import (
    DailyBar,
    GlobalTheme,
    GlobalTriggerEvent,
    SignalAnomalyDetector,
    fetch_trigger_news,
)
from engines.auto_universe import SectorMemberMeta


# 内置五大全球主线核心映射种子池（代码兼容 sh/sz 前缀与纯数字，自动匹配 klines.json）
DEFAULT_SEED_MEMBERS: List[SectorMemberMeta] = [
    SectorMemberMeta(code="sh601857", name="中国石油", sub_sectors=["油气开采与油服"], theme_revenue_ratio=0.75, overseas_revenue_ratio=0.30),
    SectorMemberMeta(code="sh600938", name="中国海油", sub_sectors=["油气开采与油服"], theme_revenue_ratio=0.90, overseas_revenue_ratio=0.35),
    SectorMemberMeta(code="sh601872", name="招商轮船", sub_sectors=["油运与集运航运"], theme_revenue_ratio=0.80, overseas_revenue_ratio=0.70),
    SectorMemberMeta(code="sh601899", name="紫金矿业", sub_sectors=["黄金与贵金属"], theme_revenue_ratio=0.65, overseas_revenue_ratio=0.45),
    SectorMemberMeta(code="sh600028", name="中国石化", sub_sectors=["下游化工与航空", "油气开采与油服"], theme_revenue_ratio=0.60, overseas_revenue_ratio=0.25),
    SectorMemberMeta(code="sh601111", name="中国国航", sub_sectors=["下游化工与航空"], theme_revenue_ratio=0.70, overseas_revenue_ratio=0.30),
    SectorMemberMeta(code="sh600089", name="特变电工", sub_sectors=["特高压与电网变压器", "燃气轮机与发电设备"], theme_revenue_ratio=0.55, overseas_revenue_ratio=0.25),
    SectorMemberMeta(code="sh600406", name="国电南瑞", sub_sectors=["特高压与电网变压器"], theme_revenue_ratio=0.80, overseas_revenue_ratio=0.10),
    SectorMemberMeta(code="sz300308", name="中际旭创", sub_sectors=["光模块与CPO"], theme_revenue_ratio=0.90, overseas_revenue_ratio=0.85),
    SectorMemberMeta(code="sz300502", name="新易盛", sub_sectors=["光模块与CPO"], theme_revenue_ratio=0.92, overseas_revenue_ratio=0.80),
    SectorMemberMeta(code="sh688981", name="中芯国际", sub_sectors=["先进制程半导体设备"], theme_revenue_ratio=0.85, overseas_revenue_ratio=0.20),
    SectorMemberMeta(code="sh603259", name="药明康德", sub_sectors=["CXO与创新药出海"], theme_revenue_ratio=0.95, overseas_revenue_ratio=0.80),
    SectorMemberMeta(code="sh688271", name="联影医疗", sub_sectors=["基因编辑与精准医疗"], theme_revenue_ratio=0.85, overseas_revenue_ratio=0.20),
]

TENCENT_US_SYMBOLS: Dict[str, str] = {
    "XLE": "usXLE",
    "XLU": "usXLU",
    "SMH": "usSMH",
    "XBI": "usXBI",
}

SINA_US_SYMBOLS: Dict[str, str] = {
    "XLE": "xle",
    "XLU": "xlu",
    "SMH": "smh",
    "XBI": "xbi",
}

SINA_GLOBAL_FUTURES: Dict[str, str] = {
    "BZ=F": "OIL",
    "GC=F": "GC",
}

SINA_FX_SYMBOLS: Dict[str, str] = {
    "USDILS=X": "fx_susdils",
}

STOOQ_SYMBOLS: Dict[str, str] = {
    "XLE": "xle.us",
    "XLU": "xlu.us",
    "SMH": "smh.us",
    "XBI": "xbi.us",
    "BZ=F": "cb.f",
    "GC=F": "gc.f",
    "USDILS=X": "usdils",
    "^VIX": "^vix",
}


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("SOCKS5 代理连接意外关闭")
        buf.extend(chunk)
    return bytes(buf)


def _socks5_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    timeout: Optional[float] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> socket.socket:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        methods = b"\x02\x00" if username is not None else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        ver, chosen = _recv_exact(sock, 2)
        if ver != 5 or chosen == 0xFF:
            raise ConnectionError(f"SOCKS5 握手失败: ver={ver}, method={chosen}")
        if chosen == 0x02:
            u_bytes = (username or "").encode("utf-8")
            p_bytes = (password or "").encode("utf-8")
            sock.sendall(b"\x01" + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            auth_ver, auth_status = _recv_exact(sock, 2)
            if auth_ver != 1 or auth_status != 0:
                raise ConnectionError("SOCKS5 用户名/密码认证失败")

        host_bytes = dest_host.encode("idna")
        req = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", dest_port)
        sock.sendall(req)
        rep = _recv_exact(sock, 4)
        if rep[0] != 5 or rep[1] != 0:
            raise ConnectionError(f"SOCKS5 CONNECT 失败，错误码={rep[1]}")
        atyp = rep[3]
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen)
        elif atyp == 4:
            _recv_exact(sock, 16)
        _recv_exact(sock, 2)
        return sock
    except Exception:
        sock.close()
        raise


def _make_socks5_connector(proxy_host: str, proxy_port: int, username: Optional[str], password: Optional[str]):
    def _create_conn(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        t = None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
        return _socks5_connect(proxy_host, proxy_port, address[0], int(address[1]), timeout=t, username=username, password=password)
    return _create_conn


class _Socks5HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy_host: str, proxy_port: int, username: Optional[str] = None, password: Optional[str] = None):
        super().__init__()
        self._connector = _make_socks5_connector(proxy_host, proxy_port, username, password)

    def http_open(self, req):
        connector = self._connector
        class _Conn(http.client.HTTPConnection):
            def __init__(self, host, port=None, **kwargs):
                super().__init__(host, port=port, **kwargs)
                self._create_connection = connector
        return self.do_open(_Conn, req)


class _Socks5HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy_host: str, proxy_port: int, username: Optional[str] = None, password: Optional[str] = None):
        super().__init__()
        self._connector = _make_socks5_connector(proxy_host, proxy_port, username, password)

    def https_open(self, req):
        connector = self._connector
        class _Conn(http.client.HTTPSConnection):
            def __init__(self, host, port=None, **kwargs):
                super().__init__(host, port=port, **kwargs)
                self._create_connection = connector
        return self.do_open(_Conn, req)


def _build_quote_opener(proxy_url: Optional[str] = None) -> urllib.request.OpenerDirector:
    proxy = (proxy_url if proxy_url is not None else (os.getenv("GLOBAL_QUOTE_PROXY") or os.getenv("YAHOO_PROXY") or "")).strip()
    if not proxy:
        return urllib.request.build_opener()
    lower = proxy.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    if lower.startswith("socks5://") or lower.startswith("socks5h://"):
        parsed = urllib.parse.urlparse(proxy)
        if parsed.hostname and parsed.port:
            return urllib.request.build_opener(
                _Socks5HTTPHandler(parsed.hostname, parsed.port, parsed.username, parsed.password),
                _Socks5HTTPSHandler(parsed.hostname, parsed.port, parsed.username, parsed.password),
            )
    return urllib.request.build_opener()


def _build_direct_opener() -> urllib.request.OpenerDirector:
    # 明确跳过环境代理，保证国内直连腾讯/新浪不被全局代理干扰
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_tencent_kline_json(raw_text: str, lookback: int = 25) -> List[DailyBar]:
    data = json.loads(raw_text)
    payload = data.get("data") or {}
    bars: List[DailyBar] = []
    for sym_obj in payload.values():
        if not isinstance(sym_obj, dict):
            continue
        rows = sym_obj.get("day") or sym_obj.get("qfqday") or []
        for row in rows:
            if not isinstance(row, list) or len(row) < 5:
                continue
            d_str = str(row[0])[:10]
            o, c, h, l = float(row[1]), float(row[2]), float(row[3]), float(row[4])
            v = float(row[5]) if len(row) > 5 and row[5] not in (None, "") else 0.0
            bars.append(DailyBar(date=d_str, open=o, high=h, low=l, close=c, volume=v))
        if bars:
            break
    return bars[-lookback:]


def parse_sina_us_kline_json(raw_text: str, lookback: int = 25) -> List[DailyBar]:
    rows = json.loads(raw_text)
    if not isinstance(rows, list):
        return []
    bars: List[DailyBar] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d_str = str(r.get("d") or r.get("date") or "")[:10]
        if not d_str:
            continue
        o = float(r.get("o") or r.get("open") or 0.0)
        h = float(r.get("h") or r.get("high") or 0.0)
        l = float(r.get("l") or r.get("low") or 0.0)
        c = float(r.get("c") or r.get("close") or 0.0)
        v = float(r.get("v") or r.get("volume") or 0.0)
        if c <= 0 or o <= 0:
            continue
        bars.append(DailyBar(date=d_str, open=o, high=h, low=l, close=c, volume=v))
    return bars[-lookback:]


def parse_sina_futures_jsonp(raw_text: str, lookback: int = 25) -> List[DailyBar]:
    m = re.search(r"(\[.*\])", raw_text, flags=re.DOTALL)
    if not m:
        return []
    rows = json.loads(m.group(1))
    bars: List[DailyBar] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d_str = str(r.get("date") or r.get("d") or "")[:10]
        if not d_str:
            continue
        o = float(r.get("open") or r.get("o") or 0.0)
        h = float(r.get("high") or r.get("h") or 0.0)
        l = float(r.get("low") or r.get("l") or 0.0)
        c = float(r.get("close") or r.get("c") or 0.0)
        v = float(r.get("volume") or r.get("v") or 0.0)
        if c <= 0 or o <= 0:
            continue
        bars.append(DailyBar(date=d_str, open=o, high=h, low=l, close=c, volume=v))
    return bars[-lookback:]


def parse_sina_fx_jsonp(raw_text: str, lookback: int = 25) -> List[DailyBar]:
    m = re.search(r'"([^"]+)"', raw_text)
    if not m:
        return []
    bars: List[DailyBar] = []
    for item in m.group(1).split("|"):
        parts = [p.strip() for p in item.split(",")]
        if len(parts) < 5:
            continue
        d_str = parts[0][:10]
        o, l, h, c = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
        if c <= 0 or o <= 0:
            continue
        bars.append(DailyBar(date=d_str, open=o, high=max(h, l, o, c), low=min(h, l, o, c), close=c, volume=0.0))
    return bars[-lookback:]


def parse_stooq_csv(raw_text: str, lookback: int = 25) -> List[DailyBar]:
    reader = csv.DictReader(io.StringIO(raw_text.strip()))
    bars: List[DailyBar] = []
    for row in reader:
        d_str = (row.get("Date") or "").strip()
        if not d_str or row.get("Close") in (None, "", "N/D"):
            continue
        try:
            o = float(row["Open"])
            h = float(row["High"])
            l = float(row["Low"])
            c = float(row["Close"])
            v = float(row.get("Volume") or 0.0)
        except (KeyError, ValueError):
            continue
        if c <= 0:
            continue
        bars.append(DailyBar(date=d_str, open=o, high=h, low=l, close=c, volume=v))
    return bars[-lookback:]


class MultiSourceQuoteProvider:
    """
    多源海外风向标日线拉取器：
    - 国内源（tencent / sina）：直连低风控
    - 海外源（stooq / yahoo）：支持 GLOBAL_QUOTE_PROXY 独立代理
    - 自动写入并降级读取本地缓存 global_quotes_cache.json
    """

    def __init__(
        self,
        proxy_url: Optional[str] = None,
        cache_path: Optional[Path] = None,
        debug: bool = False,
    ) -> None:
        self.proxy_url = proxy_url
        self.proxy_opener = _build_quote_opener(proxy_url)
        self.opener = self.proxy_opener
        self.direct_opener = _build_direct_opener()
        self.debug = debug
        self.last_source_by_symbol: Dict[str, str] = {}
        if cache_path is None:
            data_dir = os.getenv("ASTOCK_DATA_DIR", "").strip()
            base = Path(data_dir) if data_dir else Path(__file__).resolve().parents[1] / "data"
            cache_path = base / "raw" / "global_quotes_cache.json"
        self.cache_path = cache_path

    def _source_order(self) -> List[str]:
        raw = os.getenv("GLOBAL_QUOTE_SOURCE_ORDER", "tencent,sina,stooq,yahoo").strip()
        return [s.strip().lower() for s in raw.split(",") if s.strip()]

    def _fetch_tencent(self, symbol: str, lookback: int) -> List[DailyBar]:
        tc_sym = TENCENT_US_SYMBOLS.get(symbol)
        if not tc_sym:
            return []
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={urllib.parse.quote(tc_sym)},day,,,{max(lookback, 30)},qfq"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with self.direct_opener.open(req, timeout=10) as resp:
            return parse_tencent_kline_json(resp.read().decode("utf-8", errors="ignore"), lookback=lookback)

    def _fetch_sina(self, symbol: str, lookback: int) -> List[DailyBar]:
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Referer": "https://finance.sina.com.cn/",
        }
        if symbol in SINA_US_SYMBOLS:
            url = f"https://stock.finance.sina.com.cn/usstock/api/json_v2.php/US_MinKService.getDailyK?symbol={SINA_US_SYMBOLS[symbol]}"
            req = urllib.request.Request(url, headers=headers)
            with self.direct_opener.open(req, timeout=10) as resp:
                return parse_sina_us_kline_json(resp.read().decode("utf-8", errors="ignore"), lookback=lookback)
        if symbol in SINA_GLOBAL_FUTURES:
            fut = SINA_GLOBAL_FUTURES[symbol]
            url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_d=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={fut}"
            req = urllib.request.Request(url, headers=headers)
            with self.direct_opener.open(req, timeout=10) as resp:
                return parse_sina_futures_jsonp(resp.read().decode("gbk", errors="ignore"), lookback=lookback)
        if symbol in SINA_FX_SYMBOLS:
            fx = SINA_FX_SYMBOLS[symbol]
            url = f"https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20_fx=/NewForexService.getDayKLine?symbol={fx}"
            req = urllib.request.Request(url, headers=headers)
            with self.direct_opener.open(req, timeout=10) as resp:
                return parse_sina_fx_jsonp(resp.read().decode("gbk", errors="ignore"), lookback=lookback)
        return []

    def _fetch_stooq(self, symbol: str, lookback: int) -> List[DailyBar]:
        sq_sym = STOOQ_SYMBOLS.get(symbol)
        if not sq_sym:
            return []
        url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(sq_sym, safe='')}&i=d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with self.proxy_opener.open(req, timeout=12) as resp:
            return parse_stooq_csv(resp.read().decode("utf-8", errors="ignore"), lookback=lookback)

    def _fetch_yahoo(self, symbol: str, lookback: int) -> List[DailyBar]:
        encoded = urllib.parse.quote(symbol, safe="")
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        last_exc: Optional[Exception] = None
        data = None
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = f"https://{host}/v8/finance/chart/{encoded}?range=2mo&interval=1d"
            req = urllib.request.Request(url, headers=headers)
            try:
                with self.proxy_opener.open(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_exc = exc
                time.sleep(0.25)
        if data is None:
            if last_exc:
                raise last_exc
            return []

        res = data["chart"]["result"][0]
        ts_list = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        closes = q.get("close") or []
        vols = q.get("volume") or []

        bars: List[DailyBar] = []
        for i, ts in enumerate(ts_list):
            c = closes[i] if i < len(closes) else None
            o = opens[i] if i < len(opens) else None
            h = highs[i] if i < len(highs) else None
            l = lows[i] if i < len(lows) else None
            v = vols[i] if i < len(vols) else 0
            if c is None or o is None or h is None or l is None:
                continue
            d_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            bars.append(DailyBar(date=d_str, open=float(o), high=float(h), low=float(l), close=float(c), volume=float(v or 0.0)))
        return bars[-lookback:]

    def _save_cache(self, symbol: str, source: str, bars: List[DailyBar]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache = {}
            if self.cache_path.exists():
                cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            cache[symbol] = {
                "source": source,
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "bars": [
                    {"date": b.date, "open": b.open, "high": b.high, "low": b.low, "close": b.close, "volume": b.volume}
                    for b in bars
                ],
            }
            self.cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load_cache(self, symbol: str, lookback: int) -> List[DailyBar]:
        try:
            if not self.cache_path.exists():
                return []
            cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            entry = cache.get(symbol) or {}
            rows = entry.get("bars") or []
            return [
                DailyBar(
                    date=str(r["date"]),
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=float(r.get("volume", 0.0)),
                )
                for r in rows[-lookback:]
            ]
        except Exception:
            return []

    def fetch_recent_bars(self, symbol: str, lookback: int = 25) -> List[DailyBar]:
        fetchers: Dict[str, Callable[[str, int], List[DailyBar]]] = {
            "tencent": self._fetch_tencent,
            "sina": self._fetch_sina,
            "stooq": self._fetch_stooq,
            "yahoo": self._fetch_yahoo,
        }
        errors: List[str] = []
        for src in self._source_order():
            fn = fetchers.get(src)
            if fn is None:
                continue
            try:
                bars = fn(symbol, lookback)
                if len(bars) >= 6:
                    self.last_source_by_symbol[symbol] = src
                    self._save_cache(symbol, src, bars)
                    if self.debug:
                        print(
                            f"[DEBUG] 风向标 {symbol}: 命中 {src} ({len(bars)} 根日线, 最新 {bars[-1].date})",
                            file=sys.stderr,
                        )
                    return bars
            except Exception as exc:
                errors.append(f"{src}: {exc}")

        cached = self._load_cache(symbol, lookback)
        if cached:
            self.last_source_by_symbol[symbol] = "cache"
            print(f"[WARN] 拉取海外风向标 {symbol} 在线源均失败，已降级使用本地缓存 ({len(cached)} 根)", file=sys.stderr)
            return cached

        err_msg = " | ".join(errors) if errors else "无可用数据源"
        print(f"[WARN] 拉取海外风向标 {symbol} 失败: {err_msg}", file=sys.stderr)
        return []


# 向后兼容旧类名引用
YahooChartQuoteProvider = MultiSourceQuoteProvider


class OpenAICompatibleLLMClient:
    """复用 .env 中配置的 OpenAI 兼容接口 (DeepSeek / 通义等)。"""

    def __init__(self) -> None:
        self.api_key = os.getenv("LLM_API_KEY", "").strip()
        self.base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        self.model = os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat"

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _validate_ascii_config(self) -> None:
        for field_name, val in (("LLM_API_KEY", self.api_key), ("LLM_BASE_URL", self.base_url)):
            try:
                val.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise ValueError(
                    f"{field_name} 包含非 ASCII/中文字符（请检查 .env 是否存在未剥离的中文注释或占位文本）"
                ) from exc

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        self._validate_ascii_config()
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]


def run_global_source_pipeline(
    *,
    date: str,
    quote_provider: Optional[object] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    max_events: int = 3,
    debug: bool = False,
) -> tuple[List[GlobalTriggerEvent], List[ChainAnalysisOutput]]:
    """
    自动执行 Stage 1 全链路：
    拉取海外风向标 -> 检测异动 -> 调 Tavily 权威源 -> 调 LLM 推演产业链 -> 校验输出。
    """
    provider = quote_provider or MultiSourceQuoteProvider(debug=debug)
    llm = llm_client or OpenAICompatibleLLMClient()

    detector = SignalAnomalyDetector()
    events = detector.scan_all(provider)

    if debug:
        print(f"[DEBUG] 海外风向标扫描完成，命中异动事件 {len(events)} 个", file=sys.stderr)

    analyses: List[ChainAnalysisOutput] = []
    if not llm.available:
        if debug:
            print("[DEBUG] 未配置 LLM_API_KEY，跳过 AI 产业链推演", file=sys.stderr)
        return events, analyses

    for evt in events[:max_events]:
        snippets: List[str] = []
        try:
            snippets = fetch_trigger_news(evt, max_queries=2)
        except Exception as exc:
            print(f"[WARN] Tavily 检索 {evt.symbol} 失败（降级为纯异动推演）: {exc}", file=sys.stderr)
        try:
            prompt = build_chain_prompt(evt, snippets)
            raw_json = llm.chat_json(CHAIN_SYSTEM_PROMPT, prompt)
            parsed = parse_and_validate_chain_output(raw_json)
            analyses.append(parsed)
        except Exception as exc:
            print(f"[WARN] 产业链推演 {evt.symbol} 失败: {exc}", file=sys.stderr)

    return events, analyses


def run_domestic_audits_for_themes(
    themes: List[str],
    domestic_headlines: List[str],
    rumor_items: List[str],
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
) -> List[DomesticSentimentAudit]:
    """针对活跃主线执行国内舆情防迷魂药审计（无 LLM Key 或无新闻时安全返回默认通过对象）。"""
    llm = llm_client or OpenAICompatibleLLMClient()
    audits: List[DomesticSentimentAudit] = []
    for theme in themes:
        if not llm.available or (not domestic_headlines and not rumor_items):
            audits.append(
                DomesticSentimentAudit(
                    theme=theme,
                    rumor_density="稀疏",
                    consensus_tone="分歧较大",
                    sector_high_stagnation=False,
                    regulatory_cooling=False,
                )
            )
            continue
        try:
            prompt = build_domestic_audit_prompt(
                theme=theme,
                domestic_headlines=domestic_headlines[:8],
                rumor_items=rumor_items[:8],
                sector_high_stagnation=False,
            )
            raw = llm.chat_json(DOMESTIC_AUDIT_SYSTEM_PROMPT, prompt)
            audits.append(DomesticSentimentAudit.model_validate_json(raw))
        except Exception:
            audits.append(
                DomesticSentimentAudit(
                    theme=theme,
                    rumor_density="稀疏",
                    consensus_tone="分歧较大",
                    sector_high_stagnation=False,
                    regulatory_cooling=False,
                )
            )
    return audits
