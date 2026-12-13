"""
Stage 10 离线验证脚本：
验证 klines.json 为 {"nodes": [...]} 结构时的解包解析、带 sh/sz/bj 前缀的涨跌停计算，以及 --debug 输出。
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from datasource.local_data_adapter import load_bars_and_snapshots_from_klines
from engines.execution_engine import calc_limit_prices


def test_stage10():
    # 1. 验证带 sh/sz/bj 前缀的涨跌停幅度
    up_kc, down_kc = calc_limit_prices("sh688981", 100.0)
    assert up_kc == 120.0 and down_kc == 80.0
    up_cy, down_cy = calc_limit_prices("sz300750", 100.0)
    assert up_cy == 120.0 and down_cy == 80.0
    up_mb, down_mb = calc_limit_prices("sh600519", 100.0)
    assert up_mb == 110.0 and down_mb == 90.0

    # 2. 验证 {"nodes": [...]} 结构的 klines.json 与 --debug CLI 输出
    with tempfile.TemporaryDirectory() as tmp:
        data_root = Path(tmp) / "data"
        (data_root / "raw").mkdir(parents=True)
        (data_root / "topdown").mkdir(parents=True)

        (data_root / "raw" / "sentiment.json").write_text(
            json.dumps({"date": "2026-12-11", "up": 2817, "down": 2403, "flat": 166, "limit_up": 57, "limit_down": 6}),
            encoding="utf-8",
        )
        (data_root / "raw" / "klines.json").write_text(
            json.dumps(
                {
                    "sh600519": {
                        "nodes": [
                            ["2026-12-10", 1420.0, 1430.0, 1435.0, 1415.0, 10000],
                            ["2026-12-11", 1432.0, 1445.0, 1450.0, 1428.0, 12000],
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        d, bars, snaps = load_bars_and_snapshots_from_klines(data_root / "raw" / "klines.json")
        assert d == "2026-12-11"
        assert "sh600519" in bars and "sh600519" in snaps

        proc = subprocess.run(
            [sys.executable, "-m", "jobs.topdown_daily", "--data-root", str(data_root), "--dry-run", "--debug"],
            cwd=str(ROOT / "backend"),
            capture_output=True,
            text=True,
            check=True,
        )
        assert "[DEBUG]" in proc.stderr
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["date"] == "2026-12-11"

    print("ALL STAGE 10 FIXES VERIFIED!")


if __name__ == "__main__":
    test_stage10()
