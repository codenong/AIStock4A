"""
Stage 4: T+1 真实撮合与重算止盈止损引擎 (T+1 Execution Engine)
彻底消除“T日收盘成交”的未来函数与理想化假设：
1. T 日盘后生成待执行订单，T+1 日用真实 K 线撮合。
2. 完整校验停牌、A股板块涨跌停板（一字涨停买不进、一字跌停卖不出顺延）与 T+1 交割锁。
3. 买入增加隔夜跳空偏离保护（防大幅高开追高与大幅低开破位）。
4. 真实扣减滑点、佣金、印花税与过户费，以含费净成本重算止损线与峰值回撤条件单。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple

from engines.position_planner import TradePlan


class OrderStatus(str, Enum):
    FILLED = "FILLED"
    CANCELLED_SUSPENDED = "CANCELLED_SUSPENDED"
    CANCELLED_LIMIT_UP = "CANCELLED_LIMIT_UP"
    CANCELLED_GAP_TOO_HIGH = "CANCELLED_GAP_TOO_HIGH"
    CANCELLED_GAP_TOO_LOW = "CANCELLED_GAP_TOO_LOW"
    CANCELLED_UNDER_ONE_LOT = "CANCELLED_UNDER_ONE_LOT"
    HELD_LIMIT_DOWN_LOCKED = "HELD_LIMIT_DOWN_LOCKED"
    HOLD_T1_LOCKED = "HOLD_T1_LOCKED"
    HOLD = "HOLD"
    PENDING_NEXT_OPEN_SELL = "PENDING_NEXT_OPEN_SELL"
    CANCELLED_RECOVERED_AT_OPEN = "CANCELLED_RECOVERED_AT_OPEN"


@dataclass
class ExecutionConfig:
    buy_slippage_pct: float = 0.001       # 买入滑点 0.1%
    sell_slippage_pct: float = 0.001      # 卖出滑点 0.1%
    commission_rate: float = 0.00025      # 佣金万 2.5
    min_commission: float = 5.0           # 最低佣金 5 元
    stamp_duty_rate: float = 0.0005       # 卖出印花税千 0.5
    transfer_fee_rate: float = 0.00001    # 过户费万 0.1
    peak_trail_min_gain_pct: float = 8.0  # 峰值超过 8% 后激活回撤止盈


@dataclass
class MarketBar:
    code: str
    date: str
    prev_close: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    is_st: bool = False
    is_suspended: bool = False


@dataclass
class PositionState:
    code: str
    name: str
    buy_date: str
    qty: int
    raw_fill_price: float
    effective_cost: float                 # 含滑点与买入手续费的真实每股成本
    buy_fee: float
    primary_horizon: str
    effective_stop_loss_pct: float
    trailing_stop_pct: float
    disable_time_stop: bool
    time_stop_days: int
    time_stop_min_gain_pct: float
    holding_days: int = 0
    peak_rate_pct: float = 0.0
    pending_sell_reason: Optional[str] = None  # 例如 "TIME_STOP" / "FALSIFY"


@dataclass
class ExecutionReport:
    code: str
    date: str
    action: str  # "BUY" | "SELL" | "CHECK"
    status: OrderStatus
    fill_price: Optional[float] = None
    qty: int = 0
    fee: float = 0.0
    net_pnl: Optional[float] = None
    net_return_pct: Optional[float] = None
    reason: str = ""


def calc_limit_prices(code: str, prev_close: float, is_st: bool = False) -> Tuple[float, float]:
    """根据 A 股板块规则计算涨停价与跌停价（精确到分，兼容 sh/sz/bj 前缀）。"""
    pure = code.lower()
    for pfx in ("sh", "sz", "bj"):
        if pure.startswith(pfx):
            pure = pure[len(pfx):]
            break
    if is_st:
        pct = 0.05
    elif pure.startswith(("300", "301", "688", "689")):
        pct = 0.20
    elif pure.startswith(("8", "4", "92")):
        pct = 0.30
    else:
        pct = 0.10
    limit_up = round(prev_close * (1.0 + pct), 2)
    limit_down = round(prev_close * (1.0 - pct), 2)
    return limit_up, limit_down


class T1ExecutionEngine:
    """T+1 真实撮合与盘中条件单止损引擎。"""

    def __init__(self, config: Optional[ExecutionConfig] = None) -> None:
        self.config = config or ExecutionConfig()

    def calc_buy_fee(self, amount: float) -> float:
        comm = max(amount * self.config.commission_rate, self.config.min_commission)
        transfer = amount * self.config.transfer_fee_rate
        return round(comm + transfer, 2)

    def calc_sell_fee(self, amount: float) -> float:
        comm = max(amount * self.config.commission_rate, self.config.min_commission)
        stamp = amount * self.config.stamp_duty_rate
        transfer = amount * self.config.transfer_fee_rate
        return round(comm + stamp + transfer, 2)

    def execute_buy_plan(
        self, plan: TradePlan, next_bar: MarketBar
    ) -> Tuple[Optional[PositionState], ExecutionReport]:
        """在 T+1 日执行由 T 日盘后生成的买入计划。"""
        if next_bar.is_suspended or next_bar.volume <= 0:
            return None, ExecutionReport(
                code=plan.code, date=next_bar.date, action="BUY",
                status=OrderStatus.CANCELLED_SUSPENDED, reason="次日停牌或无成交量",
            )

        limit_up, _ = calc_limit_prices(plan.code, next_bar.prev_close, next_bar.is_st)

        # 涨停封板/开盘涨停买不进
        if next_bar.open >= limit_up:
            return None, ExecutionReport(
                code=plan.code, date=next_bar.date, action="BUY",
                status=OrderStatus.CANCELLED_LIMIT_UP,
                reason=f"开盘价 {next_bar.open} 触及涨停 {limit_up}，无法买入",
            )

        # 隔夜跳空偏离保护
        gap_pct = (next_bar.open - plan.ref_close) / plan.ref_close * 100.0
        if gap_pct > plan.max_buy_gap_pct:
            return None, ExecutionReport(
                code=plan.code, date=next_bar.date, action="BUY",
                status=OrderStatus.CANCELLED_GAP_TOO_HIGH,
                reason=f"次日高开 {gap_pct:+.2f}% 超过上限 +{plan.max_buy_gap_pct}%，放弃追高",
            )
        if gap_pct < plan.min_buy_gap_pct:
            return None, ExecutionReport(
                code=plan.code, date=next_bar.date, action="BUY",
                status=OrderStatus.CANCELLED_GAP_TOO_LOW,
                reason=f"次日低开 {gap_pct:+.2f}% 跌破下限 {plan.min_buy_gap_pct}%，买点失效",
            )

        fill_price = min(round(next_bar.open * (1.0 + self.config.buy_slippage_pct), 2), limit_up)
        qty = int(plan.target_amount / fill_price // 100) * 100
        if qty < 100:
            return None, ExecutionReport(
                code=plan.code, date=next_bar.date, action="BUY",
                status=OrderStatus.CANCELLED_UNDER_ONE_LOT, reason="目标金额不足购买1手(100股)",
            )

        gross_amount = qty * fill_price
        buy_fee = self.calc_buy_fee(gross_amount)
        effective_cost = round((gross_amount + buy_fee) / qty, 4)

        pos = PositionState(
            code=plan.code,
            name=plan.name,
            buy_date=next_bar.date,
            qty=qty,
            raw_fill_price=fill_price,
            effective_cost=effective_cost,
            buy_fee=buy_fee,
            primary_horizon=plan.primary_horizon,
            effective_stop_loss_pct=plan.effective_stop_loss_pct,
            trailing_stop_pct=plan.trailing_stop_pct,
            disable_time_stop=plan.disable_time_stop,
            time_stop_days=plan.time_stop_days,
            time_stop_min_gain_pct=plan.time_stop_min_gain_pct,
        )
        return pos, ExecutionReport(
            code=plan.code, date=next_bar.date, action="BUY",
            status=OrderStatus.FILLED, fill_price=fill_price, qty=qty, fee=buy_fee,
            reason=f"T+1 开盘撮合成交（含滑点与手续费真实成本 {effective_cost:.3f}）",
        )

    def _compute_active_stop_price(self, pos: PositionState) -> Tuple[float, str]:
        cost_stop = pos.effective_cost * (1.0 - pos.effective_stop_loss_pct / 100.0)
        if pos.peak_rate_pct > self.config.peak_trail_min_gain_pct:
            trail_stop = pos.effective_cost * (
                1.0 + (pos.peak_rate_pct - pos.trailing_stop_pct) / 100.0
            )
            if trail_stop > cost_stop:
                return round(trail_stop, 2), "PEAK_TRAILING_STOP"
        return round(cost_stop, 2), "COST_STOP_LOSS"

    def _settle_sell(
        self, pos: PositionState, date: str, raw_price: float, reason: str
    ) -> ExecutionReport:
        gross_sell = pos.qty * raw_price
        sell_fee = self.calc_sell_fee(gross_sell)
        total_buy_cost = pos.qty * pos.effective_cost
        net_pnl = round(gross_sell - sell_fee - total_buy_cost, 2)
        net_ret_pct = round(net_pnl / total_buy_cost * 100.0, 2)
        return ExecutionReport(
            code=pos.code,
            date=date,
            action="SELL",
            status=OrderStatus.FILLED,
            fill_price=raw_price,
            qty=pos.qty,
            fee=sell_fee,
            net_pnl=net_pnl,
            net_return_pct=net_ret_pct,
            reason=reason,
        )

    def evaluate_position_day(
        self, pos: PositionState, bar: MarketBar
    ) -> Tuple[Optional[PositionState], ExecutionReport]:
        """在持仓后的交易日评估止盈止损、一字跌停拦截与条件单撮合。"""
        # 1. 严格 T+1 锁仓校验
        if bar.date <= pos.buy_date:
            return pos, ExecutionReport(
                code=pos.code, date=bar.date, action="CHECK",
                status=OrderStatus.HOLD_T1_LOCKED, reason="T+1 当日买入不可卖出",
            )

        if bar.is_suspended or bar.volume <= 0:
            return pos, ExecutionReport(
                code=pos.code, date=bar.date, action="CHECK",
                status=OrderStatus.HOLD, reason="停牌中，保留持仓顺延",
            )

        _, limit_down = calc_limit_prices(pos.code, bar.prev_close, bar.is_st)
        is_locked_limit_down = bar.open <= limit_down and bar.high <= limit_down

        # 2. 若有前一日挂起的开盘卖出单（如时间止损/证伪退出）
        if pos.pending_sell_reason:
            if is_locked_limit_down:
                return pos, ExecutionReport(
                    code=pos.code, date=bar.date, action="SELL",
                    status=OrderStatus.HELD_LIMIT_DOWN_LOCKED,
                    reason=f"全天一字跌停 {limit_down} 无法卖出，{pos.pending_sell_reason} 顺延",
                )
            # 时间止损高开重检：若开盘收益已脱离时间止损门槛，则撤销卖出继续观察
            open_ret_pct = (bar.open - pos.effective_cost) / pos.effective_cost * 100.0
            if (
                pos.pending_sell_reason == "TIME_STOP"
                and open_ret_pct >= pos.time_stop_min_gain_pct
            ):
                pos.pending_sell_reason = None
                # 撤销后继续走当日盘中硬止损与收盘更新
            else:
                fill = max(round(bar.open * (1.0 - self.config.sell_slippage_pct), 2), limit_down)
                report = self._settle_sell(
                    pos, bar.date, fill, f"执行次日开盘卖出 ({pos.pending_sell_reason})"
                )
                return None, report

        # 3. 盘中硬止损 / 峰值回撤条件单检查
        stop_price, stop_type = self._compute_active_stop_price(pos)
        if bar.low <= stop_price:
            if is_locked_limit_down:
                # 跌停封死卖不出，必须保留持仓并挂起紧急卖出意图
                pos.pending_sell_reason = stop_type
                pos.holding_days += 1
                return pos, ExecutionReport(
                    code=pos.code, date=bar.date, action="SELL",
                    status=OrderStatus.HELD_LIMIT_DOWN_LOCKED,
                    reason=f"触发 {stop_type}({stop_price}) 但全天一字跌停 {limit_down} 卖不出，保留持仓顺延",
                )
            if bar.open <= stop_price:
                raw_fill = max(round(bar.open * (1.0 - self.config.sell_slippage_pct), 2), limit_down)
                return None, self._settle_sell(
                    pos, bar.date, raw_fill, f"开盘跳空跌破 {stop_type}({stop_price})，按开盘价止损"
                )
            raw_fill = max(round(stop_price * (1.0 - self.config.sell_slippage_pct), 2), limit_down)
            return None, self._settle_sell(
                pos, bar.date, raw_fill, f"盘中触及条件单 {stop_type}({stop_price}) 成交"
            )

        # 4. 未触发盘中条件单：盘后更新持有天数、峰值收益率，并检查时间止损
        pos.holding_days += 1
        high_ret_pct = (bar.high - pos.effective_cost) / pos.effective_cost * 100.0
        if high_ret_pct > pos.peak_rate_pct:
            pos.peak_rate_pct = round(high_ret_pct, 2)

        close_ret_pct = (bar.close - pos.effective_cost) / pos.effective_cost * 100.0
        if (
            not pos.disable_time_stop
            and pos.holding_days >= pos.time_stop_days
            and close_ret_pct < pos.time_stop_min_gain_pct
        ):
            pos.pending_sell_reason = "TIME_STOP"
            return pos, ExecutionReport(
                code=pos.code, date=bar.date, action="CHECK",
                status=OrderStatus.PENDING_NEXT_OPEN_SELL,
                reason=f"持仓满 {pos.holding_days} 天收益 {close_ret_pct:+.2f}% < {pos.time_stop_min_gain_pct}%，挂次日开盘时间止损",
            )

        return pos, ExecutionReport(
            code=pos.code, date=bar.date, action="CHECK",
            status=OrderStatus.HOLD,
            reason=f"继续持有（第{pos.holding_days}天，收盘浮盈 {close_ret_pct:+.2f}%，有效止损线 {stop_price}）",
        )
