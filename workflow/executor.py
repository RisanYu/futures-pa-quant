"""实盘/模拟统一执行层：把拒单、断连、滑点三类故障变成可控状态，而不是崩溃。

设计要点：
  - 拒单分类：资金不足→降手数或放弃；平今受限→改平昨或放弃并冷却；流控→退避重试；其余→放弃并告警。
  - 断连保护：连接断开超过宽限期进入 HALTED，不下新单；止损意图入队，重连对账后再执行。
  - 滑点控制：限价单挂参考价±容忍 ticks；超时未成交且价格超出容忍→撤单重挂（最多 max_chase 次），否则放弃。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

from .settings import MAX_SLIPPAGE_TICKS


@dataclass
class ExecParams:
    tolerance_ticks: int = MAX_SLIPPAGE_TICKS  # 限价相对参考价的容忍跳数（=最大滑点容忍）
    fill_timeout: float = 5.0       # 挂单等待成交秒数
    max_chase: int = 2              # 超出容忍后最多撤单重挂次数
    disconnect_grace: float = 10.0  # 断连宽限秒数，超过进入 HALTED
    retry_backoff: float = 2.0      # 流控退避秒数
    max_retries: int = 2
    reconcile_interval: float = 5.0  # 实盘定时对账间隔秒数（防幽灵单）


@dataclass
class OrderIntent:
    symbol: str
    direction: str          # long / short
    offset: str             # open / close / close_today
    volume: int
    ref_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    reason: str = ""


@dataclass
class ExecResult:
    status: str             # filled / partial / rejected / abandoned / halted / cancelled
    filled_volume: int = 0
    avg_price: float | None = None
    error: str = ""
    actions: list = field(default_factory=list)
    orderid: str | None = None


class Clock:
    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Backend(Protocol):
    def connected(self) -> bool: ...
    def market_price(self, symbol: str) -> float | None: ...
    def send_limit(self, intent: OrderIntent, price: float) -> str: ...
    def order_state(self, orderid: str) -> dict: ...
    def cancel(self, orderid: str) -> bool: ...
    def affordable_volume(self, intent: OrderIntent, price: float) -> int: ...


def classify_rejection(error: str) -> str:
    text = error or ""
    if "资金不足" in text or "保证金" in text and "不足" in text:
        return "insufficient_fund"
    if "平今" in text or "平今仓" in text:
        return "close_today_limited"
    if "流量" in text or "流控" in text or "过于频繁" in text:
        return "throttled"
    return "other"


# 在途报单锁：同一品种发过单即进入 Pending，锁死重复报单，直到回报/超时撤单才释放
_INFLIGHT: dict[str, str] = {}
_INFLIGHT_LOCK = threading.Lock()


def execute_with_protection(backend: Backend, intent: OrderIntent, params: ExecParams, clock: Clock | None = None) -> ExecResult:
    """带故障保护+在途锁的下单入口。同一品种在途期间拒绝重复报单防超仓。"""
    clock = clock or Clock()
    with _INFLIGHT_LOCK:
        if intent.symbol in _INFLIGHT:
            return ExecResult(status="halted", error=f"{intent.symbol} 已有在途报单，锁死重复报单防超仓", actions=["duplicate_blocked"])
        _INFLIGHT[intent.symbol] = "pending"
    try:
        return _execute_locked(backend, intent, params, clock)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(intent.symbol, None)


def clear_inflight() -> None:
    """启动对账完成后才允许调用：解除在途锁（顺序见 guardian.recover）。"""
    with _INFLIGHT_LOCK:
        _INFLIGHT.clear()


def _tolerance_ticks(intent: OrderIntent) -> int:
    from .settings import SLIPPAGE_TICKS_BY_CODE, MAX_SLIPPAGE_TICKS

    return int(SLIPPAGE_TICKS_BY_CODE.get(intent.symbol, MAX_SLIPPAGE_TICKS))


def _execute_locked(backend: Backend, intent: OrderIntent, params: ExecParams, clock: Clock) -> ExecResult:
    result = ExecResult(status="abandoned")

    if not backend.connected():
        result.status = "halted"
        result.error = "柜台断连，意图入队等待重连对账"
        result.actions.append("queue_until_reconnect")
        return result

    price = backend.market_price(intent.symbol)
    if price is None:
        result.error = "无行情参考价"
        return result

    tick = _tick_of(intent)
    tol = _tolerance_ticks(intent)
    sign = 1 if intent.direction == "long" else -1
    limit = price + sign * tol * tick
    chase = 0
    retries = 0

    while True:
        orderid = backend.send_limit(intent, limit)
        result.orderid = orderid
        result.actions.append(f"send_limit@{limit}")
        deadline = clock.time() + params.fill_timeout
        while True:
            state = backend.order_state(orderid)
            if state.get("status") in ("filled", "partial", "rejected", "cancelled"):
                break
            if clock.time() >= deadline:
                break
            clock.sleep(0.05)
        state = backend.order_state(orderid)
        status = state.get("status", "unknown")

        if status in ("filled", "partial"):
            result.status = status
            result.filled_volume = state.get("filled_volume", 0)
            result.avg_price = state.get("avg_price")
            return result

        if status == "rejected":
            kind = classify_rejection(state.get("error", ""))
            result.error = state.get("error", "")
            if kind == "insufficient_fund":
                afford = backend.affordable_volume(intent, limit)
                if afford >= 1 and afford < intent.volume:
                    result.actions.append(f"reduce_volume {intent.volume}->{afford}")
                    intent = OrderIntent(**{**intent.__dict__, "volume": afford})
                    continue
                result.status = "rejected"
                result.actions.append("skip_insufficient_fund")
                return result
            if kind == "close_today_limited":
                if intent.offset == "close_today":
                    result.actions.append("switch_to_close_yesterday")
                    intent = OrderIntent(**{**intent.__dict__, "offset": "close"})
                    continue
                result.status = "rejected"
                result.actions.append("cooldown_close_today")
                return result
            if kind == "throttled" and retries < params.max_retries:
                retries += 1
                result.actions.append(f"backoff_retry {retries}")
                clock.sleep(params.retry_backoff)
                continue
            result.status = "rejected"
            result.actions.append(f"skip_{kind}")
            return result

        # 无回执（submitting/unknown=柜台未确认接受）：先对账拿权威状态，防"已成交但丢回执"补单双重开仓。
        # pending/not_traded=已接受未成交，属正常限价挂单，走滑点追单逻辑而非 ghost。
        if status in ("submitting", "unknown") and hasattr(backend, "reconcile"):
            backend.reconcile()
            state = backend.order_state(orderid)
            status = state.get("status", "unknown")
            if status in ("filled", "partial"):
                result.status = status
                result.filled_volume = state.get("filled_volume", 0)
                result.avg_price = state.get("avg_price")
                return result
        if status in ("submitting", "unknown"):
            backend.cancel(orderid)
            result.status = "abandoned"
            result.error = "柜台无回执，撤单后放弃，待对账确认（防双重开仓）"
            result.actions.append("ghost_safe_abandon")
            return result

        # 已确认撤单/死亡：判断是否超出滑点容忍
        current = backend.market_price(intent.symbol)
        if current is None:
            result.status = "halted"
            result.error = "行情中断"
            return result
        beyond = sign * (current - limit) > tol * tick
        if beyond and chase < params.max_chase:
            backend.cancel(orderid)
            chase += 1
            limit = current + sign * tol * tick
            result.actions.append(f"cancel_requote {chase}@{limit}")
            continue
        backend.cancel(orderid)
        result.status = "abandoned"
        result.error = "超出滑点容忍且重挂次数用尽" if beyond else "挂单超时未成交"
        result.actions.append("cancel_abandon")
        return result


def _tick_of(intent: OrderIntent) -> float:
    from .risk import BY_CODE

    return BY_CODE[intent.symbol].price_tick if intent.symbol in BY_CODE else 1.0
