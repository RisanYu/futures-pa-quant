"""入场计划精修（参考架构 B7）：ATR 缩放止损 + SR 结构目标 + 1m 触发确认。

PA 保留方向/下单类型/入场价的主权；止损止盈改由波动与结构决定，不再接受固定点数 1:1 计划。
没有满足盈亏比的结构目标时拒绝，不臆造目标。全部读本地库已收盘K线，不发起网络请求。
"""
from __future__ import annotations

import time

import numpy as np

from . import store
from .risk import BY_CODE
from .settings import (
    ENTRY_ATR_MULT,
    ENTRY_ATR_N,
    ENTRY_CONFIRM_PERIOD,
    MIN_REWARD_RISK,
    STOP_DISTANCE_PCT,
)


def atr(code: str, period: str = "15", n: int = ENTRY_ATR_N) -> float | None:
    df = store.load_candles(code, period)
    if df is None or len(df) < n + 1:
        return None
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    prev = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - prev), np.abs(l[1:] - prev)))
    value = float(tr[-n:].mean())
    return value if value > 0 else None


def refine_plan(code: str, direction: str, entry: float, levels: dict, allow_no_target: bool = False,
                atr_period: str = "15") -> tuple[float | None, float | None, bool, str, dict]:
    """返回 (止损, 目标, 是否可用, 拒绝原因, 指标)。止损=ATR×倍数且不超过2%上限；目标=方向侧最近合格结构位。"""
    inst = BY_CODE.get(code)
    if inst is None or not entry or entry <= 0:
        return None, None, False, "未知品种或入场价无效", {}
    sign = 1 if direction == "long" else -1
    a = atr(code, atr_period)
    if a is None:
        return None, None, False, "分钟K线不足，无法计算ATR", {}
    tick = inst.price_tick
    dist = min(a * ENTRY_ATR_MULT, entry * STOP_DISTANCE_PCT)
    dist = max(dist, tick * 2)
    stop = round((entry - sign * dist) / tick) * tick
    risk = abs(entry - stop) * inst.multiplier
    if risk <= 0:
        return None, None, False, "止损距离为零", {}
    zones = (levels or {}).get("resistances" if sign > 0 else "supports") or []
    target = None
    for z in zones:
        px = z.get("price")
        if not isinstance(px, (int, float)):
            continue
        reward = (px - entry) * sign * inst.multiplier
        if reward >= MIN_REWARD_RISK * risk:
            target = round(float(px) / tick) * tick
            break
    metrics = {
        "ATR": round(a, 2),
        "止损金额": round(risk, 1),
        "止损距离ATR倍数": round(abs(entry - stop) / a, 2),
    }
    if target is None:
        if allow_no_target:
            metrics.update(目标金额=None, 盈亏比=None, 目标来源="无(尾巴40天)")
            return stop, None, True, "", metrics
        return stop, None, False, f"无盈亏比≥{MIN_REWARD_RISK}的结构目标位", metrics
    reward = abs(target - entry) * inst.multiplier
    metrics.update(目标金额=round(reward, 1), 盈亏比=round(reward / risk, 2), 目标来源="阻力位" if sign > 0 else "支撑位")
    return stop, target, True, "", metrics


def confirm_entry(code: str, direction: str, entry: float, now_ts: float | None = None) -> bool:
    """1m 触发确认：最近一根已收盘1mK线触及入场价且收在有利一侧（多头下探收回/空头冲高回落）。"""
    df = store.load_candles(code, ENTRY_CONFIRM_PERIOD)
    if df is None or df.empty:
        return False
    now_ts = now_ts if now_ts is not None else time.time()
    closed = df[df["time"] + 60 <= now_ts]
    if closed.empty:
        return False
    bar = closed.iloc[-1]
    if now_ts - float(bar["time"]) > 180:
        return False
    if direction == "long":
        return bool(bar["low"] <= entry <= bar["close"])
    return bool(bar["close"] <= entry <= bar["high"])