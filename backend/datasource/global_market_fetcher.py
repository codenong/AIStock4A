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
import email.utils
import gzip
import http.client
import io
import json
import os
import random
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
from datasource.units import tencent_hands
from datasource.global_signals import (
    DailyBar,
    GlobalTheme,
    GlobalTriggerEvent,
    SignalAnomalyDetector,
    fetch_proactive_macro_news,
    fetch_trigger_news,
)
from engines.auto_universe import SectorMemberMeta


# Stage 16: 不再使用写死的固定股票列表，默认空列表仅保留接口兼容；实际候选由 LLM 动态映射 + 本地/腾讯行情实测校验生成
DEFAULT_SEED_MEMBERS: List[SectorMemberMeta] = []

ASHARE_MAPPER_SYSTEM_PROMPT = """你是严谨的A股产业链投研专家。
根据输入的产业链细分环节列表（包含利多、分化与利空/受损环节），为每个细分环节挑选 3~5 只受该预期影响最大、主业纯度最高的A股上市公司（明确标出利多或利空方向）。
必须严格输出 JSON 对象，格式如下：
{
  "candidates": [
    {
      "code": "6位数字代码或带sh/sz/bj前缀，如 600028",
      "name": "股票简称",
      "sub_sector": "必须与输入的 sub_sector 完全一致",
      "impact_direction": "利多 或 利空 或 分化",
      "theme_revenue_ratio": 0.65,
      "overseas_revenue_ratio": 0.20,
      "reason": "一句简短的主业映射及受益/受损逻辑"
    }
  ]
}
禁止虚构股票代码，禁止输出港股/美股代码，禁止输出 ST 股。"""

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
    proxy = (proxy_url if proxy_url is not None else (os.getenv("GLOBAL_QUOTE_PROXY") or os.getenv("YAHOO_PROXY") or os.getenv("GLOBAL_PROXY") or "")).strip()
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


class LLMError(RuntimeError):
    """AI 接口报错，保留 HTTP 状态码、返回原文和 Retry-After（秒）。"""

    def __init__(self, status: Optional[int], body: str, retry_after: Optional[float] = None):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body, self.retry_after = status, body, retry_after


_LLM_RETRY_DELAYS: Tuple[float, ...] = (5.0, 15.0, 30.0)
_LLM_MAX_RETRY_AFTER_SEC: float = 120.0


def _parse_retry_after(exc: Exception) -> Optional[float]:
    """从 urllib / httpx / requests 异常响应头提取 Retry-After（秒）。"""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else getattr(exc, "headers", None)
    if not headers:
        return None
    raw = None
    try:
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                raw = str(v).strip()
                break
    except Exception:
        return None
    if not raw:
        return None
    try:
        sec = float(raw)
        return max(0.0, min(_LLM_MAX_RETRY_AFTER_SEC, sec))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        sec = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(_LLM_MAX_RETRY_AFTER_SEC, sec))
    except Exception:
        return None


def _is_retryable_status(status: Optional[int]) -> bool:
    return status == 429 or (status is not None and 500 <= status < 600)


def _error_detail(exc: Exception):
    """从 urllib / httpx / requests 异常里取状态码和返回原文。"""
    resp = getattr(exc, "response", None)
    if resp is not None:
        return getattr(resp, "status_code", None), str(getattr(resp, "text", ""))
    status = getattr(exc, "code", None)
    try:
        return status, exc.read().decode("utf-8", "replace")  # type: ignore[attr-defined]
    except Exception:
        return status, str(exc)


def reasoning_effort(model: str) -> str:
    """推理深度。LLM_REASONING_EFFORT 优先(设 none 则不传)；GLM-5.3/5.4 不能关思考且默认 max，这里默认 low。"""
    value = os.getenv("LLM_REASONING_EFFORT", "").strip().lower()
    if value:
        return "" if value == "none" else value
    return "low" if str(model).lower().startswith(("glm-5.3", "glm-5.4")) else ""


