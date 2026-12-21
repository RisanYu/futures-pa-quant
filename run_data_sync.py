"""数据同步进程：历史回填 + 盘中增量入库，与交易进程分离。

工作流读本地中央库，这里负责把新浪/akshare 行情持续写进去：
  - 盘中每 5 分钟同步一次 15 分钟 K 线（逐品种 upsert）
  - 收盘后 15:05 补一次日线
  - 启动时把已有 parquet 日线回填进库

用法：
    python run_data_sync.py --backfill   一次性回填（日线 + 近期分钟线）后退出
    python run_data_sync.py --once       同步一轮后退出（测试用）
    python run_data_sync.py              常驻，由看门狗拉起
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, time as clock

import pandas as pd

from workflow import market_data as md, sources, store
from workflow.calendar import is_trading_day
from workflow.settings import DATA_DIR, ENTRY_CONFIRM_PERIOD, INTRADAY_PERIOD, UNIVERSE

DAY_SESSIONS = ((clock(9, 0), clock(11, 30)), (clock(13, 30), clock(15, 0)), (clock(21, 0), clock(23, 0)))


def log(message: str) -> None:
    print(f"{datetime.now():%m-%d %H:%M:%S} {message}", flush=True)


def in_session(t: clock) -> bool:
    return any(start <= t < end for start, end in DAY_SESSIONS)


def backfill() -> None:
    store.init_db()
    for v in UNIVERSE:
        path = md.parquet_path(DATA_DIR, v)
        if path.exists():
            df = pd.read_parquet(path)
        else:
            df = md.fetch_daily(v.sina)
            path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(path, index=False)
        n = store.upsert_candles(v.code, "D1", df)
        k = 0
        try:
            k = store.upsert_candles(v.code, INTRADAY_PERIOD, md.intraday_bars(v.sina, INTRADAY_PERIOD))
        except Exception as exc:  # noqa: BLE001
            log(f"[{v.name}] 分钟线回填失败：{exc}")
        try:
            store.upsert_candles(v.code, ENTRY_CONFIRM_PERIOD, md.intraday_bars(v.sina, ENTRY_CONFIRM_PERIOD))
        except Exception as exc:  # noqa: BLE001
            log(f"[{v.name}] 1m回填失败：{exc}")
        log(f"[{v.name}] 日线 {n} 根，分钟线 {k} 根")
        time.sleep(0.5)


def sync_intraday() -> None:
    ok = 0
    for v in UNIVERSE:
        try:
            store.upsert_candles(v.code, INTRADAY_PERIOD, md.intraday_bars(v.sina, INTRADAY_PERIOD))
            ok += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[{v.name}] 分钟线同步失败：{exc}")
        time.sleep(0.4)
    log(f"分钟线增量同步完成 {ok}/{len(UNIVERSE)}")


def sync_confirm() -> None:
    """1m K线增量：供限价/突破单的触发确认（只读库已收盘bar，不在交易循环里发网络请求）。"""
    ok = 0
    for v in UNIVERSE:
        try:
            store.upsert_candles(v.code, ENTRY_CONFIRM_PERIOD, md.intraday_bars(v.sina, ENTRY_CONFIRM_PERIOD))
            ok += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[{v.name}] 1m同步失败：{exc}")
        time.sleep(0.2)
    log(f"1m增量同步完成 {ok}/{len(UNIVERSE)}")


def sync_daily() -> None:
    md.update_all(DATA_DIR, UNIVERSE)
    # 换月复权必须每日重做：raw 备份+新bar → 比例后复权 → 写回DB，否则原始新bar会覆盖复权序列(2026-12-21事故)
    from workflow import data_quality

    rep = data_quality.apply_all(apply=True)
    log(f"日线收盘同步完成（含换月复权 {len(rep.get('codes', {}))} 品种）")
    for v in UNIVERSE[:4]:
        diff = sources.crosscheck_daily(v)
        if diff is not None and diff > 0.5:
            from workflow import notify

            notify.emit("alert", f"【数据交叉校验】{v.name} 东财 vs 新浪日线收盘偏差 {diff}%，请检查源清洗差异")
            log(f"[交叉校验] {v.name} 偏差 {diff}%")


def main() -> None:
    parser = argparse.ArgumentParser(description="行情数据同步：回填 + 盘中增量入库")
    parser.add_argument("--backfill", action="store_true", help="一次性回填后退出")
    parser.add_argument("--once", action="store_true", help="同步一轮后退出")
    parser.add_argument("--interval", type=float, default=300, help="盘中增量同步间隔秒数")
    args = parser.parse_args()

    if args.backfill:
        backfill()
        return

    store.init_db()
    if not store.candle_counts():
        log("中央库为空，先回填日线")
        backfill()

    if args.once:
        if is_trading_day() and datetime.now().time() >= clock(15, 5):
            sync_daily()
        sync_intraday()
        sync_confirm()
        return

    log(f"数据同步常驻启动：盘中每 {args.interval:.0f} 秒增量同步")
    last_daily = ""
    last_intraday = 0.0
    last_confirm = 0.0
    last_hb = 0.0
    while True:
        now = datetime.now()
        sources.heartbeat()
        if not is_trading_day(now.date()) and time.monotonic() - last_hb >= 600:
            log("休市心跳：数据同步常驻待开盘（无新行情不增量）")
            last_hb = time.monotonic()
        if is_trading_day(now.date()):
            today = now.strftime("%Y-%m-%d")
            if now.time() >= clock(15, 5) and last_daily != today:
                try:
                    sync_daily()
                    last_daily = today
                except Exception as exc:  # noqa: BLE001
                    log(f"日线同步失败：{exc}")
            if in_session(now.time()):
                if time.monotonic() - last_intraday >= args.interval:
                    sync_intraday()
                    last_intraday = time.monotonic()
                if time.monotonic() - last_confirm >= 60:
                    sync_confirm()
                    last_confirm = time.monotonic()
        time.sleep(20)


if __name__ == "__main__":
    main()