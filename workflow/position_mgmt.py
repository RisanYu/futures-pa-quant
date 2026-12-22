"""持仓管理（参考架构 B8）：时间止损 + ATR 移动止损。抬高每笔期望 e 的两个杠杆。

锁定开关默认 OFF：离线配对（≥30对）证明有效后由人工 promote，不自动上线。
时间止损砍"持仓N根仍无浮盈"的 timeout 亏损；移动止损在浮盈达1×风险后让利润沿趋势跑。
"""
from __future__ import annotations

from datetime import datetime

from . import store
from .entry_plan import atr
from .risk import BY_CODE
from .settings import (
    INTRADAY_PERIOD,
    POSITION_MGMT_ENABLED,
    TIME_EXIT_BARS,
    TRAIL_ATR_MULT,
    TRAIL_TRIGGER_R,
)


def held_bars(pos, now_ts: float) -> int:
    df = store.load_candles(pos.symbol, INTRADAY_PERIOD)
    if df is None or df.empty or not pos.opened_at:
        return 0
    try:
        t0 = datetime.fromisoformat(pos.opened_at).timestamp()
    except ValueError:
        return 0
    tf = int(INTRADAY_PERIOD) * 60
    return int(((df["time"] > t0) & (df["time"] + tf <= now_ts)).sum())


def tail_exit(pos, now_ts: float) -> bool:
    """无目标尾巴单持有满 TAIL_EXIT_DAYS 根日线→市价离场（实验最优离场方式）。"""
    from .settings import TAIL_EXIT_DAYS

    if pos.take_profit is not None or not pos.opened_at:
        return False
    df = store.load_candles(pos.symbol, "D1")
    if df is None or df.empty:
        return False
    try:
        t0 = datetime.fromisoformat(pos.opened_at).timestamp()
    except ValueError:
        return False
    return int((df["time"] > t0).sum()) >= TAIL_EXIT_DAYS


def manage(pos, price: float, now_ts: float) -> tuple[float | None, str | None]:
    """返回 (新止损价, 平仓原因)。只收紧止损，从不放宽；开关 OFF 时不做任何事。"""
    if not POSITION_MGMT_ENABLED:
        return None, None
    inst = BY_CODE.get(pos.symbol)
    if inst is None or price is None:
        return None, None
    sign = 1 if pos.direction == "long" else -1
    if TIME_EXIT_BARS and held_bars(pos, now_ts) >= TIME_EXIT_BARS:
        unreal = sign * (price - pos.open_price) * inst.multiplier * pos.volume
        if unreal <= 0:
            return None, "时间止损"
    if pos.stop_loss is None:
        return None, None
    risk = abs(pos.open_price - pos.stop_loss) * inst.multiplier * pos.volume
    unreal = sign * (price - pos.open_price) * inst.multiplier * pos.volume
    if risk <= 0 or unreal < TRAIL_TRIGGER_R * risk:
        return None, None
    tick = inst.price_tick
    if pos.take_profit is None:
        # 尾巴单：2×D1 ATR纯追踪（E5最优；不加保本底，也不要用15m ATR），只上移
        a = atr(pos.symbol, "D1")
        if a is None:
            return None, None
        trail = price - sign * TRAIL_ATR_MULT * a
        if sign * (trail - pos.stop_loss) > 0:
            return round(trail / tick) * tick, None
        return None, None
    a = atr(pos.symbol, "15")
    if a is None:
        return None, None
    trail = price - sign * TRAIL_ATR_MULT * a
    breakeven = pos.open_price + sign * 2 * tick
    candidate = max(trail, breakeven) if sign > 0 else min(trail, breakeven)
    if sign * (candidate - pos.stop_loss) > 0:
        return round(candidate / tick) * tick, None
    return None, None