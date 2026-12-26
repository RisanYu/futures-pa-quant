"""独立风控守护（无状态）：交易时段内每几秒检查止损止盈与条件单。

持仓与风控规则全部持久化在 paper_account.json / principal.json / pending_orders.json，
本进程每次 tick 都从磁盘重新加载（无状态）。总控工作流或会话重启、断网时，
本进程仍持续管理持仓风控——对应「auto-trader 单点故障谁来管风控」的答案。
启动时先做一次恢复自检（等价 fetch_positions + 恢复状态机）。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from filelock import FileLock, Timeout

from run_session import in_session, seconds_to_next_session
from workflow import notify
from workflow.calendar import is_trading_day
from workflow.guardian import tick
from workflow.risk import make_broker
from workflow.settings import GUARDIAN_POLL_SECONDS, STATE_DIR

log = logging.getLogger("guardian")


def trading_now(now: datetime) -> bool:
    """风控守护在线时段：日盘 + 夜盘（21:00-23:00 同样要盯止损/移动止损/缺口保护）。"""
    return is_trading_day(now.date()) and in_session(now.time(), True)


def recover() -> None:
    """启动对账固定顺序：①查CTP当日委托/成交/持仓 ②与本地pending/账户对账 ③最后才解除在途锁。"""
    from workflow import market_data as md
    from workflow.guardian import _get_live, _load_pending, _save_pending
    from workflow.settings import UNIVERSE

    broker = make_broker()
    live = _get_live()
    if live is not None:
        live.reconcile()  # ① ReqQryOrder/ReqQryTrade/ReqQryInvestorPosition
        diffs = live.sync_to_local(broker)  # ② 柜台为准覆盖本地
        if diffs:
            log.warning("启动对账差异（已以柜台为准覆盖）：%s", "；".join(diffs))
    now = datetime.now().isoformat(timespec="seconds")
    pending = [o for o in _load_pending() if o.get("expires_at", "") > now and broker.position(o["code"]) is None]
    _save_pending(pending)
    from workflow import executor

    executor.clear_inflight()  # ③ 对账完成后才解除在途锁
    prices = md.live_prices([v.code for v in UNIVERSE])
    equity = broker.equity(prices)
    log.info(
        "风控守护启动（对账完成）：持仓 %d 笔，条件单 %d 笔，权益 %.0f 元，可用 %.0f 元",
        len(broker.positions), len(pending), equity, broker.cash,
    )
    for pos in broker.positions:
        log.info("恢复持仓：%s %s %d 手 开仓 %.2f 止损 %s 止盈 %s",
                 pos.symbol, pos.direction, pos.volume, pos.open_price, pos.stop_loss, pos.take_profit)


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(STATE_DIR / "guardian.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print("已有风控守护在运行，退出")
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(STATE_DIR / "guardian.log", encoding="utf-8"), logging.StreamHandler()],
    )
    recover()
    while True:
        now = datetime.now()
        if not trading_now(now):
            time.sleep(min(seconds_to_next_session(now, True), 300))
            continue
        try:
            events = tick()
        except Exception as exc:  # noqa: BLE001
            log.warning("风控检查失败：%s", exc)
            time.sleep(GUARDIAN_POLL_SECONDS)
            continue
        for event in events:
            log.info("%s：%s", event["原因"], event["品种"])
            notify.emit("risk", notify.format_risk(event), event)
        try:
            from workflow import parallel

            for ev in parallel.live_risk_tick():
                log.info("实盘风控：%s %s", ev.get("原因"), ev.get("品种"))
                notify.emit("alert", f"【实盘风控】{ev.get('原因')} {ev.get('品种')}")
        except Exception as exc:  # noqa: BLE001
            log.warning("实盘风控检查失败（不影响模拟盘）：%s", exc)
        time.sleep(GUARDIAN_POLL_SECONDS)


if __name__ == "__main__":
    main()