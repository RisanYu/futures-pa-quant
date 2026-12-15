"""突破捕获实验：不等趋势确认，收盘突破20根极值即入场，无目标+长持有，测能否吃到大行情。

BR1 纯突破；BR2 突破+当根放量(TR>1.5×ATR)；BR3 突破+波动率带上限放宽(<=3%)。
止损=突破位反向1×ATR；无固定目标；前向40根；base=无管理。
用法：python study_breakout.py --tf D1|15 [--per-code 300]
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

BUDGET = 602.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="D1")
    ap.add_argument("--per-code", type=int, default=300)
    ap.add_argument("--horizon", type=int, default=40)
    ap.add_argument("--seed", type=int, default=20261216)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    res = {k: [] for k in ("BR1", "BR2", "BR3", "BR4", "BR5")}
    days = set()
    for code in BY_CODE:
        df = store.load_candles(code, args.tf)
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        o = df["open"].to_numpy(float)
        ts = df["time"].to_numpy(float)
        tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
        tr = np.concatenate(([tr[0]], tr))
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - args.horizon - 1), size=min(args.per_code, len(df) - args.horizon - 91), replace=False)
        for t in idxs:
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0:
                continue
            days.add(datetime.fromtimestamp(ts[t]).strftime("%Y-%m-%d"))
            up, dn = ref > hi20[t], ref < lo20[t]
            if not (up or dn):
                continue
            sign = 1 if up else -1
            expand = tr[t] > 1.5 * a
            vol_ok = a / ref <= 0.03
            stop = (hi20[t] - 1.0 * a) if sign > 0 else (lo20[t] + 1.0 * a)
            if sign * (ref - stop) <= 0:
                continue
            bars = [(float(o[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + args.horizon)]
            base = replay(bars, sign, ref, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            mfe = max(sign * (h[i] - ref) for i in range(t + 1, t + 1 + args.horizon)) / ref
            for k, on in (("BR1", True), ("BR2", expand), ("BR3", vol_ok)):
                if on:
                    res[k].append((base[0], abs(ref - stop) * inst.multiplier, mfe >= 0.02))
            # BR4 宽止损突破：突破位反向2×ATR，减少扫损后行情才走
            stop4 = (hi20[t] - 2.0 * a) if sign > 0 else (lo20[t] + 2.0 * a)
            if sign * (ref - stop4) > 0:
                b4 = replay(bars, sign, ref, stop4, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                res["BR4"].append((b4[0], abs(ref - stop4) * inst.multiplier, mfe >= 0.02))
            # BR5 突破后回踩入场：近5根曾收盘突破，当根回踩突破位且收回其上/下
            lvl = hi20[t - 1] if sign > 0 else lo20[t - 1]
            recent = any((c[i] > hi20[i]) if sign > 0 else (c[i] < lo20[i]) for i in range(max(1, t - 5), t))
            retest = (l[t] <= lvl and c[t] > lvl) if sign > 0 else (h[t] >= lvl and c[t] < lvl)
            if recent and retest:
                stop5 = lvl - sign * 1.5 * a
                if sign * (ref - stop5) > 0:
                    b5 = replay(bars, sign, ref, stop5, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                    res["BR5"].append((b5[0], abs(ref - stop5) * inst.multiplier, mfe >= 0.02))
    nd = max(1, len(days))
    print(f"=== 突破捕获实验 {args.tf}（{nd} 采样日, 前向{args.horizon}根, 无目标）===")
    print(f"{'变体':<5}{'n':>6}{'均盈亏':>9}{'中位':>9}{'胜率%':>7}{'e':>7}{'信号/天':>8}{'大行情占比%':>12}{'日期望':>9}")
    out = {}
    for k, v in res.items():
        if not v:
            continue
        b = np.array([x[0] for x in v]); r = np.array([x[1] for x in v]); big = np.array([x[2] for x in v])
        e = b.mean() / r.mean() if r.mean() else 0
        spd = len(v) / nd
        daily = min(spd, BUDGET / r.mean()) * b.mean() if r.mean() else 0
        print(f"{k:<5}{len(v):>6}{b.mean():>9.1f}{np.median(b):>9.1f}{(b > 0).mean() * 100:>7.1f}{e:>7.2f}{spd:>8.2f}{big.mean() * 100:>12.1f}{daily:>9.1f}")
        out[k] = {"n": len(v), "mean": round(float(b.mean()), 1), "median": round(float(np.median(b)), 1),
                  "win": round(float((b > 0).mean() * 100), 1), "e": round(float(e), 3),
                  "sig_per_day": round(spd, 2), "big_move_pct": round(float(big.mean() * 100), 1),
                  "daily_ev": round(float(daily), 1)}
    (STATE_DIR / f"study_breakout_{args.tf}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()