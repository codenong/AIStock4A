"""成交量单位归一：系统内部 A 股成交量一律为「手」(1 手 = 100 股)。

各源原始单位：
  baostock          股（取数处已 /100）
  东财              手
  新浪 K 线         股
  腾讯 K 线/行情    手；但科创板(688/689)返回的是股
"""
from __future__ import annotations


def is_star_board(code: str) -> bool:
    """是否科创板个股。指数 sh000688、ETF sh588xxx 不算。"""
    c = str(code or "").strip().lower()
    if c.startswith(("sz", "bj")):
        return False
    return c.removeprefix("sh").startswith(("688", "689"))


def tencent_hands(code: str, volume):
    """腾讯原始成交量 → 手。缺失值原样返回。"""
    if volume is None or not is_star_board(code):
        return volume
    return float(volume) / 100.0


def sina_hands(volume):
    """新浪原始成交量(股) → 手。"""
    return None if volume is None else float(volume) / 100.0
