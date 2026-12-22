"""持仓管理（B8）测试：开关OFF不动作、时间止损、移动止损只收紧不放宽。

只 monkeypatch 读取与ATR，不写真实库；开关用 patch 临时打开，不改锁定常量。
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import position_mgmt

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def bars(now):
    return pd.DataFrame({
        "time": [now - 900 * k for k in range(1, 13)],
        "open": [850.0] * 12, "high": [860.0] * 12, "low": [840.0] * 12, "close": [850.0] * 12,
    })


def pos(direction="long", stop=846.0, opened_age=9 * 900):
    now = time.time()
    return SimpleNamespace(symbol="fg", direction=direction, volume=1, open_price=850.0,
                           stop_loss=stop, take_profit=862.0 if direction == "long" else 838.0,
                           opened_at=datetime.fromtimestamp(now - opened_age).isoformat(timespec="seconds"))


def main():
    now = time.time()
    df = bars(now)
    with patch.object(position_mgmt.store, "load_candles", return_value=df), \
         patch.object(position_mgmt, "atr", return_value=2.0):
        with patch.object(position_mgmt, "POSITION_MGMT_ENABLED", False):
            check("开关OFF不动作", position_mgmt.manage(pos(), 860.0, now) == (None, None))
        with patch.object(position_mgmt, "POSITION_MGMT_ENABLED", True), \
             patch.object(position_mgmt, "TIME_EXIT_BARS", 8):
            check("持仓8根无浮盈→时间止损", position_mgmt.manage(pos(), 848.0, now)[1] == "时间止损")
            check("持仓8根有浮盈→不时间止损", position_mgmt.manage(pos(), 860.0, now)[1] is None)
            check("持仓2根无浮盈→不时间止损", position_mgmt.manage(pos(opened_age=3 * 900), 848.0, now)[1] is None)
            ns, r = position_mgmt.manage(pos(), 860.0, now)
            check("浮盈2.5R→移动止损收紧到856(2×ATR)", r is None and ns == 856.0)
            ns, r = position_mgmt.manage(pos(stop=858.0), 860.0, now)
            check("移动止损不放宽（候选856<旧858）", ns is None)
            ns, r = position_mgmt.manage(pos(), 852.0, now)
            check("浮盈不足1R→不启动移动止损", ns is None and r is None)
            ns, r = position_mgmt.manage(pos(direction="short", stop=854.0), 840.0, now)
            check("空头移动止损收紧到844", r is None and ns == 844.0)
            ns, r = position_mgmt.manage(pos(stop=856.0), 860.0, now)
            check("移动止损不低于保本+2tick", ns is None or ns >= 852.0)
            calls = []
            tail = SimpleNamespace(symbol="fg", direction="long", volume=1, open_price=850.0,
                                   stop_loss=830.0, take_profit=None,
                                   opened_at=datetime.fromtimestamp(now - 9 * 900).isoformat(timespec="seconds"))
            with patch.object(position_mgmt, "atr", side_effect=lambda sym, period="15": (calls.append(period), 10.0)[1]):
                ns, r = position_mgmt.manage(tail, 875.0, now)
                check("尾巴单追踪用D1 ATR且无保本底→875-2×10=855", r is None and ns == 855.0 and calls == ["D1"])
                tail.stop_loss = 856.0
                ns, r = position_mgmt.manage(tail, 875.0, now)
                check("尾巴单追踪只上移不放宽(候选855<旧856)", ns is None)
        with patch.object(position_mgmt, "POSITION_MGMT_ENABLED", True), \
             patch.object(position_mgmt, "TIME_EXIT_BARS", 0):
            check("TIME_EXIT_BARS=0暂停时间止损", position_mgmt.manage(pos(), 848.0, now)[1] is None)
    print(f"=== position_mgmt {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()