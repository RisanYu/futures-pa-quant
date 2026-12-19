"""sim/实盘共享的目标解析核心（借鉴 Self-Evolving_Trader 回测实盘同引擎）。

拒绝理由→保本线→杠杆梯子→风控墙夹手数，一条路径两处复用，消灭尺度/顺序错配 bug 类。
"""
from __future__ import annotations

from .risk import CASH_RESERVE_PCT, choose_leverage, position_limits, rejection_reason


def resolve_target(broker, code: str, target: int, price: float, stop, tp, equity: float, prices: dict,
                   *, floor=None, principal=None, cap_pct=None, source=None, rec=None, requested=None,
                   bonus: int = 0, loss_limited: bool = False, floor_hit: bool = False) -> dict:
    """返回 {target, stop, tp, lev, reason}。reason 非空=拒绝开仓（调用方决定跳过或平到0）。"""
    if target == 0:
        return {"target": 0, "stop": None, "tp": None, "lev": None, "reason": None}
    reason = rejection_reason(broker, code, price, stop, equity, loss_limited)
    if reason is None and floor_hit:
        reason = "已触及保本线，停止开新仓"
    lev = None
    if reason is None:
        inst = broker.instruments[code]
        margin_room = broker.cash - CASH_RESERVE_PCT * equity
        lev = choose_leverage(source, rec, requested, equity, margin_room,
                              price, inst.multiplier, inst.margin_rate, bonus=bonus)
        limits = position_limits(broker, code, price, stop, equity, prices, leverage=lev,
                                 floor=floor, principal=principal, cap_pct=cap_pct)
        if abs(target) > limits["max_lots"]:
            if limits["max_lots"] == 0:
                reason = limits["reason"] or "风控可开手数为 0"
            else:
                target = limits["max_lots"] * (1 if target > 0 else -1)
    return {"target": target, "stop": stop, "tp": tp, "lev": lev, "reason": reason}