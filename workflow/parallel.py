"""双账户并行：同一决策流喂 全尺寸模拟盘 + 极小实盘/SimNow，状态/锁/底线/开关完全隔离。

- 实盘独立账户 live_account.json、独立条件单、独立保本线 LIVE_FLOOR、一键停 live_halt.json。
- 证据门槛未全满前实盘最多 LIVE_MAX_LOTS_PRE_PROOF=1 手；全满后才放大（90天/200笔/消融=加仓门槛）。
- 实盘任何失败/断连/触底线 只影响实盘，模拟盘继续攒证据。
"""
from __future__ import annotations

import json
from datetime import datetime

from . import market_data as md, store
from .broker import account_lock
from .risk import BY_CODE, enforce_caps, make_broker, position_limits
from .settings import (
    LIVE_ACCOUNT_PATH,
    LIVE_FLOOR,
    LIVE_FLOOR_PCT,
    LIVE_HALT_PATH,
    LIVE_INITIAL_CASH,
    LIVE_MAX_LOTS_POST_PROOF,
    LIVE_MAX_LOTS_PRE_PROOF,
    LIVE_PER_TRADE_RISK_CAP_PCT,
    ROOT,
    STATE_DIR,
    UNIVERSE,
)

NAMES = {v.code: v.name for v in UNIVERSE}
CODES = {v.name: v.code for v in UNIVERSE}


