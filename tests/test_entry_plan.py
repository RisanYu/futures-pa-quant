"""入场精修（B7）测试：ATR 止损缩放/2%上限、结构目标盈亏比、1m 触发确认。

只 monkeypatch store.load_candles 的读取，不向真实中央库写任何合成K线。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import entry_plan

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def bars(n, close=100.0, spread=10.0, t0=None, step=900):
    t0 = t0 if t0 is not None else 1_700_000_000
    return pd.DataFrame({
        "time": [t0 + i * step for i in range(n)],
        "open": [close] * n,
        "high": [close + spread] * n,
        "low": [close - spread] * n,
        "close": [close] * n,
    })


def main():
    now = time.time()
    df15 = bars(20, close=2000.0, spread=10.0)

    with patch.object(entry_plan.store, "load_candles", return_value=df15):
        a = entry_plan.atr("fg")
        check("ATR=20（恒定振幅）", a is not None and abs(a - 20.0) < 1e-6)

        levels = {"resistances": [{"price": 2060.0}], "supports": [{"price": 1900.0}]}
        stop, target, ok, why, m = entry_plan.refine_plan("fg", "long", 2000.0, levels)
        check("ATR止损=entry-1.5×ATR", ok and abs(stop - 1970.0) < 1e-6)
        check("结构目标=2060且盈亏比2.0", ok and target == 2060.0 and abs(m["盈亏比"] - 2.0) < 1e-6)

        stop2, target2, ok2, _, m2 = entry_plan.refine_plan("fg", "long", 100.0, {"resistances": [{"price": 106.0}]})
        check("2%上限收紧止损（ATR30→2）", ok2 and abs(stop2 - 98.0) < 1e-6)

        _, t3, ok3, why3, _ = entry_plan.refine_plan("fg", "long", 2000.0, {"resistances": [{"price": 2010.0}]})
        check("无合格结构目标→拒绝", not ok3 and t3 is None and "结构目标" in why3)

        _, _, ok4, _, _ = entry_plan.refine_plan("fg", "short", 2000.0, {"supports": [{"price": 1900.0}]})
        check("空头用支撑位做目标", ok4)

    with patch.object(entry_plan.store, "load_candles", return_value=bars(5)):
        _, _, ok5, why5, _ = entry_plan.refine_plan("fg", "long", 2000.0, {})
        check("K线不足→拒绝", not ok5 and "ATR" in why5)

    def one_bar(low, close, high, age):
        return pd.DataFrame({"time": [now - age], "open": [close], "high": [high], "low": [low], "close": [close]})

    with patch.object(entry_plan.store, "load_candles", return_value=one_bar(1995.0, 2005.0, 2010.0, 120)):
        check("多头1m下探收回→确认", entry_plan.confirm_entry("fg", "long", 2000.0, now_ts=now))
    with patch.object(entry_plan.store, "load_candles", return_value=one_bar(1995.0, 1990.0, 2010.0, 120)):
        check("多头1m收在入场价下→不确认", not entry_plan.confirm_entry("fg", "long", 2000.0, now_ts=now))
    with patch.object(entry_plan.store, "load_candles", return_value=one_bar(1990.0, 1995.0, 2005.0, 120)):
        check("空头1m冲高回落→确认", entry_plan.confirm_entry("fg", "short", 2000.0, now_ts=now))
    with patch.object(entry_plan.store, "load_candles", return_value=one_bar(1995.0, 2005.0, 2010.0, 400)):
        check("1m bar过旧→不确认", not entry_plan.confirm_entry("fg", "long", 2000.0, now_ts=now))
    with patch.object(entry_plan.store, "load_candles", return_value=one_bar(1995.0, 2005.0, 2010.0, 30)):
        check("未收盘1m bar不参与确认", not entry_plan.confirm_entry("fg", "long", 2000.0, now_ts=now))

    print(f"=== entry_plan {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()