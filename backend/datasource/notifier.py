"""
Stage 33: DeltaChat TCP 通知封装 (backend/datasource/notifier.py)
读取 .env 配置：
  DELTACHAT_ENABLED=1
  DELTACHAT_BOT_ADDR=127.0.0.1
  DELTACHAT_BOT_PORT=9500
  DELTACHAT_TO=<接收者邮箱或群ID>
  DELTACHAT_MSG_TYPE=text
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Optional


def send_deltachat_message_tcp(
    to: str,
    msgtype: str,
    msg: str,
    bot_addr: str = "127.0.0.1",
    bot_port: int = 9500,
    timeout: float = 5.0,
) -> None:
    # 1. Create a TCP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)

    try:
        # 2. Connect to the server
        sock.connect((bot_addr, int(bot_port)))

        # Prepare the payload
        payload = {"to": to, "msg_type": msgtype, "msg": msg}
        s = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        # 3. Send the data
        sock.sendall(s)
    finally:
        # 4. Close the socket
        sock.close()


def notify_deltachat(
    msg: str,
    *,
    to: Optional[str] = None,
    msgtype: Optional[str] = None,
    debug: bool = False,
) -> bool:
    """按 .env 配置发送 DeltaChat TCP 通知；未配置接收人或发送失败时安全降级不中断主流程。"""
    enabled = os.getenv("DELTACHAT_ENABLED", "1").strip().lower() not in ("0", "false", "no")
    if not enabled:
        return False

    target = (to if to is not None else os.getenv("DELTACHAT_TO", "")).strip()
    if not target or not msg.strip():
        return False

    bot_addr = os.getenv("DELTACHAT_BOT_ADDR", "127.0.0.1").strip() or "127.0.0.1"
    try:
        bot_port = int(os.getenv("DELTACHAT_BOT_PORT", "9500").strip() or "9500")
    except ValueError:
        bot_port = 9500
    mtype = (msgtype if msgtype is not None else os.getenv("DELTACHAT_MSG_TYPE", "text")).strip() or "text"

    try:
        send_deltachat_message_tcp(
            to=target,
            msgtype=mtype,
            msg=msg,
            bot_addr=bot_addr,
            bot_port=bot_port,
        )
        if debug:
            print(f"[DEBUG] DeltaChat 通知已发送至 {target} ({bot_addr}:{bot_port})", file=sys.stderr)
        return True
    except Exception as exc:
        print(f"[WARN] DeltaChat 通知发送失败 ({bot_addr}:{bot_port}): {exc}", file=sys.stderr)
        return False
