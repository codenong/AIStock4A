"""
Stage 6 离线验证脚本：
构造 AIStock4A 真实落盘目录结构 (data/raw/sentiment.json, data/raw/klines.json, data/topdown/*.json)，
通过 subprocess 以 `python -m jobs.topdown_daily` 方式（完全模拟 eod.py 调用）验证全链路 CLI 运行。
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"


def _make_klines(base: float, count: int = 25, last_open: float = 20.1, last_close: float = 20.8, last_vol: float = 24000):
    rows = []
    for i in range(count - 1):
        p = round(base * (1.0 + i * 0.002), 2)
        rows.append([f"2026-11-{i+1:02d}", p, p, round(p * 1.01, 2), round(p * 0.99, 2), 10000])
    rows.append(["2026-12-12", last_open, last_close, round(last_close * 1.01, 2), round(last_open * 0.99, 2), last_vol])
    return rows


def test_stage6_cli_and_adapter():
    with tempfile.TemporaryDirectory() as tmp:
        data_root = Path(tmp) / "data"
        (data_root / "raw").mkdir(parents=True)
        (data_root / "topdown").mkdir(parents=True)

        # 1. 模拟 data/raw/sentiment.json
        (data_root / "raw" / "sentiment.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-12",
                    "up": 2800,
                    "down": 2000,
                    "flat": 200,
                    "limit_up": 62,
                    "limit_down": 5,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 2. 模拟 data/raw/klines.json (腾讯格式 [date, open, close, high, low, volume])
        (data_root / "raw" / "klines.json").write_text(
            json.dumps(
                {
                    "600001": _make_klines(19.0, count=25, last_open=20.1, last_close=20.8, last_vol=24000),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 3. 模拟 data/topdown/universe.json, chain_analyses.json, domestic_audits.json
        (data_root / "topdown" / "universe.json").write_text(
            json.dumps(
                [
                    {
                        "code": "600001",
                        "name": "出海电网龙头",
                        "sub_sectors": ["特高压与电网变压器"],
                        "avg_turnover_20d_wan": 85000,
                        "theme_revenue_ratio": 0.72,
                        "overseas_revenue_ratio": 0.45,
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        (data_root / "topdown" / "chain_analyses.json").write_text(
            json.dumps(
                [
                    {
                        "theme": "power_grid",
                        "event_summary": "北美电力ETF放量突破，变压器交付周期拉长。",
                        "expectation_gap": "趋势超预期加速",
                        "impact_source": "需求端扩张",
                        "chain_impacts": [
                            {
                                "stage": "上游资源与核心设备",
                                "sub_sector": "特高压与电网变压器",
                                "direction": "利多",
                                "mechanism": "海外电网扩容推动出海龙头订单与毛利双升",
                                "is_bottleneck": True,
                                "primary_horizon": "mid",
                                "drive_type": "涨价订单",
                                "confidence": "高",
                            }
                        ],
                        "falsification_signals": ["海外云厂商下调 Capex"],
                        "key_catalysts_ahead": ["下月云厂商财报"],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        (data_root / "topdown" / "domestic_audits.json").write_text(
            json.dumps(
                [
                    {
                        "theme": "power_grid",
                        "rumor_density": "升温",
                        "consensus_tone": "偏多",
                        "sector_high_stagnation": False,
                        "regulatory_cooling": False,
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 4. 完全模拟 eod.py 子进程调用方式
        proc = subprocess.run(
            [sys.executable, "-m", "jobs.topdown_daily", "--data-root", str(data_root)],
            cwd=str(BACKEND_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert out["date"] == "2026-12-12"
        assert out["regime"] == "NORMAL"
        assert out["whitelist_count"] == 1
        assert out["next_day_plans_created"] == 1
        assert (data_root / "topdown" / "pending_plans.json").exists()

        print("ALL STAGE 6 CLI & ADAPTER TESTS PASSED!", out)


if __name__ == "__main__":
    test_stage6_cli_and_adapter()
