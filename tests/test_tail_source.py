"""日线尾巴信号源采纳测试：波动率带/趋势/无目标精修/摩擦改按风险/40天时间止损。

只 monkeypatch 读取，不写真实库。
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import ablation, entry_plan, nodes, position_mgmt
from workflow.risk import make_broker

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def df_hist(n=120, close=2000.0, spread=20.0, trend=0.0):
    c = close + trend * np.arange(n)
    return pd.DataFrame({"time": np.arange(n) * 86400 + 1_700_000_000,
                         "open": c, "high": c + spread, "low": c - spread, "close": c})


def main():
    up = df_hist(trend=2.0, spread=10.0)  # 上涨趋势, ATR/价≈1% 带内
    out = ablation.baseline_tail("fg", up)
    check("带内上涨出多头无目标", out["direction"] == "long" and out["target"] is None and out["stop"] < 2000 + 2 * 119)
    dead = df_hist(spread=1.0)  # ATR/价≈0.05% 带外
    check("太死的水不做", ablation.baseline_tail("fg", dead)["direction"] is None)
    wild = df_hist(spread=200.0)  # ≈10% 带外
    check("太疯的水不做", ablation.baseline_tail("fg", wild)["direction"] is None)
    flat = df_hist(trend=0.0)
    check("无趋势不做", ablation.baseline_tail("fg", flat)["direction"] is None)

    bars15 = df_hist(n=40, spread=10.0)
    with patch.object(entry_plan.store, "load_candles", return_value=bars15):
        s, t, ok, why, m = entry_plan.refine_plan("fg", "long", 2000.0, {}, allow_no_target=True)
        check("无目标精修放行(尾巴)", ok and t is None and m.get("目标来源", "").startswith("无"))
        s2, t2, ok2, _, _ = entry_plan.refine_plan("fg", "long", 2000.0, {}, allow_no_target=False)
        check("盘中仍要求结构目标", not ok2)

    real = make_broker()
    okg, whyg, mg = nodes._reward_gate(real, "fg", 2000.0, 1960.0, None)
    check("尾巴单摩擦按风险校验通过", okg and mg.get("盈亏比") is None)
    okg2, whyg2, _ = nodes._reward_gate(real, "fg", 2000.0, 1998.0, None)
    check("止损风险<3×摩擦被拒", not okg2)

    now = time.time()
    pos = SimpleNamespace(symbol="fg", take_profit=None, opened_at=datetime.fromtimestamp(now - 41 * 86400).isoformat(timespec="seconds"))
    d1 = pd.DataFrame({"time": np.arange(60) * 86400 + (now - 60 * 86400)})
    with patch.object(position_mgmt.store, "load_candles", return_value=d1):
        check("41天尾巴单触发时间止损", position_mgmt.tail_exit(pos, now))
        pos2 = SimpleNamespace(symbol="fg", take_profit=2100.0, opened_at=pos.opened_at)
        check("有目标单不走尾巴时间止损", not position_mgmt.tail_exit(pos2, now))
        pos3 = SimpleNamespace(symbol="fg", take_profit=None, opened_at=datetime.fromtimestamp(now - 10 * 86400).isoformat(timespec="seconds"))
        check("10天不触发", not position_mgmt.tail_exit(pos3, now))
    from datetime import datetime as _dt

    now_ts = _dt(2026, 12, 20, 12, 0).timestamp()
    fills_stop = [{"code": "cs", "action": "close_short", "reason": "实时止损",
                   "time": _dt.fromtimestamp(now_ts - 1 * 86400).isoformat(timespec="seconds")}]
    fills_old = [{"code": "cs", "action": "close_short", "reason": "实时止损",
                  "time": _dt.fromtimestamp(now_ts - 5 * 86400).isoformat(timespec="seconds")}]
    fills_tp = [{"code": "cs", "action": "close_short", "reason": "实时止盈",
                 "time": _dt.fromtimestamp(now_ts - 1 * 86400).isoformat(timespec="seconds")}]
    check("止损1天内冷却生效", ablation.stop_cooldown_active("cs", fills_stop, now_ts))
    check("止损5天后冷却解除", not ablation.stop_cooldown_active("cs", fills_old, now_ts))
    check("止盈不触发冷却", not ablation.stop_cooldown_active("cs", fills_tp, now_ts))
    check("他品种止损不影响", not ablation.stop_cooldown_active("c", fills_stop, now_ts))
    print(f"=== tail_source {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()