"""再入场实验：尾巴源止损后趋势未坏+回踩MA20则再入场，检验能否吃到大行情中段。

顺序路径模拟（非独立采样）：初始入场=波动率带+MA20趋势；止损后进入等待回踩态；
回踩MA20且收回其上/下且趋势未反→再入场；趋势反转→回到空仓；40根时间止损离场。
输出：笔数/均盈亏/e/胜率/大行情在场率/净盈亏/最大连亏。
用法：python study_reentry.py [--tf D1]
"""
from __future__ import annotations

import argparse
import json

import numpy as np

from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR, VOL_BAND_HIGH, VOL_BAND_LOW


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="D1")
    args = ap.parse_args()
    all_pnl, all_risk, big_in, big_tot, consec, maxcon = [], [], 0, 0, 0, 0
    for code in BY_CODE:
        df = store.load_candles(code, args.tf)
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        o = df["open"].to_numpy(float)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        # 大行情bar标记：未来20根顺向极值≥2%（双向取最大）
        n = len(c)
        big = np.zeros(n, bool)
        for t in range(n - 21):
            up = (h[t + 1:t + 21].max() / c[t] - 1) >= 0.02
            dn = (1 - l[t + 1:t + 21].min() / c[t]) >= 0.02
            big[t] = up or dn
        state, sign, entry, stop, opened = "flat", 0, 0.0, 0.0, 0
        for t in range(90, n):
            a = atr[t]
            band = a > 0 and VOL_BAND_LOW <= a / c[t] <= VOL_BAND_HIGH
            trend = 1 if c[t] > ma20[t] else -1 if c[t] < ma20[t] else 0
            in_pos = state == "in"
            if big[t]:
                big_tot += 1
                if in_pos:
                    big_in += 1
            if in_pos:
                hit = (l[t] <= stop) if sign > 0 else (h[t] >= stop)
                if hit:
                    pnl = sign * (stop - entry) * inst.multiplier - cost
                    all_pnl.append(pnl); all_risk.append(abs(entry - stop) * inst.multiplier)
                    consec = consec + 1 if pnl < 0 else 0
                    maxcon = max(maxcon, consec)
                    state = "wait" if trend == sign else "flat"
                elif t - opened >= 40:
                    pnl = sign * (c[t] - entry) * inst.multiplier - cost
                    all_pnl.append(pnl); all_risk.append(abs(entry - stop) * inst.multiplier)
                    consec = consec + 1 if pnl < 0 else 0
                    maxcon = max(maxcon, consec)
                    state = "flat"
            elif state == "wait":
                if trend != sign:
                    state = "flat"
                elif band and ((l[t] <= ma20[t] and c[t] > ma20[t]) if sign > 0 else (h[t] >= ma20[t] and c[t] < ma20[t])):
                    entry, opened = c[t], t
                    stop = entry - sign * min(1.5 * a, 0.02 * entry)
                    state = "in"
            else:
                if band and trend != 0:
                    sign = trend
                    entry, opened = c[t], t
                    stop = entry - sign * min(1.5 * a, 0.02 * entry)
                    state = "in"
    p = np.array(all_pnl); r = np.array(all_risk)
    e = p.mean() / r.mean() if len(p) and r.mean() else 0
    out = {"trades": len(p), "mean": round(float(p.mean()), 1) if len(p) else 0,
           "median": round(float(np.median(p)), 1) if len(p) else 0,
           "win": round(float((p > 0).mean() * 100), 1) if len(p) else 0,
           "e": round(float(e), 3), "net": round(float(p.sum()), 1),
           "big_capture": round(big_in / big_tot * 100, 1) if big_tot else 0,
           "max_consec_loss": maxcon}
    print(f"=== 再入场实验 {args.tf} ===")
    print(json.dumps(out, ensure_ascii=False))
    (STATE_DIR / f"study_reentry_{args.tf}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()