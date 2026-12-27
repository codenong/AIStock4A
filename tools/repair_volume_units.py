"""修复已落盘的成交量单位。先停服务；默认只预览，加 --apply 才写入(原文件备份为 .volbak)。

  python tools/repair_volume_units.py [--apply]

1. topdown/kline_cache：有成交额，按 额/(量*价) 判断该行是「股」(≈1) 还是「手」(≈100)。
2. raw/klines.json：没有成交额无法判断，删除个股和指数序列(板块 pt* 保留)，
   之后运行 python -m jobs.eod 重新全量抓取。
"""
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from data_paths import DATA_DIR

APPLY = "--apply" in sys.argv
ROOT = Path(DATA_DIR)


def save(path: Path, data) -> None:
    bak = path.with_name(path.name + ".volbak")
    if not bak.exists():
        shutil.copy2(path, bak)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


files = rows = 0
for path in sorted((ROOT / "topdown" / "kline_cache").glob("*.json")):
    data = json.loads(path.read_text(encoding="utf-8"))
    n = 0
    for b in data.get("bars") or []:
        # [date, open, close, high, low, volume, amount, ...]
        if len(b) >= 7 and b[2] and b[5] and b[6] and float(b[6]) / (float(b[5]) * float(b[2])) < 10:
            b[5] = float(b[5]) / 100.0
            n += 1
    if n:
        files, rows = files + 1, rows + n
        if APPLY:
            save(path, data)
print(f"kline_cache: {files} 个文件，{rows} 行需要换算")

raw = ROOT / "raw" / "klines.json"
if raw.exists():
    data = json.loads(raw.read_text(encoding="utf-8"))
    drop = [k for k in data if k.startswith(("sh", "sz", "bj"))]
    print(f"klines.json: 移除 {len(drop)} 个序列，保留 {len(data) - len(drop)} 个")
    if APPLY and drop:
        save(raw, {k: v for k, v in data.items() if k not in drop})
print("已写入" if APPLY else "仅预览，未改动任何文件")
