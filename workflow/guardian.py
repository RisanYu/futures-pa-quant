"""本地实时循环：检查止损止盈，并触发大模型挂出的限价/突破条件单。不调用大模型。"""
from __future__ import annotations

import json
import time
from datetime import datetime, time as clock

from . import market_data as md, memory, notify, entry_plan, position_mgmt
from . import contracts as _contracts
from .broker import account_lock
from .risk import enforce_caps, floor_equity, gap_unsafe, gap_overnight_allowed, make_broker, position_limits, rejection_reason, stop_and_target
from .settings import (
    CTP_SYNC_INTERVAL,
    DAILY_LOSS_LIMIT_PCT,
    INITIAL_CASH,
    PAPER_ACCOUNT_PATH,
    PENDING_ORDERS_PATH,
    ROOT,
    UNIVERSE,
)

NAMES = {v.code: v.name for v in UNIVERSE}

_live = None
_LAST_CTP_SYNC = 0.0


def _get_live():
    """实盘后端单例：仅当 live_config 启用且配置了合约映射时连接，否则返回 None（模拟盘）。"""
    global _live
    if _live is not None:
        return _live
    try:
        cfg = json.loads((ROOT / "live_config.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not cfg.get("enabled") or not cfg.get("contracts"):
        return None
    try:
        from .live_backend import LiveBackend

        backend = LiveBackend(cfg["setting"], cfg["contracts"])
        if backend.connect():
            _live = backend
    except Exception:  # noqa: BLE001
        return None
    return _live


def _load_pending() -> list[dict]:
    try:
        return json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def _save_pending(orders: list[dict]) -> None:
    PENDING_ORDERS_PATH.write_text(json.dumps(orders, ensure_ascii=False, indent=2), encoding="utf-8")


def _triggered(order: dict, price: float) -> bool:
    sign = 1 if order["direction"] == "long" else -1
    entry = order["entry_price"]
    if order["order_type"] == "限价单":
        # 做多等价格跌到入场价，做空等价格涨到入场价
        return sign * (entry - price) >= 0
    return sign * (price - entry) >= 0


def tick() -> list[dict]:
    """检查一次止损止盈与条件单，返回发生的事件。"""
    with account_lock(PAPER_ACCOUNT_PATH):
        broker = make_broker()
        fills_before = len(broker.fills)
        now = datetime.now().isoformat(timespec="seconds")
        pending = [o for o in _load_pending() if o.get("expires_at", "") > now]
        codes = sorted({pos.symbol for pos in broker.positions} | {o["code"] for o in pending})
        if not codes:
            return []
        prices = md.live_prices(codes)
        events: list[dict] = enforce_caps(broker, prices)

        for pos in list(broker.positions):
            price = prices.get(pos.symbol)
            if price is None:
                continue
            sign = 1 if pos.direction == "long" else -1
            new_stop, reason = position_mgmt.manage(pos, price, datetime.now().timestamp())
            if new_stop is not None:
                broker.order(pos.symbol, sign * pos.volume, price, new_stop, pos.take_profit, "移动止损上移")
            if pos.stop_loss is not None and sign * (pos.stop_loss - price) >= 0:
                reason = "实时止损"
            elif pos.take_profit is not None and sign * (price - pos.take_profit) >= 0:
                reason = "实时止盈"
            elif gap_unsafe(pos.symbol, price, broker.equity(prices)) and _contracts.flat_deadline(datetime.now()) \
                    and not gap_overnight_allowed(pos.symbol, price, broker.equity(prices), pos.volume):
                reason = "隔夜缺口保护强制平"
            elif position_mgmt.tail_exit(pos, datetime.now().timestamp()):
                reason = "尾巴单40天时间止损"
            if reason is None:
                continue
            result = broker.order(pos.symbol, 0, price, reason=reason)
            if result["status"] not in ("ok", "partial"):
                retry = broker.order(pos.symbol, 0, price, reason=reason + "·重试")
                if retry["status"] in ("ok", "partial"):
                    result = retry
                else:
                    notify.emit("alert", f"【风控平仓未生效】{NAMES[pos.symbol]} {reason}：{retry['message']}，请人工检查")
            events.append(
                {
                    "品种": NAMES[pos.symbol],
                    "原因": reason,
                    "触发价": price,
                    "止损价": pos.stop_loss,
                    "止盈价": pos.take_profit,
                    "成交": result["fills"],
                }
            )

        equity = broker.equity(prices)
        floor_hit = equity <= floor_equity()
        loss_limited = broker.day_start_equity - equity >= INITIAL_CASH * DAILY_LOSS_LIMIT_PCT
        remaining = []
        for order in pending:
            code = order["code"]
            price = prices.get(code)
            if price is None or not _triggered(order, price):
                remaining.append(order)
                continue
            if broker.position(code) is not None:
                # 已有持仓，条件单作废
                events.append({"品种": NAMES[code], "原因": "条件单作废", "说明": "该品种已有持仓", "成交": []})
                continue
            # 1m 触发确认：触及入场价但没收回有利一侧就不成交，避免接飞刀；继续等确认或过期
            if not entry_plan.confirm_entry(code, order["direction"], order["entry_price"]):
                remaining.append(order)
                continue
            sign = 1 if order["direction"] == "long" else -1
            stop, target_price = stop_and_target(code, sign, price, order.get("stop_loss"), order.get("take_profit"))
            reason = rejection_reason(broker, code, price, stop, equity, loss_limited)
            if reason is None and floor_hit:
                reason = "已触及保本线，停止开新仓"
            if reason is None:
                limits = position_limits(broker, code, price, stop, equity, prices)
                if limits["max_lots"] < order["lots"]:
                    reason = limits["reason"] or "风控可开手数不足"
            if reason:
                events.append({"品种": NAMES[code], "原因": "条件单被风控拒绝", "说明": reason, "成交": []})
                continue
            fill_price = order["entry_price"] if order["order_type"] == "限价单" else price
            result = broker.order(code, order["lots"] * sign, fill_price, stop, target_price, f"条件单触发（{order['order_type']}）")
            events.append(
                {
                    "品种": NAMES[code],
                    "原因": f"条件单触发（{order['order_type']}）" if result["status"] in ("ok", "partial") else "条件单未成交",
                    "说明": result["message"],
                    "触发价": price,
                    "入场价": order["entry_price"],
                    "成交": result["fills"],
                }
            )
        if remaining != pending:
            removed = [o for o in pending if o not in remaining]
            for o in removed:
                if o.get("expires_at", "") <= now:
                    notify.emit("pending", f"【挂单过期撤单】{NAMES[o['code']]} {o['order_type']} @ {o['entry_price']} 未触发，已撤")
            _save_pending(remaining)
        memory.ingest_fills(broker.fills[fills_before:])
        live = _get_live()
        if live is not None:
            global _LAST_CTP_SYNC
            if time.time() - _LAST_CTP_SYNC >= CTP_SYNC_INTERVAL:
                diffs = live.sync_to_local(broker)
                _LAST_CTP_SYNC = time.time()
                if diffs:
                    notify.emit("alert", "【柜台强制同步】以CTP为准覆盖本地：" + "；".join(diffs))
            else:
                diffs = live.reconcile_report()
                if diffs:
                    notify.emit("alert", "【柜台对账差异】" + "；".join(diffs))
        for f in broker.fills[fills_before:]:
            if (f.get("action") or "").startswith("open_"):
                pos = broker.position(f["symbol"])
                notify.emit("blackbox", notify.format_blackbox(f, pos.stop_loss if pos else None, pos.take_profit if pos else None, f.get("reason")))
        try:
            from . import store

            store.sync_fills(broker.fills[fills_before:], source="guardian")
        except Exception:  # noqa: BLE001
            pass
        return events
