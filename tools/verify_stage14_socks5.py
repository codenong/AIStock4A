import socket
import struct
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.global_market_fetcher import MultiSourceQuoteProvider


def test_socks5_opener_and_handshake():
    # 1. 验证 socks5:// 与 socks5h:// 均挂载原生 SOCKS5 Handler
    p1 = MultiSourceQuoteProvider(proxy_url="socks5://127.0.0.1:1080")
    names1 = [type(h).__name__ for h in p1.proxy_opener.handlers]
    assert "_Socks5HTTPHandler" in names1 and "_Socks5HTTPSHandler" in names1

    p2 = MultiSourceQuoteProvider(proxy_url="socks5h://user:pass@127.0.0.1:1080")
    names2 = [type(h).__name__ for h in p2.proxy_opener.handlers]
    assert "_Socks5HTTPSHandler" in names2

    # 2. 启动本地轻量 SOCKS5 桩服务器，真实走一遍 HTTP GET 请求与远程域名解析 (ATYP=0x03)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    captured = {}

    def _serve():
        conn, _ = srv.accept()
        with conn:
            hello = conn.recv(16)
            assert hello[:2] == b"\x05\x01"
            conn.sendall(b"\x05\x00")
            req = conn.recv(256)
            assert req[:4] == b"\x05\x01\x00\x03"
            dlen = req[4]
            captured["dest_host"] = req[5:5 + dlen].decode("utf-8")
            captured["dest_port"] = struct.unpack("!H", req[5 + dlen:7 + dlen])[0]
            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")
            http_req = conn.recv(1024)
            assert b"GET /test HTTP/1.1" in http_req
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        prov = MultiSourceQuoteProvider(proxy_url=f"socks5://127.0.0.1:{port}")
        with prov.proxy_opener.open("http://stooq.com/test", timeout=5) as resp:
            body = resp.read().decode("utf-8")
        assert body == "ok"
        assert captured["dest_host"] == "stooq.com"
        assert captured["dest_port"] == 80
    finally:
        srv.close()


if __name__ == "__main__":
    test_socks5_opener_and_handshake()
    print("ALL STAGE 14 SOCKS5 PROXY TESTS PASSED!")
