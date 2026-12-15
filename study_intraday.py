"""15m 盘中基线离线实验：多变体信号 × 历史场景前向重放，排名期望/频率/B8增益。

变体（止损统一 ATR×1.5 且≤2%，目标默认≥1.5R且锚定20根极值）：
  A 突破+趋势            B 突破+趋势+rollout闸门   C 纯趋势
  D 趋势+日线同向        E 趋势+首小时时段过滤     F 回踩MA20+MA60趋势
  G 趋势+固定2R目标      H 趋势+波动率带过滤
每场景重放16根15m，含/不含B8（时间止损8根+ATR移动止损）配对。
用法：python study_intraday.py [--per-code 300]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np

from study_capacity import prefix_atr, replay
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 16
BUDGET = 602.0
TF = "15"
TB = 8


def series(df):
    c = df["close"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    ma20 = np.convolve(c, np.ones(20) / 20, mode="full")[:len(c)]
    ma60 = np.convolve(c, np.ones(60) / 60, mode="full")[:len(c)]
    hi20 = np.array([h[max(0, i - 20):i].max() if i else h[0] for i in range(len(c))])
    lo20 = np.array([l[max(0, i - 20):i].min() if i else l[0] for i in range(len(c))])
    atr = np.array([prefix_atr(h[:i + 1], l[:i + 1], c[:i + 1]) or 0 for i in range(len(c))])
    return c, h, l, ma20, ma60, hi20, lo20, atr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=300)
    ap.add_argument("--tf", default="15", help="K线周期：15 或 D1")
    ap.add_argument("--horizon", type=int, default=16, help="前向重放根数")
    ap.add_argument("--time-bars", type=int, default=8, help="B8时间止损根数（0=关）")
    args = ap.parse_args()
    global HORIZON, TF, TB
    HORIZON, TF, TB = args.horizon, args.tf, args.time_bars
    rng = np.random.default_rng(20261215)
    variants = {k: [] for k in "ABCDEFGH"}
    days_span = set()
    for code in BY_CODE:
        df = store.load_candles(code, TF)
        d1 = store.load_candles(code, "D1")
        if df is None or len(df) < 200 or d1 is None or len(d1) < 80:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        ts = df["time"].to_numpy(float)
        hours = np.array([datetime.fromtimestamp(t).hour for t in ts])
        d1c = d1["close"].to_numpy(float)
        d1ma = np.convolve(d1c, np.ones(20) / 20, mode="full")[:len(d1c)]
        d1ts = d1["time"].to_numpy(float)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        idxs = rng.choice(np.arange(90, len(df) - HORIZON - 1), size=min(args.per_code, len(df) - HORIZON - 91), replace=False)
        for t in idxs:
            t = int(t)
            ref = c[t]
            a = atr[t]
            if a <= 0:
                continue
            days_span.add(datetime.fromtimestamp(ts[t]).strftime("%Y-%m-%d"))
            up, dn = ref > ma20[t], ref < ma20[t]
            brk_up, brk_dn = ref > hi20[t], ref < lo20[t]
            j = int(np.searchsorted(d1ts, ts[t], side="right") - 1)
            d1up = j >= 0 and d1c[j] > d1ma[j]
            d1dn = j >= 0 and d1c[j] < d1ma[j]
            pull_up = t > 0 and l[t - 1] <= ma20[t - 1] and c[t - 1] > ma20[t - 1] and ref > ma60[t]
            pull_dn = t > 0 and h[t - 1] >= ma20[t - 1] and c[t - 1] < ma20[t - 1] and ref < ma60[t]
            vol_ok = 0.002 <= a / ref <= 0.012
            sig = {
                "A": (brk_up and up) or (brk_dn and dn),
                "C": up or dn,
                "D": (up and d1up) or (dn and d1dn),
                "E": (up or dn) and (TF != "15" or hours[t] in (9, 21)),
                "F": pull_up or pull_dn,
                "G": up or dn,
                "H": (up or dn) and vol_ok,
            }
            for k, on in sig.items():
                if not on:
                    continue
                sign = 1 if (up if k != "F" else pull_up) else -1
                stop_dist = min(1.5 * a, 0.02 * ref)
                stop = ref - sign * stop_dist
                if k == "G":
                    target = ref + sign * 2 * stop_dist
                else:
                    extreme = hi20[t] if sign > 0 else lo20[t]
                    target = ref + sign * max(1.5 * stop_dist, abs(extreme - ref))
                bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
                b = replay(bars, sign, ref, stop, target, inst.multiplier, cost, False, inst.price_tick, time_bars=TB)
                m = replay(bars, sign, ref, stop, target, inst.multiplier, cost, True, inst.price_tick, time_bars=TB)
                variants[k].append((b[0], m[0], stop_dist * inst.multiplier))
            if sig["A"]:
                from workflow.rollout import RolloutParams, rollout_symbol
                sign = 1 if up else -1
                stop_dist = min(1.5 * a, 0.02 * ref)
                stop = ref - sign * stop_dist
                extreme = hi20[t] if sign > 0 else lo20[t]
                target = ref + sign * max(1.5 * stop_dist, abs(extreme - ref))
                plan = rollout_symbol(code, "long" if sign > 0 else "short", ref, stop, target, None,
                                      RolloutParams(paths=200), df=df.iloc[:t + 1])
                if not plan.get("error") and plan.get("建议") != "放弃":
                    bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
                    b = replay(bars, sign, ref, stop, target, inst.multiplier, cost, False, inst.price_tick, time_bars=TB)
                    m = replay(bars, sign, ref, stop, target, inst.multiplier, cost, True, inst.price_tick, time_bars=TB)
                    variants["B"].append((b[0], m[0], stop_dist * inst.multiplier))
    nd = max(1, len(days_span))
    print(f"=== {TF} 基线实验（{nd} 个采样日, 前向{HORIZON}根, 时间止损{TB}根）===")
    print(f"{'变体':<4}{'n':>6}{'均盈亏':>9}{'中位':>8}{'胜率%':>7}{'e':>7}{'信号/天':>8}{'B8差':>8}{'日期望':>9}")
    out = {}
    for k in "ABCDEFGH":
        v = variants[k]
        if not v:
            print(f"{k:<4}{0:>6}  无信号")
            out[k] = {"n": 0}
            continue
        base = np.array([x[0] for x in v]); mg = np.array([x[1] for x in v]); risk = np.array([x[2] for x in v])
        e = base.mean() / risk.mean() if risk.mean() else 0
        spd = len(v) / nd
        trades_day = min(spd, BUDGET / risk.mean()) if risk.mean() else 0
        daily = trades_day * base.mean()
        print(f"{k:<4}{len(v):>6}{base.mean():>9.1f}{np.median(base):>8.1f}{(base > 0).mean() * 100:>7.1f}{e:>7.2f}{spd:>8.2f}{(mg - base).mean():>8.1f}{daily:>9.1f}")
        out[k] = {"n": len(v), "mean": round(float(base.mean()), 1), "median": round(float(np.median(base)), 1),
                  "win": round(float((base > 0).mean() * 100), 1), "e": round(float(e), 3),
                  "sig_per_day": round(spd, 2), "b8_diff": round(float((mg - base).mean()), 1),
                  "daily_ev": round(float(daily), 1)}
    (STATE_DIR / f"study_{TF}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    best = max((k for k in out if out[k].get("n", 0) >= 30), key=lambda k: out[k]["daily_ev"], default=None)
    print("最优变体:", best, out.get(best))


if __name__ == "__main__":
    main()