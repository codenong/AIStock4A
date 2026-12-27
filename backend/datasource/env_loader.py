"""
轻量安全 .env 加载器（避免 zsh source .env 因换行符或注释报错，并安全剥离行内注释）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def _parse_env_value(raw_val: str) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ('"', "'"):
        quote = val[0]
        end_idx = val.find(quote, 1)
        if end_idx != -1:
            return val[1:end_idx]
        return val[1:]
    # 未加引号的值：剥离行内 `# 注释`（前面有空白或直接跟 #）
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    elif "\t#" in val:
        val = val.split("\t#", 1)[0].strip()
    elif "#" in val and not val.startswith("http"):
        val = val.split("#", 1)[0].strip()
    return val


def load_dotenv_safe(env_path: Optional[Path] = None) -> int:
    if env_path is None:
        env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return 0
    loaded = 0
    for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        key = k.strip()
        val = _parse_env_value(v)
        if key and key not in os.environ:
            os.environ[key] = val
            loaded += 1
    from datasource.outbound import configure
    configure()
    return loaded