def live_config() -> dict:
    try:
        return json.loads((ROOT / "live_config.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def live_halted() -> str | None:
    try:
        return json.loads(LIVE_HALT_PATH.read_text(encoding="utf-8")).get("reason")
    except (OSError, json.JSONDecodeError):
        return None


def set_live_halt(reason: str) -> None:
    LIVE_HALT_PATH.write_text(json.dumps({"reason": reason, "ts": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")


def clear_live_halt() -> None:
    LIVE_HALT_PATH.unlink(missing_ok=True)


def live_enabled() -> bool:
    cfg = live_config()
    if not cfg.get("enabled") or live_halted():
        return False
    if cfg.get("environment") in ("live", "实盘") and not cfg.get("setting", {}).get("程序化已报备"):
        return False
    return True


def proof_gates_met() -> bool:
    try:
        ev = json.loads((STATE_DIR / "profit_evidence.json").read_text(encoding="utf-8"))
        return not ev.get("缺口")
    except (OSError, json.JSONDecodeError):
        return False


def live_max_lots() -> int:
    return LIVE_MAX_LOTS_POST_PROOF if proof_gates_met() else LIVE_MAX_LOTS_PRE_PROOF


def live_broker():
    return make_broker(LIVE_ACCOUNT_PATH, LIVE_INITIAL_CASH, live_max_lots())


LIVE_PRINCIPAL_PATH = STATE_DIR / "live_principal.json"


def _live_principal_state() -> dict:
    try:
        return json.loads(LIVE_PRINCIPAL_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def live_floor() -> float:
    """实盘保本线：随滚存本金成正比上移，只升不降，永不低于 LIVE_FLOOR。"""
    st = _live_principal_state()
    principal = float(st.get("principal", LIVE_INITIAL_CASH))
    ratchet = float(st.get("floor_ratchet", LIVE_FLOOR))
    return max(LIVE_FLOOR, ratchet, principal * (1 - LIVE_FLOOR_PCT))


def roll_live_principal(date: str, equity: float) -> dict:
    stored = _live_principal_state()
    if stored.get("date") != date:
        prop = round(equity, 2) * (1 - LIVE_FLOOR_PCT)
        stored = {
            "date": date,
            "principal": round(equity, 2),
            "floor_ratchet": round(max(float(stored.get("floor_ratchet", LIVE_FLOOR)), prop), 2),
        }
        LIVE_PRINCIPAL_PATH.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    return stored


def get_backend():
    from .guardian import _get_live

    return _get_live()


def _send_close(backend, lb, code, price, reason):
    from .executor import ExecParams, OrderIntent, execute_with_protection

    pos = lb.position(code)
    if pos is None:
        return None
    intent = OrderIntent(code, pos.direction, "close", pos.volume, price, reason=reason)
    res = execute_with_protection(backend, intent, ExecParams())
    if res.status in ("filled", "partial"):
        lb.order(code, 0, res.avg_price or price, reason=reason)
    return res


def mirror_live(state: dict, sim_orders: list) -> dict:
    """把模拟盘目标镜像到实盘（极小手数）。失败/未启用只跳过，不影响模拟盘。"""
    if not live_enabled():
        return {"skipped": live_halted() or "live未启用"}
    backend = get_backend()
    if backend is None or not backend.connected():
        return {"skipped": "柜台未连接"}
    from .executor import ExecParams, OrderIntent, execute_with_protection

    out = []
    prices = state.get("prices", {})
    with account_lock(LIVE_ACCOUNT_PATH):
        lb = live_broker()
        for o in sim_orders:
            code = CODES.get(o.get("品种"))
            # 只镜像真实成交的目标：拒绝/维持持仓/未成交一律不碰实盘
            if not code or o.get("状态") not in ("ok", "partial") or o.get("动作") in ("拒绝", "维持持仓"):
                continue
            sim_target = int(o.get("目标手数") or 0)
            price = prices.get(code)
            if not price:
                continue
            current = lb.position(code)
            cur = (current.volume if current.direction == "long" else -current.volume) if current else 0
            sign = 1 if sim_target > 0 else -1 if sim_target < 0 else 0
            target = sign * min(abs(sim_target), live_max_lots()) if sign else 0
            if target == cur:
                continue
            stop, tp = o.get("止损价"), o.get("止盈价")
            from .execution import resolve_target

            res = resolve_target(lb, code, target, price, stop or price * 0.98, tp, lb.equity(prices), prices,
                                 floor=live_floor(), principal=LIVE_INITIAL_CASH,
                                 cap_pct=LIVE_PER_TRADE_RISK_CAP_PCT)
            if res["reason"]:
                continue
            target = res["target"]
            if target == cur:
                continue
            opening = abs(target) > abs(cur) and (cur == 0 or (target > 0) == (cur > 0))
            closing = cur != 0 and (target == 0 or (target > 0) != (cur > 0))
            # 反手/平仓/开仓统一拆步：反手=先平旧仓再开新仓，绝不下“反向平N手”的错单(2026-12-22实盘预检)
            steps = []
            if closing:
                steps.append(("close", cur, abs(cur)))
            if target != 0 and (opening or closing):
                steps.append(("open", target, abs(target) if closing else abs(target - cur)))
            if not steps:
                continue
            last_status, last_err = None, ""
            for kind, tgt, vol in steps:
                direction = "long" if tgt > 0 else "short"
                intent = OrderIntent(code, direction, kind, vol, price, stop_loss=stop, take_profit=tp,
                                     reason=f"并行镜像:{o.get('原因') or ''}")
                res = execute_with_protection(backend, intent, ExecParams())
                last_status, last_err = res.status, res.error
                if res.status not in ("filled", "partial"):
                    break
                px = res.avg_price or price
                new_pos = 0 if kind == "close" else tgt
                lb.order(code, new_pos, px, stop if kind == "open" else None, tp if kind == "open" else None,
                         f"并行镜像:{o.get('原因') or ''}")
                store.sync_fills([{
                    "time": datetime.now().isoformat(timespec="seconds"), "symbol": code,
                    "action": f"{kind}_{direction}",
                    "volume": res.filled_volume, "price": px, "pnl": 0.0,
                    "fee": 0.0, "reason": f"live:{o.get('原因') or ''}", "equity_after": lb.equity(prices),
                }], source="live")
            out.append({"code": code, "target": target, "status": last_status, "error": last_err})
        events = enforce_caps(lb, prices, floor=live_floor(), leverage=2.0)
        if events:
            set_live_halt("实盘触独立保本线，一键停实盘（模拟盘不受影响）")
            for pos in list(lb.positions):
                _send_close(backend, lb, pos.symbol, prices.get(pos.symbol, pos.open_price), "实盘保本线清仓")
    return {"orders": out}


def live_risk_tick() -> list:
    """实盘独立风控：止损止盈+柜台同步+独立底线；与模拟盘 guardian 互不影响。"""
    if not live_enabled():
        return []
    backend = get_backend()
    if backend is None or not backend.connected():
        return []
    events = []
    with account_lock(LIVE_ACCOUNT_PATH):
        lb = live_broker()
        codes = [p.symbol for p in lb.positions]
        prices = md.live_prices(codes) if codes else {}
        roll_live_principal(datetime.now().strftime("%Y-%m-%d"), lb.equity(prices))
        for pos in list(lb.positions):
            price = prices.get(pos.symbol)
            if price is None:
                continue
            sign = 1 if pos.direction == "long" else -1
            reason = None
            if pos.stop_loss is not None and sign * (pos.stop_loss - price) >= 0:
                reason = "实盘止损"
            elif pos.take_profit is not None and sign * (price - pos.take_profit) >= 0:
                reason = "实盘止盈"
            if reason:
                res = _send_close(backend, lb, pos.symbol, price, reason)
                events.append({"品种": NAMES[pos.symbol], "原因": reason, "成交": [] if res is None else [res.status]})
        events += enforce_caps(lb, prices, floor=live_floor(), leverage=2.0)
        if lb.equity(prices) <= live_floor() or any(e.get("原因") == "保本线清仓" for e in events):
            set_live_halt("实盘触独立保本线，一键停实盘（模拟盘不受影响）")
        backend.sync_to_local(lb)
    return events