"""
Stage 2A: A股“疯狗市”状态总闸门 (Regime Gate)
权限凌驾于所有个股盘口信号之上：
- CRASH_FRENZY (发疯杀跌): 一票否决新买入，并收紧现有持仓止损线。
- BULL_FRENZY (发疯上涨): 开启锁仓模式，关闭时间止损并适当放宽回撤止盈，让利润奔跑。
- NORMAL (常态震荡): 按标准规则执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


class MarketRegime(str, Enum):
    CRASH_FRENZY = "CRASH_FRENZY"
    BULL_FRENZY = "BULL_FRENZY"
    NORMAL = "NORMAL"


@dataclass
class MarketBreadthSnapshot:
    date: str
    up_count: int
    down_count: int
    flat_count: int = 0
    limit_up_count: int = 0
    limit_down_count: int = 0
    prev_limit_up_avg_ret: float = 0.0   # 昨日涨停股今日平均收益率 (%)
    total_turnover_yi: float = 0.0       # 当日全市场成交额 (亿元)
    avg_turnover_20d_yi: float = 0.0     # 近20日均成交额 (亿元)
    index_return_pct: float = 0.0        # 主基准指数当日涨跌幅 (%)

    @property
    def total_stocks(self) -> int:
        return max(self.up_count + self.down_count + self.flat_count, 1)

    @property
    def up_ratio(self) -> float:
        return self.up_count / self.total_stocks

    @property
    def turnover_ratio(self) -> float:
        if self.avg_turnover_20d_yi <= 0:
            return 1.0
        return self.total_turnover_yi / self.avg_turnover_20d_yi


@dataclass
class RegimeGateConfig:
    # 发疯杀跌阈值
    crash_limit_down_hard: int = 50             # 跌停家数硬熔断
    crash_limit_down_combo: int = 30            # 跌停家数 + 普跌组合阈值
    crash_up_ratio_max: float = 0.18            # 上涨家数占比低于 18%
    crash_prev_limit_up_ret_max: float = -3.0   # 昨日涨停今日大亏 (%)
    crash_index_drop_pct: float = -1.8          # 指数跌幅 (%)

    # 发疯上涨阈值
    bull_turnover_ratio_min: float = 1.25       # 成交额较20日均量放大 25% 以上
    bull_up_ratio_min: float = 0.65             # 上涨家数占比 >= 65%
    bull_limit_up_min: int = 80                 # 涨停家数 >= 80
    bull_prev_limit_up_ret_min: float = 1.5     # 昨日涨停今日正溢价 (%)

    # 不同状态下的风控参数乘数
    crash_stop_tighten_factor: float = 0.70     # 杀跌时止损收紧至 70%（如 8% -> 5.6%）
    bull_trail_relax_factor: float = 1.40       # 狂热时回撤止盈放宽至 140%（如 8% -> 11.2%）


@dataclass
class RegimeDecision:
    date: str
    regime: MarketRegime
    allow_new_buy: bool
    disable_time_stop: bool
    stop_loss_factor: float          # 成本止损乘数 (<1 收紧, 1 标准)
    trailing_stop_factor: float      # 峰值回撤止盈乘数 (>1 放宽, 1 标准)
    up_ratio: float
    turnover_ratio: float
    reasons: List[str] = field(default_factory=list)


class RegimeGateEngine:
    """A 股全局市场状态总闸门判定器。"""

    def __init__(self, config: Optional[RegimeGateConfig] = None) -> None:
        self.config = config or RegimeGateConfig()

    def evaluate(self, snap: MarketBreadthSnapshot) -> RegimeDecision:
        cfg = self.config
        up_ratio = snap.up_ratio
        vol_ratio = snap.turnover_ratio

        # 1. 优先判定发疯杀跌 (风控最高优先级)
        crash_reasons: List[str] = []
        if snap.limit_down_count >= cfg.crash_limit_down_hard:
            crash_reasons.append(f"跌停家数 {snap.limit_down_count} 家达到硬熔断阈值 {cfg.crash_limit_down_hard}")
        if snap.limit_down_count >= cfg.crash_limit_down_combo and up_ratio <= cfg.crash_up_ratio_max:
            crash_reasons.append(
                f"跌停 {snap.limit_down_count} 家且上涨占比仅 {up_ratio:.1%} (<= {cfg.crash_up_ratio_max:.0%})"
            )
        if (
            snap.prev_limit_up_avg_ret <= cfg.crash_prev_limit_up_ret_max
            and up_ratio <= 0.25
            and snap.index_return_pct <= cfg.crash_index_drop_pct
        ):
            crash_reasons.append(
                f"昨日涨停溢价率 {snap.prev_limit_up_avg_ret:+.2f}% 严重负反馈，且指数跌 {snap.index_return_pct:.2f}%"
            )

        if crash_reasons:
            return RegimeDecision(
                date=snap.date,
                regime=MarketRegime.CRASH_FRENZY,
                allow_new_buy=False,
                disable_time_stop=False,
                stop_loss_factor=cfg.crash_stop_tighten_factor,
                trailing_stop_factor=cfg.crash_stop_tighten_factor,
                up_ratio=round(up_ratio, 4),
                turnover_ratio=round(vol_ratio, 2),
                reasons=crash_reasons,
            )

        # 2. 判定发疯上涨 (逼空锁仓模式)
        bull_reasons: List[str] = []
        if (
            vol_ratio >= cfg.bull_turnover_ratio_min
            and up_ratio >= cfg.bull_up_ratio_min
            and snap.limit_up_count >= cfg.bull_limit_up_min
            and snap.prev_limit_up_avg_ret >= cfg.bull_prev_limit_up_ret_min
        ):
            bull_reasons.append(
                f"放量 {vol_ratio:.2f}x、上涨占比 {up_ratio:.1%}、涨停 {snap.limit_up_count} 家、"
                f"昨日涨停溢价 {snap.prev_limit_up_avg_ret:+.2f}%，进入逼空锁仓模式"
            )
            return RegimeDecision(
                date=snap.date,
                regime=MarketRegime.BULL_FRENZY,
                allow_new_buy=True,
                disable_time_stop=True,
                stop_loss_factor=1.0,
                trailing_stop_factor=cfg.bull_trail_relax_factor,
                up_ratio=round(up_ratio, 4),
                turnover_ratio=round(vol_ratio, 2),
                reasons=bull_reasons,
            )

        # 3. 常态震荡
        return RegimeDecision(
            date=snap.date,
            regime=MarketRegime.NORMAL,
            allow_new_buy=True,
            disable_time_stop=False,
            stop_loss_factor=1.0,
            trailing_stop_factor=1.0,
            up_ratio=round(up_ratio, 4),
            turnover_ratio=round(vol_ratio, 2),
            reasons=["全市场宽度与量能处于常态区间，按标准风控规则运行"],
        )