class OpenAICompatibleLLMClient:
    """复用 .env 中配置的 OpenAI 兼容接口 (DeepSeek / 通义等)。"""

    def __init__(self) -> None:
        self.api_key = os.getenv("LLM_API_KEY", "").strip()
        self.base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        self.model = os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat"
        self.proxy = os.getenv("LLM_PROXY", "").strip()
        self.session_logs: List[Dict[str, str]] = []

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _validate_ascii_config(self) -> None:
        for field_name, val in (("LLM_API_KEY", self.api_key), ("LLM_BASE_URL", self.base_url), ("LLM_PROXY", self.proxy)):
            try:
                val.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise ValueError(
                    f"{field_name} 包含非 ASCII/中文字符（请检查 .env 是否存在未剥离的中文注释或占位文本）"
                ) from exc

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int = 45) -> Dict[str, Any]:
        """仅针对 LLM 请求使用 LLM_PROXY（支持 http/https/socks5/socks5h），绝不影响国内行情接口。"""
        proxy = self.proxy
        if proxy and proxy.lower().startswith(("socks5://", "socks5h://", "socks4://")):
            try:
                import httpx  # type: ignore

                with httpx.Client(proxy=proxy, timeout=timeout) as client:
                    resp = client.post(url, json=payload, headers=headers)
                    resp.raise_for_status()
                    return resp.json()
            except ImportError as exc_httpx:
                try:
                    import requests  # type: ignore

                    resp = requests.post(
                        url,
                        json=payload,
                        headers=headers,
                        proxies={"http": proxy, "https": proxy},
                        timeout=timeout,
                    )
                    resp.raise_for_status()
                    return resp.json()
                except ImportError as exc_req:
                    raise RuntimeError(
                        "使用 LLM_PROXY=socks5://... 需要安装 httpx[socks] 或 requests[socks]"
                    ) from (exc_req or exc_httpx)

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        if proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _retry_wait_seconds(self, base_delay: float, retry_after: Optional[float]) -> float:
        if retry_after is not None:
            return min(_LLM_MAX_RETRY_AFTER_SEC, retry_after + random.uniform(0.0, 1.0))
        return base_delay * random.uniform(0.8, 1.2)

    def _chat_with_retry(self, model: str, system_prompt: str, user_prompt: str, timeout: int) -> str:
        """对 429 和 5xx 做带抖动的指数退避重试（默认 3 次：5s/15s/30s，优先遵循 Retry-After）。"""
        total = len(_LLM_RETRY_DELAYS)
        for attempt in range(total + 1):
            try:
                return self._chat_once(model, system_prompt, user_prompt, timeout)
            except Exception as exc:
                status = getattr(exc, "status", None)
                if attempt >= total or not _is_retryable_status(status):
                    raise
                wait_sec = self._retry_wait_seconds(_LLM_RETRY_DELAYS[attempt], getattr(exc, "retry_after", None))
                print(
                    f"[WARN] {model} 返回 HTTP {status}，{wait_sec:.1f}s 后重试 ({attempt + 1}/{total})...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(wait_sec)
        raise RuntimeError("unreachable")

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        """主模型遇 429/5xx 带抖动指数退避重试 3 次（优先 Retry-After），仍失败则改用 LLM_FALLBACK_MODEL（同样重试策略）。"""
        fallback = os.getenv("LLM_FALLBACK_MODEL", "").strip()
        try:
            return self._chat_with_retry(self.model, system_prompt, user_prompt, timeout)
        except Exception as exc:
            status = getattr(exc, "status", None)
            if not fallback or fallback == self.model or (status is not None and status < 500 and status != 429):
                raise
            print(f"[WARN] {self.model} 调用失败({str(exc)[:120]})，改用 {fallback}", file=sys.stderr, flush=True)
            return self._chat_with_retry(fallback, system_prompt, user_prompt, timeout)

    def _chat_once(self, model: str, system_prompt: str, user_prompt: str, timeout: int) -> str:
        self._validate_ascii_config()
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        effort = reasoning_effort(model)
        if effort:
            payload["reasoning_effort"] = effort
        elif model.lower().startswith("glm-4.7") and not os.getenv("LLM_REASONING_EFFORT", "").strip():
            payload["thinking"] = {"type": "disabled"}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        try:
            data = self._post_json(url, payload, headers, timeout=timeout)
        except Exception as exc:
            status, body = _error_detail(exc)
            if status is None:
                raise
            raise LLMError(status, body, retry_after=_parse_retry_after(exc)) from exc
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError(f"AI 返回异常: {str(data)[:300]}") from None
        self.session_logs.append(
            {
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "model": model,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "output": content,
            }
        )
        return content

    @staticmethod
    def _clean_json_text(raw: str) -> str:
        s = (raw or "").strip()
        if s.startswith("```"):
            s = re.sub(r"^```(?:json)?\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        # 去除对象或数组末尾多余逗号
        s = re.sub(r",\s*([}\]])", r"\1", s)
        return s.strip()

    def chat_and_validate(
        self,
        system_prompt: str,
        user_prompt: str,
        validator: Callable[[str], object],
        max_retries: int = 2,
        timeout: int = 45,
        tag: str = "",
    ):
        """调用 LLM 并校验输出；遇到偶发 JSON 语法或 Schema 错误时自动清洗并带报错重试。"""
        last_exc: Optional[Exception] = None
        last_raw = ""
        cur_prompt = user_prompt
        for attempt in range(max_retries + 1):
            last_raw = self.chat_json(system_prompt, cur_prompt, timeout=timeout)
            if self.session_logs and tag:
                self.session_logs[-1]["tag"] = tag
            cleaned = self._clean_json_text(last_raw)
            try:
                return validator(cleaned)
            except Exception as exc:
                last_exc = exc
                if attempt >= max_retries:
                    break
                cur_prompt = (
                    f"{user_prompt}\n\n"
                    f"【重要修正】你上一次输出的 JSON 未通过严格解析校验，错误信息：{exc}\n"
                    f"请严格修复为合法的纯 JSON 对象并完整重新输出："
                    f"字符串内部禁止出现未转义的英文双引号(\")，中文引号请改用「」或“”，禁止尾随逗号。"
                )
        raise last_exc  # type: ignore[misc]


def run_global_source_pipeline(
    *,
    date: str,
    quote_provider: Optional[object] = None,
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    max_events: int = 5,
    debug: bool = False,
) -> tuple[List[GlobalTriggerEvent], List[ChainAnalysisOutput]]:
    """
    Stage 59 升级：消息预期分析为主驱动 + 市场早期微动/异动为辅。
    1. 主动抓取五大全球主线权威新闻（不坐等行情暴动才查消息）；
    2. 同步扫描市场早期温和异动/强异动作为交叉印证；
    3. 调 LLM 做预期差定性与产业链多空穿透推演。
    """
    provider = quote_provider or MultiSourceQuoteProvider(debug=debug)
    llm = llm_client or OpenAICompatibleLLMClient()

    detector = SignalAnomalyDetector()
    news_driven_primary = os.getenv("NEWS_DRIVEN_PRIMARY", "1").strip().lower() not in ("0", "false", "no")
    events = detector.scan_all(provider, include_early=news_driven_primary)

    if debug:
        print(f"[DEBUG] 海外风向标扫描完成(含早期微动={news_driven_primary})，命中 {len(events)} 个", file=sys.stderr)

    analyses: List[ChainAnalysisOutput] = []
    if not llm.available:
        if debug:
            print("[DEBUG] 未配置 LLM_API_KEY，跳过 AI 产业链推演", file=sys.stderr)
        return events, analyses

    mkt_by_theme: Dict[GlobalTheme, GlobalTriggerEvent] = {}
    for e in events:
        if e.theme not in mkt_by_theme:
            mkt_by_theme[e.theme] = e

    ordered_themes: List[GlobalTheme] = list(mkt_by_theme.keys())
    if news_driven_primary:
        for th in GlobalTheme:
            if th not in ordered_themes:
                ordered_themes.append(th)

    for th in ordered_themes[:max_events]:
        mkt_evt = mkt_by_theme.get(th)
        snippets: List[str] = []
        if news_driven_primary:
            try:
                snippets.extend(fetch_proactive_macro_news(th, max_results=5))
            except Exception as exc:
                print(f"[WARN] 主动新闻检索 {th.value} 失败: {exc}", file=sys.stderr)
        if mkt_evt is not None:
            try:
                snippets.extend(fetch_trigger_news(mkt_evt, max_queries=1))
            except Exception as exc:
                print(f"[WARN] Tavily 检索 {mkt_evt.symbol} 失败: {exc}", file=sys.stderr)

        dedup_snippets: List[str] = []
        seen_sn = set()
        for sn in snippets:
            if sn not in seen_sn:
                dedup_snippets.append(sn)
                seen_sn.add(sn)

        if mkt_evt is None and not dedup_snippets:
            continue

        evt = mkt_evt or GlobalTriggerEvent(
            symbol=f"NEWS:{th.value}",
            name=f"全球消息主线({th.value})",
            theme=th,
            date=date,
            close=0.0,
            daily_return_pct=0.0,
            range_vs_atr=1.0,
            vol_ratio=1.0,
            direction="UP",
            trigger_reasons=["消息预期主驱动（尚未出现剧烈行情波动）"],
            strength_score=50.0,
            suggested_queries=[],
        )
        try:
            prompt = build_chain_prompt(evt, dedup_snippets)
            if hasattr(llm, "chat_and_validate"):
                parsed = llm.chat_and_validate(
                    CHAIN_SYSTEM_PROMPT,
                    prompt,
                    parse_and_validate_chain_output,
                    max_retries=2,
                    tag=f"chain:{evt.theme.value}:{evt.symbol}_{evt.name}",
                )
            else:
                raw_json = llm.chat_json(CHAIN_SYSTEM_PROMPT, prompt)
                parsed = parse_and_validate_chain_output(raw_json)
            if mkt_evt is None:
                parsed.source_type = "news_driven"
                parsed.trigger_detail = f"消息主驱动({th.value}) · 抓取 {len(dedup_snippets)} 条权威新闻（市场尚未剧烈波动）"
            else:
                parsed.trigger_detail = (
                    f"{evt.name}({evt.symbol}) | 涨跌 {evt.daily_return_pct:+.2f}% "
                    f"| 波幅 {evt.range_vs_atr:.2f}x ATR | 量比 {evt.vol_ratio:.2f}x"
                    + (f" | {'；'.join(evt.trigger_reasons)}" if evt.trigger_reasons else "")
                )
            parsed_sources = []
            for sn in dedup_snippets[:8]:
                s_str = str(sn).strip()
                url = ""
                rest = s_str
                if s_str.startswith("[http") and "]" in s_str:
                    end_idx = s_str.find("]")
                    url = s_str[1:end_idx].strip()
                    rest = s_str[end_idx + 1:].strip()
                title = rest.split(":", 1)[0].strip() if ":" in rest else rest[:80]
                parsed_sources.append({
                    "title": title[:100],
                    "url": url,
                    "snippet": rest[:200],
                })
            parsed.source_news = parsed_sources
            analyses.append(parsed)
        except Exception as exc:
            print(f"[WARN] 产业链推演 {evt.symbol} 失败: {exc}", file=sys.stderr)

    return events, analyses


def run_domestic_audits_for_themes(
    themes: List[str],
    domestic_headlines: List[str],
    rumor_items: List[str],
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    sector_high_stagnation: bool = False,
) -> List[DomesticSentimentAudit]:
    """针对主线执行国内舆情防迷魂药审计。

    无 LLM Key、无新闻或调用失败时不产出该主线的结果(下游按未审计处理，不拦截)。
    """
    llm = llm_client or OpenAICompatibleLLMClient()
    audits: List[DomesticSentimentAudit] = []
    if not llm.available or (not domestic_headlines and not rumor_items):
        return audits
    for theme in themes:
        try:
            prompt = build_domestic_audit_prompt(
                theme=theme,
                domestic_headlines=domestic_headlines[:8],
                rumor_items=rumor_items[:8],
                sector_high_stagnation=sector_high_stagnation,
            )
            if hasattr(llm, "chat_and_validate"):
                audit = llm.chat_and_validate(
                    DOMESTIC_AUDIT_SYSTEM_PROMPT,
                    prompt,
                    DomesticSentimentAudit.model_validate_json,
                    max_retries=1,
                    tag=f"audit:{theme}",
                )
            else:
                raw = llm.chat_json(DOMESTIC_AUDIT_SYSTEM_PROMPT, prompt)
                audit = DomesticSentimentAudit.model_validate_json(raw)
            # 主线名和滞涨是程序算出的事实，不采用模型改写的值(下游按主线名匹配)
            audits.append(audit.model_copy(
                update={"theme": theme, "sector_high_stagnation": sector_high_stagnation}))
        except Exception as exc:
            print(f"[WARN] {theme} 舆情审计失败: {type(exc).__name__}: {exc}", flush=True)
    return audits


def normalize_ashare_code(raw_code: str) -> Optional[str]:
    """校验并标准化A股代码为 sh/sz/bj + 6位数字；非合法A股代码返回 None。"""
    s = (raw_code or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")) and len(s) == 8 and s[2:].isdigit():
        digits = s[2:]
        return s
    if len(s) == 6 and s.isdigit():
        if s.startswith(("60", "68")):
            return f"sh{s}"
        if s.startswith(("00", "30")):
            return f"sz{s}"
        if s.startswith(("43", "83", "87", "92")):
            return f"bj{s}"
    return None


def get_mapper_max_sub_sectors(default: int = 32) -> int:
    """读取环境变量 MAPPER_MAX_SUB_SECTORS（默认 32，设为 0 表示不限制环节数量）。"""
    raw = os.getenv("MAPPER_MAX_SUB_SECTORS", "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        if val <= 0:
            return 0
        return min(100, val)
    except Exception:
        return default


def discover_ashare_candidates_via_llm(
    chain_analyses: List[ChainAnalysisOutput],
    llm_client: Optional[OpenAICompatibleLLMClient] = None,
    max_sub_sectors: Optional[int] = None,
) -> List[SectorMemberMeta]:
    """根据 AI 产业链推演出的高预期差（过滤掉利好出尽/已知消化）利多/分化/利空环节，由 LLM 动态映射受影响最大的 A 股核心多空标的。"""
    llm = llm_client or OpenAICompatibleLLMClient()
    if not llm.available or not chain_analyses:
        return []

    # 优先选高预期差事件（跳过"利好出尽/已知消化"，避免占用配额挤掉新变量事件）
    high_gap_analyses = [
        a for a in chain_analyses
        if getattr(a.expectation_gap, "value", str(a.expectation_gap)) != "利好出尽/已知消化"
    ]
    active_analyses = high_gap_analyses or chain_analyses

    target_impacts = []
    seen_keys = set()
    # 先收集卡脖子环节，再收集普通环节
    for want_bn in (True, False):
        for a in active_analyses:
            for imp in a.chain_impacts:
                if bool(getattr(imp, "is_bottleneck", False)) != want_bn:
                    continue
                key = (imp.sub_sector, imp.direction)
                if imp.direction in ("利多", "分化", "利空") and key not in seen_keys:
                    seen_keys.add(key)
                    target_impacts.append(
                        {
                            "theme": a.theme.value,
                            "sub_sector": imp.sub_sector,
                            "direction": imp.direction,
                            "mechanism": imp.mechanism,
                        }
                    )
    if not target_impacts:
        return []

    limit = max_sub_sectors if max_sub_sectors is not None else get_mapper_max_sub_sectors()
    selected_impacts = target_impacts if limit <= 0 else target_impacts[:limit]
    bull_impacts = [x for x in selected_impacts if x.get("direction") in ("利多", "分化")]
    bear_impacts = [x for x in selected_impacts if x.get("direction") == "利空"]

    all_rows: List[dict] = []
    for side_tag, side_impacts in (("bull", bull_impacts), ("bear", bear_impacts)):
        if not side_impacts:
            continue
        user_prompt = json.dumps({"sub_sectors": side_impacts}, ensure_ascii=False, indent=2)
        try:
            if hasattr(llm, "chat_and_validate"):
                parsed = llm.chat_and_validate(
                    ASHARE_MAPPER_SYSTEM_PROMPT,
                    user_prompt,
                    json.loads,
                    max_retries=1,
                    tag=f"mapping:ashare_candidates_{side_tag}",
                )
            else:
                raw_json = llm.chat_json(ASHARE_MAPPER_SYSTEM_PROMPT, user_prompt)
                parsed = json.loads(raw_json)
            for r in parsed.get("candidates") or []:
                if isinstance(r, dict):
                    if side_tag == "bear" and not r.get("impact_direction"):
                        r["impact_direction"] = "利空"
                    all_rows.append(r)
        except Exception as exc:
            print(f"[WARN] LLM 动态映射 A 股({side_tag})标的失败: {exc}", file=sys.stderr)

    by_code: Dict[str, SectorMemberMeta] = {}
    for row in all_rows:
        if not isinstance(row, dict):
            continue
        norm_code = normalize_ashare_code(str(row.get("code") or ""))
        name = str(row.get("name") or "").strip()
        sub = str(row.get("sub_sector") or "").strip()
        if not norm_code or not name or not sub or "ST" in name.upper():
            continue
        theme_ratio = max(0.0, min(1.0, float(row.get("theme_revenue_ratio") or 0.5)))
        overseas_ratio = max(0.0, min(1.0, float(row.get("overseas_revenue_ratio") or 0.0)))
        imp_dir = str(row.get("impact_direction") or "利多").strip()
        if imp_dir not in ("利多", "利空", "分化"):
            imp_dir = "利多"
        imp_reason = str(row.get("reason") or "").strip()
        if norm_code in by_code:
            if sub not in by_code[norm_code].sub_sectors:
                by_code[norm_code].sub_sectors.append(sub)
        else:
            by_code[norm_code] = SectorMemberMeta(
                code=norm_code,
                name=name,
                sub_sectors=[sub],
                theme_revenue_ratio=theme_ratio,
                overseas_revenue_ratio=overseas_ratio,
                is_st=("ST" in name.upper()),
                impact_direction=imp_dir,
                impact_reason=imp_reason,
            )
    return list(by_code.values())


def fetch_ashare_kline_tencent(code: str, lookback: int = 40) -> List[list]:
    """直连腾讯财经拉取单个A股的真实日线 [date, open, close, high, low, volume(手)]。"""
    norm = normalize_ashare_code(code)
    if not norm:
        return []
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={norm},day,,,{lookback},qfq"
    opener = _build_direct_opener()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with opener.open(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        sym_obj = (data.get("data") or {}).get(norm) or {}
        rows = sym_obj.get("qfqday") or sym_obj.get("day") or []
        return [
            [*r[:5], tencent_hands(norm, r[5]), *r[6:]]
            for r in rows
            if isinstance(r, list) and len(r) >= 6
        ]
    except Exception:
        return []


def verify_and_enrich_dynamic_candidates(
    candidates: List[SectorMemberMeta],
    klines_raw: Dict[str, object],
    *,
    fetch_missing: bool = True,
    kline_fetcher: Optional[Callable[[str], List[list]]] = None,
    debug: bool = False,
) -> Tuple[List["StockProfile"], Dict[str, object]]:
    """
    对 LLM 映射的动态候选股进行本地/在线真实K线校验：
    - 本地 klines.json 已有则直接复用；
    - 本地缺失且 fetch_missing=True 时，直连腾讯财经补拉近40日真实A股K线并校验流动性与停牌状态。
    """
    from engines.auto_universe import build_auto_universe_from_sectors

    from datasource.valuation_engine import fetch_baostock_kline, load_cached_kline

    enriched: Dict[str, object] = dict(klines_raw)
    fetcher = kline_fetcher or fetch_ashare_kline_tencent
    cache_hit_cnt = 0
    fetched_cnt = 0

    for c in candidates:
        bare = c.code[2:] if len(c.code) > 2 else c.code
        has_local = bool(enriched.get(c.code) or enriched.get(bare))
        if not has_local:
            # 1) 优先复用本地全市场 kline_cache (零网络请求，解决“暂缺该股行情”)
            cached_rows = load_cached_kline(c.code, lookback=160)
            if len(cached_rows) >= 2:
                enriched[c.code] = cached_rows
                cache_hit_cnt += 1
                has_local = True
        if not has_local and fetch_missing:
            # 2) 本地缓存也缺失时再尝试在线腾讯 K线，仍空则兜底 Baostock
            rows = fetcher(c.code)
            if len(rows) < 2 and kline_fetcher is None:
                rows = fetch_baostock_kline(c.code, lookback=160)
            if len(rows) >= 2:
                enriched[c.code] = rows
                fetched_cnt += 1

    if debug and candidates:
        print(
            f"[DEBUG] 动态选股校验完成: 候选 {len(candidates)} 只, 本地kline_cache命中 {cache_hit_cnt} 只, 在线补拉K线 {fetched_cnt} 只",
            file=sys.stderr,
        )

    universe = build_auto_universe_from_sectors(candidates, enriched)
    return universe, enriched


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "").strip())
    return cleaned or "unknown"


def write_llm_session_gz(
    session_dir: Path,
    file_stem: str,
    entries: List[Dict[str, str]],
) -> Optional[Path]:
    """将 LLM 输入(System/User Prompt)与原始输出写入 <session_dir>/<file_stem>.txt.gz。"""
    if not entries:
        return None
    session_dir.mkdir(parents=True, exist_ok=True)
    out_path = session_dir / f"{_sanitize_filename(file_stem)}.txt.gz"
    blocks: List[str] = []
    for idx, item in enumerate(entries, 1):
        blocks.append(
            "\n".join(
                [
                    "=" * 64,
                    f"[{idx}] 环节: {item.get('tag') or 'llm_call'} | 模型: {item.get('model', '')} | 时间: {item.get('timestamp', '')}",
                    "=" * 64,
                    "",
                    "--- SYSTEM PROMPT ---",
                    item.get("system_prompt", ""),
                    "",
                    "--- USER PROMPT (INPUT) ---",
                    item.get("user_prompt", ""),
                    "",
                    "--- LLM RAW OUTPUT ---",
                    item.get("output", ""),
                    "",
                ]
            )
        )
    with gzip.open(out_path, "wt", encoding="utf-8") as gz:
        gz.write("\n".join(blocks))
    return out_path


def save_llm_sessions_to_disk(
    *,
    session_root: Path,
    date: str,
    llm_client: Optional[OpenAICompatibleLLMClient],
    universe: List["StockProfile"],
    chain_analyses: List[ChainAnalysisOutput],
) -> int:
    """
    自动创建 llm_session/<date>/ 目录并落盘：
    1. 按个股名称写入 <股票名称>.txt.gz（汇总触发该股的产业链推演 + 动态选股映射 + 国内审计输入输出）；
    2. 若某次推演未映射出个股，也按风向标/环节写入对应 .txt.gz，确保每次 LLM 调用均可追溯。
    """
    logs = getattr(llm_client, "session_logs", None) if llm_client is not None else None
    if not logs:
        return 0

    day_dir = session_root / date
    day_dir.mkdir(parents=True, exist_ok=True)
    written = 0

    # 按 sub_sector 反查关联 theme
    sub_to_themes: Dict[str, set] = {}
    for a in chain_analyses:
        for imp in a.chain_impacts:
            sub_to_themes.setdefault(imp.sub_sector, set()).add(a.theme.value)

    mapping_logs = [x for x in logs if str(x.get("tag", "")).startswith("mapping:")]

    # 1. 为每只入选股票生成 <股票名称>.txt.gz
    for prof in universe:
        rel_themes = set()
        for sub in prof.sub_sectors:
            rel_themes.update(sub_to_themes.get(sub, set()))
        matched: List[Dict[str, str]] = []
        for entry in logs:
            tag = str(entry.get("tag", ""))
            if any(tag.startswith(f"chain:{t}:") or tag == f"audit:{t}" for t in rel_themes):
                matched.append(entry)
        matched.extend(mapping_logs)
        if not matched:
            matched = list(logs)
        if write_llm_session_gz(day_dir, prof.name, matched) is not None:
            written += 1

    # 2. 同时保留按触发风向标/映射的原始会话记录
    for idx, entry in enumerate(logs, 1):
        tag = str(entry.get("tag") or f"call_{idx}")
        stem = tag.replace(":", "_")
        if write_llm_session_gz(day_dir, stem, [entry]) is not None:
            written += 1

    return written
