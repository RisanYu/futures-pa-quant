"""胜率溯源：同一批尾巴信号，在不同止盈/止损/出场规则下的胜率、赔率、期望（复权数据）。

回答"为什么我们 30-40%、别人 70%+"：
A) 小止盈+大止损/不止损 → 胜率天然高（赔率低/尾部风险大）
B) 拉宽止损 → 少被扫但每笔风险大
C) 我们自己的漏损分解：多少笔被扫、多少笔曾到 +0.5R/+1R、费用把浮盈变亏多少
用法：python study_whywin.py
"""
from __future__ import annotations

import json

import numpy as np

from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40


def sim(bars, sign, entry, stop, target_R, mult, cost, stop_mult=None, entry_atr=None, no_stop=False):
    """target_R: 止盈R倍数(None=无目标)；no_stop: 不设止损。返回(pnl, kind, mfe_r, mae_r)。"""
    R = abs(entry - stop) * mult if stop is not None else entry_atr * 1.5 * mult
    peak = 0.0
    worst = 0.0
    for i, (o, h, l, c) in enumerate(bars):
        if not no_stop and stop is not None:
            hit = (l <= stop) if sign > 0 else (h >= stop)
            if hit:
                px = min(o, stop) if sign > 0 else max(o, stop)
                return sign * (px - entry) * mult - cost, "止损", peak / R, worst / R
        if target_R is not None:
            tgt = entry + sign * target_R * R / mult
            hit_t = (h >= tgt) if sign > 0 else (l <= tgt)
            if hit_t:
                px = max(o, tgt) if sign > 0 else min(o, tgt)
                return sign * (px - entry) * mult - cost, "止盈", max(peak, target_R * R) / R, worst / R
        unreal = sign * (c - entry) * mult
        peak = max(peak, unreal)
        worst = min(worst, unreal)
        if i == len(bars) - 1:
            return unreal - cost, "超时", peak / R, worst / R
    return 0.0, "?", 0, 0


def main() -> None:
    rng = np.random.default_rng(777)
    rows = []
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        for t in rng.choice(np.arange(90, len(df) - 42), size=250, replace=False):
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
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 41)]
            rows.append({"code": code, "sign": sign, "ref": ref, "a": a, "bars": bars, "cost": cost, "mult": inst.multiplier})
    n = len(rows)

    def stats(pnls):
        x = np.array(pnls)
        w = x[x > 0]
        lo = x[x <= 0]
        payoff = float(w.mean() / abs(lo.mean())) if len(w) and len(lo) else None
        sd = x.std(ddof=1)
        return {"win%": round(float((x > 0).mean() * 100), 1), "mean": round(float(x.mean()), 1),
                "payoff": round(payoff, 2) if payoff else None, "t": round(float(x.mean() / (sd / np.sqrt(len(x)))), 2)}

    out = {}
    # A) 不同止盈目标（止损固定 1.5ATR）
    for tr in (None, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0):
        pn = []
        for r in rows:
            stop = r["ref"] - r["sign"] * min(1.5 * r["a"], 0.02 * r["ref"])
            p, _, _, _ = sim(r["bars"], r["sign"], r["ref"], stop, tr, r["mult"], r["cost"])
            pn.append(p)
        out[f"A_tp_{tr}R"] = stats(pn)
    # B) 不同止损宽度（无目标）
    for sm in (1.0, 1.5, 2.0, 3.0):
        pn = []
        for r in rows:
            stop = r["ref"] - r["sign"] * min(sm * r["a"], 0.02 * r["ref"])
            p, _, _, _ = sim(r["bars"], r["sign"], r["ref"], stop, None, r["mult"], r["cost"])
            pn.append(p)
        out[f"B_stop_{sm}ATR"] = stats(pn)
    # B2) 不止损（只 40 天超时）
    pn = []
    for r in rows:
        p, _, _, _ = sim(r["bars"], r["sign"], r["ref"], None, None, r["mult"], r["cost"], no_stop=True, entry_atr=r["a"])
        pn.append(p)
    out["B_no_stop"] = stats(pn)
    # C) 漏损分解（基线 1.5ATR止损/无目标）
    kinds = {}
    mfe_hit = np.zeros(4)
    fee_flip = 0
    for r in rows:
        stop = r["ref"] - r["sign"] * min(1.5 * r["a"], 0.02 * r["ref"])
        p, kind, mfe, mae = sim(r["bars"], r["sign"], r["ref"], stop, None, r["mult"], r["cost"])
        kinds[kind] = kinds.get(kind, 0) + 1
        if mfe >= 0.5:
            mfe_hit[0] += 1
        if mfe >= 1.0:
            mfe_hit[1] += 1
        if mfe >= 2.0:
            mfe_hit[2] += 1
        if mfe >= 3.0:
            mfe_hit[3] += 1
        if p <= 0 and p + r["cost"] > 0:
            fee_flip += 1
    out["C_kinds"] = kinds
    out["C_mfe_ge_0.5R/1R/2R/3R%"] = [round(float(x / n * 100), 1) for x in mfe_hit]
    out["C_fee_flipped_pos_to_neg%"] = round(fee_flip / n * 100, 1)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_whywin.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()