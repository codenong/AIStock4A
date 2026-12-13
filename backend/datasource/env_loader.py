"""
轻量安全 .env 加载器（避免 zsh source .env 因换行符或注释报错）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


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
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return loaded
