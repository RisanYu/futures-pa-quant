"""日线尾巴捕获实验：不设固定目标，宽移动止损让利润跑，40根前向。

检验"中位负/均值正"的结构下，离场设计能否把 e 抬起来。
T1/T2 宽trail3×ATR；T3/T4 trail1.5×ATR；T2/T4 加波动率带过滤。base=无管理(40根超时)。
用法：python study_tail.py [--per-code 200]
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
BUDGET = 602.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=200)
    ap.add_argument("--seed", type=int, default=777)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    res = {k: [] for k in ("T1", "T2", "T3", "T4")}
    days = set()
    sig_days_all = set()
    sig_days_vol = set()
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        ts = df["time"].to_numpy(float)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - HORIZON - 1), size=min(args.per_code, len(df) - HORIZON - 91), replace=False)
        for t in idxs:
            t = int(t)
            ref, a = c[t], atr[t]
            if a <= 0:
                continue
            days.add(datetime.fromtimestamp(ts[t]).strftime("%Y-%m-%d"))
            up, dn = ref > ma20[t], ref < ma20[t]
            if not (up or dn):
                continue
            sign = 1 if up else -1
            vol_ok = 0.002 <= a / ref <= 0.012
            day = datetime.fromtimestamp(ts[t]).strftime("%Y-%m-%d")
            sig_days_all.add(day)
            if vol_ok:
                sig_days_vol.add(day)
            stop = ref - sign * min(1.5 * a, 0.02 * ref)
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
            base = replay(bars, sign, ref, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            for k, tm, vb in (("T1", 3.0, False), ("T2", 3.0, True), ("T3", 1.5, False), ("T4", 1.5, True)):
                if vb and not vol_ok:
                    continue
                m = replay(bars, sign, ref, stop, None, inst.multiplier, cost, True, inst.price_tick, time_bars=0, trail_mult=tm)
                res[k].append((base[0], m[0], abs(ref - stop) * inst.multiplier))
    nd = max(1, len(days))
    print(f"=== 日线尾巴捕获实验（{nd} 采样日, 前向{HORIZON}根, 无固定目标）===")
    print(f"{'变体':<4}{'n':>6}{'base均':>9}{'mgmt均':>9}{'mgmt中位':>10}{'胜率%':>7}{'e':>7}{'增益':>8}{'日期望':>9}")
    out = {}
    for k, v in res.items():
        if not v:
            continue
        b = np.array([x[0] for x in v]); m = np.array([x[1] for x in v]); r = np.array([x[2] for x in v])
        e = m.mean() / r.mean() if r.mean() else 0
        spd = (len(sig_days_vol) if k in ("T2", "T4") else len(sig_days_all)) / nd
        daily = min(spd, BUDGET / r.mean()) * m.mean() if r.mean() else 0
        print(f"{k:<4}{len(v):>6}{b.mean():>9.1f}{m.mean():>9.1f}{np.median(m):>10.1f}{(m > 0).mean() * 100:>7.1f}{e:>7.2f}{(m - b).mean():>8.1f}{daily:>9.1f}")
        out[k] = {"n": len(v), "base_mean": round(float(b.mean()), 1), "mgmt_mean": round(float(m.mean()), 1),
                  "mgmt_median": round(float(np.median(m)), 1), "win": round(float((m > 0).mean() * 100), 1),
                  "e": round(float(e), 3), "gain": round(float((m - b).mean()), 1), "daily_ev": round(float(daily), 1),
                  "base_sd": round(float(b.std(ddof=1)), 1),
                  "base_t": round(float(b.mean() / (b.std(ddof=1) / np.sqrt(len(b)))), 2) if b.std(ddof=1) > 0 else 0.0}
    (STATE_DIR / "study_tail.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()