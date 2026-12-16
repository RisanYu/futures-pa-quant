"""2%单笔风险帽 + 再入场信号测试。只读/monkeypatch，不写真实库。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import ablation
from workflow.risk import make_broker, position_limits

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def hist_pull():
    n = 120
    c = 2000 + 2.0 * np.arange(n)
    df = pd.DataFrame({"time": np.arange(n) * 86400 + 1_700_000_000,
                       "open": c, "high": c + 10, "low": c - 10, "close": c})
    ma20 = df["close"].rolling(20).mean().iloc[-1]
    df.loc[df.index[-1], "low"] = ma20 - 1  # 回踩MA20且收在其上
    return df


def main():
    real = make_broker()
    from types import SimpleNamespace
    b = SimpleNamespace(positions=[], cash=real.cash, instruments=real.instruments,
                        max_lots=real.max_lots, equity=real.equity,
                        round_trip_cost=real.round_trip_cost, required_margin=real.required_margin)
    lim = position_limits(b, "fg", 856.0, 856.0 - 17.1, 5502.0, {})
    check("模拟盘12%墙 5502 fg风险342<=660 放行", lim["max_lots"] >= 1)
    limc = position_limits(b, "fg", 856.0, 856.0 - 17.1, 5502.0, {}, cap_pct=0.02)
    check("实盘2%帽 5502 fg342>110 拒绝+需权益", limc["max_lots"] == 0 and "需权益" in limc["reason"])
    b2 = SimpleNamespace(positions=[], cash=16000.0, instruments=real.instruments,
                         max_lots=real.max_lots, equity=real.equity,
                         round_trip_cost=real.round_trip_cost, required_margin=real.required_margin)
    lim2 = position_limits(b2, "fg", 856.0, 856.0 - 17.1, 20000.0, {}, cap_pct=0.02)
    check("实盘2%帽 20000权益 帽400>=342 放行1手", lim2["max_lots"] >= 1)

    df = hist_pull()
    fill = [{"time": (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds"),
             "action": "close_long", "reason": "实时止损"}]
    with patch.object(ablation.store, "query", return_value=fill):
        sig = ablation.reentry_signal("fg", df, 5502.0)
        check("止损后趋势未坏+回踩→再入场多头", sig is not None and sig["direction"] == "long" and sig["target"] is None)
    with patch.object(ablation.store, "query", return_value=[{**fill[0], "reason": "实时止盈"}]):
        check("止盈离场不触发再入场", ablation.reentry_signal("fg", df, 5502.0) is None)
    with patch.object(ablation.store, "query", return_value=fill):
        down = df.copy()
        down["close"] = down["close"] * 0.5  # 趋势反转
        check("趋势反转不再入场", ablation.reentry_signal("fg", down, 5502.0) is None)
    with patch.object(ablation.store, "query", return_value=[]):
        check("无止损流水不再入场", ablation.reentry_signal("fg", df, 5502.0) is None)
    print(f"=== risk_cap {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()