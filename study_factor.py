"""因子两种用法离线测试（复权D1，次日开盘进，ATR1.5止损，40日时间止损，含摩擦）。

A) 入场合议：tail 信号按因子同向/反向/空仓分组看期望
B) 因子独立源：|pos|>=阈值 即按因子方向开仓（全部12品种 vs 仅OOS通过的9个）
用法：python study_factor.py [--per-code 250]
"""
from __future__ import annotations

import argparse
import json

import numpy as np

from study_capacity import replay
from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40
PASSED = {"c", "cs", "fg", "m", "ma", "rb", "rm", "sr", "v"}


def load_factor(code):
    d = json.load(open(f"outputs/factor_{code}.json", encoding="utf-8"))
    return np.array(d["time"], dtype=np.int64), np.array(d["pos"], dtype=float)


def stats(x):
    x = np.array([v for v in x if v is not None])
    if not len(x):
        return {"n": 0}
    sd = x.std(ddof=1)
    return {"n": len(x), "mean": round(float(x.mean()), 1), "win": round(float((x > 0).mean() * 100), 1),
            "t": round(float(x.mean() / (sd / np.sqrt(len(x)))), 2)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=250)
    ap.add_argument("--oos-only", action="store_true")
    args = ap.parse_args()
    rng = np.random.default_rng(777)
    tail_same, tail_opp, tail_flat = [], [], []
    fac = {thr: {"all": [], "passed": []} for thr in (0.05, 0.3, 0.5)}
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 800:
            continue
        ft, fpos = load_factor(code)
        fmap = dict(zip(ft.tolist(), fpos.tolist()))
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        ts = df["time"].to_numpy(np.int64)
        lo_start = max(300, int(len(df) * 0.75)) if args.oos_only else 300
        idxs = rng.choice(np.arange(lo_start, len(df) - 45), size=min(args.per_code, max(1, len(df) - 45 - lo_start)), replace=False)
        for t in idxs:
            t = int(t)
            a = atr[t]
            if a <= 0:
                continue
            pos = fmap.get(int(ts[t]))
            if pos is None:
                continue
            # A) tail 信号分组
            if 0.002 <= a / c[t] <= 0.012 and (c[t] > ma20[t] or c[t] < ma20[t]):
                sign = 1 if c[t] > ma20[t] else -1
                o = df["open"].to_numpy(float)
                hi = df["high"].to_numpy(float)
                lo = df["low"].to_numpy(float)
                cl = df["close"].to_numpy(float)
                entry = float(o[t + 1])
                stop = entry - sign * min(1.5 * a, 0.02 * entry)
                bars = [(float(o[i]), float(hi[i]), float(lo[i]), float(cl[i])) for i in range(t + 2, min(t + 2 + HORIZON, len(df)))]
                if len(bars) >= 10:
                    p, _, _ = replay(bars, sign, entry, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                    if abs(pos) < 0.05:
                        tail_flat.append(p)
                    elif sign * pos > 0:
                        tail_same.append(p)
                    else:
                        tail_opp.append(p)
            # B) 因子独立信号
            for thr, box in fac.items():
                if abs(pos) >= thr:
                    sign = 1 if pos > 0 else -1
                    o = df["open"].to_numpy(float)
                    hi = df["high"].to_numpy(float)
                    lo = df["low"].to_numpy(float)
                    cl = df["close"].to_numpy(float)
                    entry = float(o[t + 1])
                    stop = entry - sign * min(1.5 * a, 0.02 * entry)
                    bars = [(float(o[i]), float(hi[i]), float(lo[i]), float(cl[i])) for i in range(t + 2, min(t + 2 + HORIZON, len(df)))]
                    if len(bars) >= 10:
                        p, _, _ = replay(bars, sign, entry, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                        box["all"].append(p)
                        if code in PASSED:
                            box["passed"].append(p)
    out = {
        "A_tail_same_factor": stats(tail_same), "A_tail_opposite_factor": stats(tail_opp), "A_tail_factor_flat": stats(tail_flat),
        **{f"B_factor_thr{thr}_all": stats(fac[thr]["all"]) for thr in fac},
        **{f"B_factor_thr{thr}_passed9": stats(fac[thr]["passed"]) for thr in fac},
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_factor.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()