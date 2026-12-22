"""盈利保护出场对比（复权数据，vol带+MA20尾巴信号）：无目标基线 vs 保本/回撤/移动/目标。

E0 基线：止损 + 40根时间止损
E1 保本：浮盈达1R后止损上移至开仓价
E2 回撤50%：浮盈曾达≥1R，收盘回吐峰值利润≥50%即平
E3 回撤33%：同上阈值33%
E4 目标2R：浮盈达+2R即平
E5 追踪2ATR：浮盈达1R后止损=收盘-2×ATR只上移
用法：python study_exit2.py [--per-code 250]
"""
from __future__ import annotations

import argparse
import json

import numpy as np

from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40


def sim(bars, sign, entry, stop, atr0, mult, cost, mode):
    R = abs(entry - stop) * mult
    risk_px = abs(entry - stop)
    cur_stop = stop
    peak = 0.0
    for i, (o, h, l, c) in enumerate(bars):
        # 止损检查（跳空按开盘）
        hit = (l <= cur_stop) if sign > 0 else (h >= cur_stop)
        if hit:
            px = min(o, cur_stop) if sign > 0 else max(o, cur_stop)
            return sign * (px - entry) * mult - cost
        if mode == "E4" and sign * (c - entry) >= 2 * R:
            return 2 * R - cost
        unreal = sign * (c - entry) * mult
        peak = max(peak, unreal)
        if mode == "E1" and peak >= R:
            cur_stop = max(cur_stop, entry) if sign > 0 else min(cur_stop, entry)
        if mode == "E2" and peak >= R and unreal <= peak * 0.5:
            return unreal - cost
        if mode == "E3" and peak >= R and unreal <= peak * (2 / 3):
            return unreal - cost
        if mode == "E6" and peak >= 0.5 * R and unreal <= peak * 0.5:
            return unreal - cost
        if mode == "E7" and peak >= 0.5 * R and unreal <= peak * (2 / 3):
            return unreal - cost
        if mode == "E8" and peak >= 0.25 * R and unreal <= peak * 0.5:
            return unreal - cost
        if mode == "E9" and peak >= 0.5 * R:
            tr = c - sign * 1.5 * atr0
            cur_stop = max(cur_stop, tr) if sign > 0 else min(cur_stop, tr)
        if mode == "E5" and peak >= R:
            tr = c - sign * 2 * atr0
            cur_stop = max(cur_stop, tr) if sign > 0 else min(cur_stop, tr)
        if mode == "E10" and peak >= R:
            tr = c - sign * 2 * atr0
            cand = max(tr, entry) if sign > 0 else min(tr, entry)
            cur_stop = max(cur_stop, cand) if sign > 0 else min(cur_stop, cand)
        if i == len(bars) - 1:
            return unreal - cost
    return 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=250)
    ap.add_argument("--seed", type=int, default=777)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    modes = ["E0", "E5", "E10"]
    res = {m: [] for m in modes}
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        for t in rng.choice(np.arange(90, len(df) - HORIZON - 1), size=args.per_code, replace=False):
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0 or not (0.002 <= a / ref <= 0.012):
                continue
            if ref > ma20[t]:
                sign = 1
            elif ref < ma20[t]:
                sign = -1
            else:
                continue
            stop = ref - sign * min(1.5 * a, 0.02 * ref)
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
            for m in modes:
                res[m].append(sim(bars, sign, ref, stop, a, inst.multiplier, cost, m))
    print(f"{'模式':<4}{'n':>6}{'均盈亏':>9}{'胜率%':>7}{'t':>7}{'日期望':>9}")
    out = {}
    for m in modes:
        x = np.array(res[m])
        t_val = x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
        out[m] = {"n": len(x), "mean": round(float(x.mean()), 1), "win": round(float((x > 0).mean() * 100), 1), "t": round(float(t_val), 2)}
        print(f"{m:<4}{len(x):>6}{x.mean():>9.1f}{(x > 0).mean() * 100:>7.1f}{t_val:>7.2f}{'':>9}")
    (STATE_DIR / "study_exit2.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()