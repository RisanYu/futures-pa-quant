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


def recover() -> None:
    """启动自检：从磁盘恢复持仓/资金，丢弃过期条件单，报告恢复结果。"""
    from workflow import market_data as md
    from workflow.settings import UNIVERSE

    broker = make_broker()
    prices = md.live_prices([v.code for v in UNIVERSE])
    equity = broker.equity(prices)
    log.info(
        "风控守护启动（无状态恢复）：持仓 %d 笔，权益 %.0f 元，可用 %.0f 元",
        len(broker.positions), equity, broker.cash,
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
        if not is_trading_day(now.date()) or not in_session(now.time(), False):
            time.sleep(min(seconds_to_next_session(now, False), 300))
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
        time.sleep(GUARDIAN_POLL_SECONDS)


if __name__ == "__main__":
    main()