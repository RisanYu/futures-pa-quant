"""引擎不变性冻结基准（借鉴 Self-Evolving_Trader dummy_decider）+ 同根双触1m顺序解析。

基准跑固定历史前缀(前1500根)+固定种子，数据增长不改变基准；改引擎后数字必须不变。
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from study_capacity import replay
from study_intraday import series
from workflow import ablation, store
from workflow.broker import Instrument, PaperBroker
from workflow.risk import BY_CODE

FAILS = []
FROZEN = {"n": 136, "mean": 310.32, "win": 31.62, "stops": 91, "sum": 42203.5}  # 2026-12-22 换月复权因子随新bar更新后重冻


def check(name, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def frozen_baseline():
    rng = np.random.default_rng(777)
    pnls = []
    stops = 0
    for code in BY_CODE:
        df = store.load_candles(code, "D1").iloc[:1500]
        if len(df) < 300:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - 41), size=60, replace=False)
        for t in idxs:
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0:
                continue
            b = ablation.baseline_tail(code, df.iloc[: t + 1])
            if not b.get("direction"):
                continue
            sign = 1 if b["direction"] == "long" else -1
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 41)]
            p, kind, _ = replay(bars, sign, ref, b["stop"], None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            pnls.append(p)
            stops += kind == "stop"
    pnls = np.array(pnls)
    got = {"n": len(pnls), "mean": round(float(pnls.mean()), 2), "win": round(float((pnls > 0).mean() * 100), 2),
           "stops": stops, "sum": round(float(pnls.sum()), 1)}
    check("引擎冻结基准不变", got == FROZEN, f"got={got}")


def _broker_with_long():
    inst = BY_CODE["fg"]
    b = PaperBroker(Path(tempfile.mkdtemp()) / "a.json",
                    {"fg": Instrument(inst.multiplier, inst.margin_rate, inst.fee_per_lot, inst.price_tick)},
                    initial_cash=5000)
    b.order("fg", 1, 860.0, 850.0, 870.0, "开多")
    return b


def _minute_df(rows):
    return pd.DataFrame(rows, columns=["time", "open", "high", "low", "close"])


def same_bar_order():
    ts = datetime(2026, 12, 10, 9, 0).timestamp()
    tp_first = _minute_df([(ts, 860, 872, 855, 871), (ts + 300, 871, 872, 845, 846)])
    sl_first = _minute_df([(ts, 860, 865, 845, 846), (ts + 300, 846, 872, 845, 871)])
    both_one = _minute_df([(ts, 860, 872, 845, 860)])
    empty = _minute_df([])
    for name, df, expect in (("1m先触止盈→止盈", tp_first, "take_profit"),
                             ("1m先触止损→止损", sl_first, "stop_loss"),
                             ("单根1m双触→保守止损", both_one, "stop_loss"),
                             ("无1m→保守止损", empty, "stop_loss")):
        b = _broker_with_long()
        with patch.object(store, "load_candles", return_value=df):
            fills = b.on_bar("fg", 860.0, 875.0, 845.0, 860.0, str(ts))
        check(name, bool(fills) and fills[0]["reason"] == expect, str(fills[:1]))


def main():
    frozen_baseline()
    same_bar_order()
    print(f"=== engine_invariance {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()