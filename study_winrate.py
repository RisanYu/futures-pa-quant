"""胜率提升训练：入场侧变体消融（双种子交叉验证），目标胜率↑且 e/t 不降。

W0 基线尾巴；W1 趋势对齐(MA20 vs MA60)；W2 不追延伸(|C-MA20|<=1.5ATR)；
W3 回踩MA20限价入场(5根内触及才成交)；W4 波动率带收窄0.3-0.9%；W5 止损2.0ATR；
W6=W1+W2；W7=W1+W2+W5。只读离线数据，不写交易状态。
用法：python study_winrate.py [--per-code 250]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np

from study_capacity import replay
from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40
VARIANTS = ("W0", "W1", "W2", "W3", "W4", "W5", "W6", "W7")


def run_seed(seed: int, per_code: int) -> dict:
    rng = np.random.default_rng(seed)
    res = {k: [] for k in VARIANTS}
    days = set()
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - HORIZON - 1), size=min(per_code, len(df) - HORIZON - 91), replace=False)
        for t in idxs:
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0:
                continue
            days.add(datetime.fromtimestamp(df["time"].iloc[t]).strftime("%Y-%m-%d"))
            up, dn = ref > ma20[t], ref < ma20[t]
            if not (up or dn):
                continue
            sign = 1 if up else -1
            band = 0.002 <= a / ref <= 0.012
            aligned = (ma20[t] > ma60[t]) if sign > 0 else (ma20[t] < ma60[t])
            extended = abs(ref - ma20[t]) > 1.5 * a
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
            stop15 = ref - sign * min(1.5 * a, 0.02 * ref)
            stop20 = ref - sign * min(2.0 * a, 0.02 * ref)
            cfg = {
                "W0": (band, True, True, ref, stop15, bars),
                "W1": (band, aligned, True, ref, stop15, bars),
                "W2": (band, True, not extended, ref, stop15, bars),
                "W4": (0.003 <= a / ref <= 0.009, True, True, ref, stop15, bars),
                "W5": (band, True, True, ref, stop20, bars),
                "W6": (band, aligned, not extended, ref, stop15, bars),
                "W7": (band, aligned, not extended, ref, stop20, bars),
            }
            for k, (vb, ok1, ok2, entry, stop, fb) in cfg.items():
                if not (vb and ok1 and ok2):
                    continue
                p, _, _ = replay(fb, sign, entry, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                res[k].append(p)
            # W3 回踩限价：5根内触及MA20才成交，入场=MA20，止损按入场重算
            if band:
                fill_i = None
                for i in range(min(5, len(bars))):
                    o, hi, lo, cl = bars[i]
                    if (lo <= ma20[t]) if sign > 0 else (hi >= ma20[t]):
                        fill_i = i
                        break
                if fill_i is not None:
                    entry = float(ma20[t])
                    stop = entry - sign * min(1.5 * a, 0.02 * entry)
                    p, _, _ = replay(bars[fill_i:], sign, entry, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                    res["W3"].append(p)
    nd = max(1, len(days))
    out = {}
    for k, v in res.items():
        if not v:
            continue
        a = np.array(v)
        sd = a.std(ddof=1)
        out[k] = {"n": len(v), "mean": round(float(a.mean()), 1), "win": round(float((a > 0).mean() * 100), 1),
                  "e": round(float(a.mean() / a[a <= 0].mean() * -1), 3) if (a <= 0).any() else 0.0,
                  "t": round(float(a.mean() / (sd / np.sqrt(len(a)))), 2) if sd > 0 else 0.0,
                  "daily_ev": round(float(a.mean()) * len(v) / nd, 1)}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=250)
    args = ap.parse_args()
    seeds = {}
    for seed in (777, 888):
        seeds[seed] = run_seed(seed, args.per_code)
        print(f"=== seed {seed} ===")
        print(f"{'变体':<4}{'n':>6}{'均盈亏':>9}{'胜率%':>7}{'e':>7}{'t':>7}{'日期望':>9}")
        for k in VARIANTS:
            r = seeds[seed].get(k)
            if r:
                print(f"{k:<4}{r['n']:>6}{r['mean']:>9}{r['win']:>7}{r['e']:>7}{r['t']:>7}{r['daily_ev']:>9}")
    (STATE_DIR / "study_winrate.json").write_text(json.dumps(seeds, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()