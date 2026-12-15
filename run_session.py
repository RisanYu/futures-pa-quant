"""交易时段内持续运行：每隔一段时间跑一次工作流，其余时间每几秒检查实时止损止盈。

用法：python run_session.py [--interval-min 15] [--poll-seconds 5] [--pa-max 4] [--night]
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import time
from datetime import datetime, time as clock, timedelta

from filelock import FileLock, Timeout

from workflow.calendar import is_trading_day
from workflow.market_data import live_prices as md_live_prices
from workflow.settings import FAST_CHECK_SECONDS, FAST_TRIGGER_PCT, GUARDIAN_POLL_SECONDS, PYTHON, ROOT, SESSION_INTERVAL_MIN, STATE_DIR

DAY_SESSIONS = ((clock(9, 0), clock(11, 30)), (clock(13, 30), clock(15, 0)))
NIGHT_SESSIONS = ((clock(21, 0), clock(23, 0)),)

log = logging.getLogger("session")


def sessions(night: bool):
    return DAY_SESSIONS + (NIGHT_SESSIONS if night else ())


def in_session(now: clock, night: bool) -> bool:
    return any(start <= now < end for start, end in sessions(night))


def seconds_to_next_session(now: datetime, night: bool) -> int:
    starts = []
    for day_offset in (0, 1):
        day = (now + timedelta(days=day_offset)).date()
        for start, _ in sessions(night):
            moment = datetime.combine(day, start)
            if moment > now:
                starts.append(moment)
    return max(1, int((min(starts) - now).total_seconds()))


def summarize_last_run() -> None:
    try:
        result = json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    account = result.get("account") or {}
    orders = result.get("orders") or []
    log.info(
        "本轮结果：权益 %s 元，持仓 %d 笔，调整 %d 笔；%s",
        account.get("权益"),
        len(account.get("持仓") or []),
        len(orders),
        (result.get("plan") or {}).get("summary", ""),
    )


def run_workflow_once(pa_max: int, poll_seconds: int) -> None:
    log.info("开始运行工作流（盘中模式，最多 %d 个品种）", pa_max)
    with open(STATE_DIR / "session_workflow.log", "w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [PYTHON, "-X", "utf8", str(ROOT / "run_workflow.py"), "--intraday", "--pa-max", str(pa_max)],
            cwd=ROOT,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        while process.poll() is None:
            time.sleep(poll_seconds)
    log.info("工作流结束，退出码 %s", process.returncode)
    summarize_last_run()
    try:
        from workflow import scorecard

        sc = scorecard.refresh()
        log.info("记分卡结算：总分 %s，token效率 %s，惩罚 %s", sc["总分"], sc["token效率"], sc["惩罚品种"])
    except Exception as exc:  # noqa: BLE001
        log.warning("记分卡结算失败：%s", exc)


def cycle_snapshot() -> dict:
    try:
        return json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8")).get("prices") or {}
    except (OSError, json.JSONDecodeError):
        return {}


def fast_trigger(snap: dict) -> str | None:
    """上一轮价格快照对比实时价，任一品种急变≥FAST_TRIGGER_PCT 返回该品种。"""
    if not snap:
        return None
    from workflow.settings import UNIVERSE

    live = md_live_prices([v.code for v in UNIVERSE])
    for code, p in live.items():
        base = snap.get(code)
        if base and abs(p / base - 1) >= FAST_TRIGGER_PCT:
            return code
    return None


def _had_action() -> bool:
    try:
        lr = json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    plan = lr.get("plan") or {}
    return bool(plan.get("targets") or plan.get("pending") or lr.get("orders"))


def governor(streak: int, snap: dict) -> tuple[str, int, float]:
    """token 节流阀：空仓+无波动+连续无动作→跳过LLM；超日预算→停常规轮；连续无动作→拉长间隔+减品种。"""
    from workflow import token_cost
    from workflow.risk import make_broker
    from workflow.settings import DAILY_TOKEN_BUDGET, UNIVERSE

    broker = make_broker()
    try:
        pending = json.loads((STATE_DIR / "pending_orders.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pending = []
    live = md_live_prices([v.code for v in UNIVERSE])
    move = max((abs(p / snap[c] - 1) for c, p in live.items() if snap.get(c)), default=1.0)
    over = token_cost.today_total() >= DAILY_TOKEN_BUDGET
    if over and move < FAST_TRIGGER_PCT:
        return "skip", 0, SESSION_INTERVAL_MIN
    if not broker.positions and not pending and move < 0.004 and streak >= 2:
        return "skip", 0, SESSION_INTERVAL_MIN
    pa_max = 4 if streak < 3 else 2 if streak < 6 else 1
    interval = SESSION_INTERVAL_MIN * (1 if streak < 3 else 2 if streak < 6 else 3)
    return "run", pa_max, interval


def main() -> None:
    parser = argparse.ArgumentParser(description="交易时段内持续运行工作流，并实时检查止损止盈")
    parser.add_argument("--interval-min", type=float, default=SESSION_INTERVAL_MIN, help="两次工作流之间的间隔分钟数")
    parser.add_argument("--poll-seconds", type=float, default=GUARDIAN_POLL_SECONDS, help="实时风控的检查间隔秒数")
    parser.add_argument("--pa-max", type=int, default=4, help="盘中每次最多分析几个品种")
    parser.add_argument("--night", action=argparse.BooleanOptionalAction, default=True, help="覆盖夜盘 21:00-23:00（默认开启，--no-night 关闭）")
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # 同一时间只允许一个守护进程，避免计划任务与手动启动重复下单
    lock = FileLock(str(STATE_DIR / "session.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print("已有交易时段守护在运行，本次退出")
        return

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(STATE_DIR / "session.log", encoding="utf-8"), logging.StreamHandler()],
    )
    log.info("交易时段守护已启动：间隔 %s 分钟，风控每 %s 秒，夜盘=%s", args.interval_min, args.poll_seconds, args.night)

    last_run = 0.0
    last_check = 0.0
    snap: dict = {}
    streak = 0
    cur_interval = args.interval_min
    budget_alerted = False
    while True:
        now = datetime.now()
        if not is_trading_day(now.date()):
            log.info("今天不是交易日，30 分钟后再检查")
            time.sleep(1800)
            continue
        if not in_session(now.time(), args.night):
            wait = seconds_to_next_session(now, args.night)
            log.info("不在交易时段，约 %d 分钟后进入下一时段", wait // 60)
            time.sleep(min(wait, 300))
            continue
        if time.monotonic() - last_run >= cur_interval * 60:
            mode, pa_max, cur_interval = governor(streak, snap)
            if mode == "skip":
                from workflow import token_cost
                from workflow.settings import DAILY_TOKEN_BUDGET

                if not budget_alerted and token_cost.today_total() >= DAILY_TOKEN_BUDGET:
                    budget_alerted = True
                    from workflow import notify

                    notify.emit("alert", f"【token节流】今日 token 已达预算 {DAILY_TOKEN_BUDGET:.0f} 元，停常规LLM轮，仅急变插队")
                log.info("token节流：跳过本轮LLM（streak=%d，间隔%.0f分钟）", streak, cur_interval)
                last_run = time.monotonic()
                snap = cycle_snapshot()
                continue
            run_workflow_once(pa_max or args.pa_max, args.poll_seconds)
            last_run = time.monotonic()
            snap = cycle_snapshot()
            streak = 0 if _had_action() else streak + 1
        else:
            if time.monotonic() - last_check >= FAST_CHECK_SECONDS:
                last_check = time.monotonic()
                code = fast_trigger(snap)
                if code and time.monotonic() - last_run >= 180:
                    log.info("快速触发：%s 自上一轮急变≥%.1f%%，插队一轮", code, FAST_TRIGGER_PCT * 100)
                    run_workflow_once(args.pa_max, args.poll_seconds)
                    last_run = time.monotonic()
                    snap = cycle_snapshot()
            else:
                time.sleep(min(args.poll_seconds, 10))


if __name__ == "__main__":
    main()
