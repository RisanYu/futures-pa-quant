"""非PA信号实验：多周期时序动量 / 唐奇安突破 / 短期反转（复权D1，次日开盘成交，含摩擦）。

与现行尾巴源(波动率带+MA20)同口径对比：信号日收盘出 → 次日开盘进，ATR1.5×止损(≤2%)，40日时间止损。
用法：python study_nonpa.py
"""
from __future__ import annotations

import json

import numpy as np

from study_capacity import replay
from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40


def entry_next_open(df, t):
    """返回 (entry_price, stop, bars)：次日开盘进场，止损=开盘-1.5×ATR(≤2%)。"""
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    entry = float(o[t + 1])
    bars = [(float(o[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 2, min(t + 2 + HORIZON, len(df)))]
    return entry, bars


def run_variant(name, signal_fn):
    rng = np.random.default_rng(777)
    pnls = []
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 260:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        o = df["open"].to_numpy(float)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        for t in rng.choice(np.arange(250, len(df) - 45), size=250, replace=False):
            t = int(t)
            sign = signal_fn(c, h, l, ma20, ma60, hi20, lo20, atr, t)
            if not sign:
                continue
            entry, bars = entry_next_open(df, t)
            if len(bars) < 10:
                continue
            a = atr[t]
            stop = entry - sign * min(1.5 * a, 0.02 * entry)
            p, _, _ = replay(bars, sign, entry, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            pnls.append(p)
    x = np.array(pnls)
    if not len(x):
        return {"n": 0}
    sd = x.std(ddof=1)
    return {"n": len(x), "mean": round(float(x.mean()), 1), "win": round(float((x > 0).mean() * 100), 1),
            "t": round(float(x.mean() / (sd / np.sqrt(len(x)))), 2)}


def sig_multi_mom(c, h, l, ma20, ma60, hi20, lo20, atr, t):
    """多周期时序动量集成：10/20/60/120日收益均值方向（趋势越一致越明确）。"""
    if t < 125:
        return 0
    score = sum(np.sign(c[t] / c[t - lb] - 1) for lb in (10, 20, 60, 120)) / 4.0
    if abs(score) < 0.5:
        return 0
    return 1 if score > 0 else -1


def sig_donchian(c, h, l, ma20, ma60, hi20, lo20, atr, t):
    """唐奇安20日突破：收盘破20日高/低点。"""
    if t < 25:
        return 0
    if c[t] >= h[t - 20:t].max():
        return 1
    if c[t] <= l[t - 20:t].min():
        return -1
    return 0


def sig_reversal(c, h, l, ma20, ma60, hi20, lo20, atr, t):
    """短期反转：3日跌超2ATR买、涨超2ATR卖（逆势）。"""
    if t < 5 or atr[t] <= 0:
        return 0
    r3 = c[t] - c[t - 3]
    if r3 <= -2 * atr[t]:
        return 1
    if r3 >= 2 * atr[t]:
        return -1
    return 0


def sig_tail_baseline(c, h, l, ma20, ma60, hi20, lo20, atr, t):
    a = atr[t]
    if a <= 0 or not (0.002 <= a / c[t] <= 0.012):
        return 0
    if c[t] > ma20[t]:
        return 1
    if c[t] < ma20[t]:
        return -1
    return 0


def main() -> None:
    out = {
        "tail_baseline_nextopen": run_variant("tail", sig_tail_baseline),
        "multi_horizon_mom": run_variant("multi_mom", sig_multi_mom),
        "donchian20_breakout": run_variant("donchian", sig_donchian),
        "short_reversal_3d": run_variant("rev3", sig_reversal),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_nonpa.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()