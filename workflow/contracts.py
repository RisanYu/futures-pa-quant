"""合约与交易日历服务：主力/换月/夜盘归属/小节休息/节假日/涨跌停。

独立于数据闸门，供 K线闭合判定、完整性分级、采集与风控共用。
夜盘归属下一交易日；小节休息（10:15-10:30 等）不产生K线；节假日由 calendar 判定。
涨跌停/换月为近似规则（主力连续无合约ID），标记供闸门分级，不直接驱动下单。
"""
from __future__ import annotations

import os
from datetime import datetime, time as clock, timedelta

from .calendar import is_trading_day

# 日盘小节（含商品期货通用小节休息）
DAY_SESSIONS = ((clock(9, 0), clock(10, 15)), (clock(10, 30), clock(11, 30)), (clock(13, 30), clock(15, 0)))
# 夜盘（21:00 起，归属下一交易日）；无夜盘品种为 None
NIGHT_SESSION = {
    "c": None, "cs": None, "ur": None,
    "m": (clock(21, 0), clock(23, 0)), "rm": (clock(21, 0), clock(23, 0)),
    "ma": (clock(21, 0), clock(23, 0)), "ta": (clock(21, 0), clock(23, 0)),
    "fg": (clock(21, 0), clock(23, 0)), "sa": (clock(21, 0), clock(23, 0)),
    "v": (clock(21, 0), clock(23, 0)), "rb": (clock(21, 0), clock(23, 0)),
    "sr": (clock(21, 0), clock(23, 0)),
}
# 涨跌停近似幅度（按品种可调；实际以交易所当日公告为准）
LIMIT_PCT = {
    "c": 0.04, "cs": 0.04, "m": 0.04, "rm": 0.04, "ma": 0.05, "ta": 0.05,
    "fg": 0.06, "sa": 0.06, "ur": 0.04, "v": 0.05, "rb": 0.05, "sr": 0.04,
}


def limit_pct(code: str) -> float:
    return float(os.environ.get(f"QUANT_LIMIT_PCT_{code}", LIMIT_PCT.get(code, 0.06)))


def _prev_trading_day(day: datetime):
    """day 之前最近的交易日（最多回看 4 天，覆盖周末与单日假期）。"""
    for i in range(1, 5):
        prev = day - timedelta(days=i)
        if is_trading_day(prev.date()):
            return prev
    return None


def sessions_for(code: str, day: datetime) -> list[tuple[datetime, datetime]]:
    """该交易日的全部交易区间：昨夜盘（归属今日）+ 今日日盘小节。"""
    out = []
    night = NIGHT_SESSION.get(code)
    if night:
        prev = _prev_trading_day(day)
        if prev is not None:
            out.append((datetime.combine(prev.date(), night[0]), datetime.combine(prev.date(), night[1])))
    for s, e in DAY_SESSIONS:
        out.append((datetime.combine(day.date(), s), datetime.combine(day.date(), e)))
    return out


def _own_night(code: str, day: datetime):
    n = NIGHT_SESSION.get(code)
    if n and is_trading_day(day.date()):
        return (datetime.combine(day.date(), n[0]), datetime.combine(day.date(), n[1]))
    return None


def active_sessions(code: str, now: datetime) -> list[tuple[datetime, datetime]]:
    """当前时刻可能处于的交易区间：归属今日的昨夜盘+今日日盘+今日夜盘（归属下一交易日）。"""
    out = sessions_for(code, now)
    own = _own_night(code, now)
    if own:
        out.append(own)
    return out


def in_session(code: str, now: datetime) -> bool:
    return any(s <= now < e for s, e in active_sessions(code, now))


def same_session(code: str, a: datetime, b: datetime) -> bool:
    """a、b 是否属于同一连续交易场次（排除午休/隔夜边界被误判为缺根）。"""
    sessions = active_sessions(code, a) + active_sessions(code, b)
    return any(s <= a and b <= e for s, e in sessions)


NIGHT_WINDOW = (clock(21, 0), clock(23, 0))


def in_night(now: datetime) -> bool:
    return NIGHT_WINDOW[0] <= now.time() < NIGHT_WINDOW[1]


def flat_deadline(now: datetime) -> bool:
    """隔夜缺口保护强制平窗口：日盘收盘前14:50-15:00 与 夜盘收盘前22:50-23:00。"""
    t = now.time()
    return (clock(14, 50) <= t < clock(15, 0)) or (clock(22, 50) <= t < clock(23, 0))


def is_bar_closed(code: str, ts: int, tf_min: int, now: datetime) -> bool:
    """K线闭合硬条件：bar 起点+周期 已到，且该区间属于交易时段（跨小节的bar不存在）。"""
    start = datetime.fromtimestamp(ts)
    end = start + timedelta(minutes=tf_min)
    if now < end:
        return False
    return any(s <= start and end <= e for s, e in active_sessions(code, start))


def detect_limit(code: str, prev_close: float, high: float, low: float) -> str | None:
    """封板判定：高低同价且触及近似涨跌停价。"""
    if not prev_close or high != low:
        return None
    pct = limit_pct(code)
    up, dn = prev_close * (1 + pct), prev_close * (1 - pct)
    if abs(high - up) / up < 0.002:
        return "locked_up"
    if abs(low - dn) / dn < 0.002:
        return "locked_down"
    return None


def detect_rollover(code: str, prev_close: float, open_: float, volume_ratio: float | None = None) -> bool:
    """换月疑似：开盘跳空接近涨跌停幅度，或量能骤变（主力切换）。标记供闸门，不驱动下单。"""
    if not prev_close:
        return False
    gap = abs(open_ / prev_close - 1)
    if gap >= limit_pct(code) * 0.8:
        return True
    return volume_ratio is not None and volume_ratio > 3.0