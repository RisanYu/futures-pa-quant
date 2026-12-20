"""再进场 churn 成本隔离：同一40根窗口内，首笔入场 vs 止损后再进场的期望对比。

只读离线数据。若后续笔期望显著低于首笔 → churn 是负贡献，应加冷却/限制再进场。
用法：python study_churn.py [--per-code 300]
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=300)
    ap.add_argument("--seed", type=int, default=777)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    first, later = [], []
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - HORIZON - 1), size=min(args.per_code, len(df) - HORIZON - 91), replace=False)
        for t in idxs:
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0 or not (0.002 <= a / ref <= 0.012):
                continue
            up, dn = ref > ma20[t], ref < ma20[t]
            if not (up or dn):
                continue
            sign = 1 if up else -1
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
            stop = ref - sign * min(1.5 * a, 0.02 * ref)
            # 首笔
            p0, k0, held0 = replay(bars, sign, ref, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            first.append(p0)
            # 止损后再进场：从止损后一根起，若趋势仍在则再进，最多3次
            if k0 == "stop" and held0 < len(bars):
                for attempt in range(3):
                    j = held0
                    if j >= len(bars):
                        break
                    ref2 = bars[j - 1][3]
                    ma_j = ma20[t + j] if t + j < len(ma20) else ma20[-1]
                    if not ((ref2 > ma_j) if sign > 0 else (ref2 < ma_j)):
                        break
                    stop2 = ref2 - sign * min(1.5 * a, 0.02 * ref2)
                    p1, k1, held1 = replay(bars[j:], sign, ref2, stop2, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                    later.append(p1)
                    if k1 != "stop":
                        break
                    held0 = j + held1
    f, l = np.array(first), np.array(later)
    out = {
        "first_n": len(f), "first_mean": round(float(f.mean()), 1), "first_win": round(float((f > 0).mean() * 100), 1),
        "later_n": len(l), "later_mean": round(float(l.mean()), 1) if len(l) else None,
        "later_win": round(float((l > 0).mean() * 100), 1) if len(l) else None,
        "churn_cost_per_signal": round(float(l.sum()) / len(f), 1) if len(f) else None,
    }
    print(json.dumps(out, ensure_ascii=False))
    (STATE_DIR / "study_churn.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()