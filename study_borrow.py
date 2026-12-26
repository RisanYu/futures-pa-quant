"""借鉴外部思路的离线检验（只读历史，不影响交易）：
A. 成交量剖面价值区 VAL / POC / VAH（借鉴 mla-orderflow-lab 的 bt_1m 思路，用国内期货 15m/1m 自己算）
   - A1 价值区边缘回归：触及 VAL 收回做多 / 触及 VAH 收回做空
   - A2 价值区突破：收盘越过 VAH 做多 / 跌破 VAL 做空
B. 波动压缩→扩张突破（借鉴 QuantCore V13 的 M5 压缩扩张，映射到 15m）
   - B1 压缩后再突破  B0 无压缩过滤的突破（对照）
口径：信号 K 线收盘确认，下一根开盘进；止损=min(1.5×ATR14, 2%)，1.5R/2R 目标，最多 16 根(4h)；
成本=双边手续费+2跳滑点（同 study_intraday）。t 为逐笔 t 值，e=均值/标准差。
用法：python study_borrow.py
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime

import numpy as np

from study_capacity import replay
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 16


def nice_bin(price: float) -> float:
    t = max(price * 0.00025, 1e-9)
    e = math.floor(math.log10(t))
    m = t / 10 ** e
    step = 1 if m < 1.5 else 2 if m < 3.5 else 5 if m < 7.5 else 10
    return round(step * 10 ** e, 10)


def value_area(highs, lows, closes, vols, tick):
    """返回 (VAL, POC, VAH, 总成交量) 或 None。用典型价×成交量分箱，70% 价值区从 POC 向外扩张。"""
    if len(closes) < 4 or vols.sum() <= 0:
        return None
    px = (highs + lows + closes) / 3.0
    p0 = float(np.median(closes))
    bw = max(nice_bin(p0), tick * 2.0)
    idx = np.floor(px / bw).astype(int)
    hist = defaultdict(float)
    for i, v in zip(idx, vols):
        hist[int(i)] += float(v)
    total = sum(hist.values())
    if total <= 0:
        return None
    poc_i = max(hist, key=hist.get)
    acc = hist[poc_i]
    lo_i = hi_i = poc_i
    while acc < 0.70 * total:
        left = hist.get(lo_i - 1, 0.0)
        right = hist.get(hi_i + 1, 0.0)
        if left <= 0 and right <= 0:
            break
        if right >= left:
            hi_i += 1
            acc += right
        else:
            lo_i -= 1
            acc += left
    val = lo_i * bw
    vah = (hi_i + 1) * bw
    poc = (poc_i + 0.5) * bw
    return val, poc, vah, total


def plan_from_regime(mode: str) -> dict:
    return {"stop_atr": 1.5, "cap": 0.02, "rr": 1.5 if mode == "reversal" else 2.0, "horizon": HORIZON}


def stats(pnls, days):
    x = np.array(pnls, float)
    if len(x) < 2:
        return {"n": int(len(x))}
    sd = x.std(ddof=1)
    t = float(x.mean() / (sd / np.sqrt(len(x)))) if sd > 0 else 0.0
    by_day = defaultdict(float)
    for p, d in zip(x, days):
        by_day[d] += p
    good = sorted(by_day.items(), key=lambda kv: -kv[1])
    top3 = {d for d, _ in good[:3]}
    rest = [p for p, d in zip(x, days) if d not in top3]
    return {
        "n": int(len(x)), "mean": round(float(x.mean()), 1),
        "win%": round(float((x > 0).mean() * 100), 1),
        "t": round(t, 2), "e": round(float(x.mean() / sd), 3) if sd > 0 else 0.0,
        "days": len(by_day),
        "mean_ex_top3days": round(float(np.mean(rest)), 1) if rest else None,
    }


def bars_from(df, i, n):
    return [(float(df["open"].iat[j]), float(df["high"].iat[j]), float(df["low"].iat[j]), float(df["close"].iat[j]))
            for j in range(i, min(i + n, len(df)))]


def eval_vp(tf: str) -> dict:
    """A: 用前一自然日 tf K 线算价值区，在下一自然日 15m K 线上测试。"""
    out = {"reversal": {}, "breakout": {}}
    for mode in ("reversal", "breakout"):
        pnls, days = [], []
        for code in BY_CODE:
            d15 = store.load_candles(code, "15")
            dvp = store.load_candles(code, tf)
            if d15 is None or dvp is None or len(d15) < 100 or len(dvp) < 40:
                continue
            inst = BY_CODE[code]
            cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
            ts15 = d15["time"].to_numpy(float)
            dates = np.array([datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in ts15])
            # 按日聚合 tf K 线
            ts_vp = dvp["time"].to_numpy(float)
            d_vp = np.array([datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in ts_vp])
            h_vp, l_vp, c_vp, v_vp = (dvp[k].to_numpy(float) for k in ("high", "low", "close", "tick_volume"))
            levels = {}
            for d in np.unique(d_vp):
                m = d_vp == d
                va = value_area(h_vp[m], l_vp[m], c_vp[m], v_vp[m], inst.price_tick)
                if va:
                    levels[d] = va
            uniq = sorted(set(dates))
            h15, l15, c15 = d15["high"].to_numpy(float), d15["low"].to_numpy(float), d15["close"].to_numpy(float)
            tr = np.maximum(h15 - l15, np.maximum(abs(h15 - np.concatenate([[c15[0]], c15[:-1]])),
                                                   abs(l15 - np.concatenate([[c15[0]], c15[:-1]]))))
            atr = np.array([tr[max(0, i - 13):i + 1].mean() for i in range(len(c15))])
            p = plan_from_regime(mode)
            for di in range(len(uniq) - 1):
                prev_d, cur_d = uniq[di], uniq[di + 1]
                if prev_d not in levels:
                    continue
                val, poc, vah, _ = levels[prev_d]
                if vah - val <= 0:
                    continue
                used = set()
                for i in np.where(dates == cur_d)[0]:
                    i = int(i)
                    if i + 2 >= len(d15) or i < 20:
                        continue
                    a = atr[i]
                    if a <= 0:
                        continue
                    sign = 0
                    if mode == "reversal":
                        if ("L", cur_d) not in used and l15[i] <= val and c15[i] > val:
                            sign = 1; used.add(("L", cur_d))
                        elif ("S", cur_d) not in used and h15[i] >= vah and c15[i] < vah:
                            sign = -1; used.add(("S", cur_d))
                    else:
                        if ("L", cur_d) not in used and c15[i] > vah and c15[i - 1] <= vah:
                            sign = 1; used.add(("L", cur_d))
                        elif ("S", cur_d) not in used and c15[i] < val and c15[i - 1] >= val:
                            sign = -1; used.add(("S", cur_d))
                    if not sign:
                        continue
                    entry = float(d15["open"].iat[i + 1])
                    risk = min(p["stop_atr"] * a, p["cap"] * entry)
                    stop = entry - sign * risk
                    target = entry + sign * p["rr"] * risk
                    bars = bars_from(d15, i + 2, p["horizon"])
                    if len(bars) < 4:
                        continue
                    pnl, kind, _ = replay(bars, sign, entry, stop, target, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                    pnls.append(pnl); days.append(cur_d)
        out[mode] = stats(pnls, days)
    return out


def eval_compression() -> dict:
    """B: 6 根 15m 形成 W 区间；后 3 根幅度 <= 0.75×前 3 根幅度 → 压缩；下一根收盘突破区间 → 顺势。"""
    res = {"compressed": {"pnls": [], "days": []}, "all_breakout": {"pnls": [], "days": []}, "by_symbol": defaultdict(list)}
    for code in BY_CODE:
        df = store.load_candles(code, "15")
        if df is None or len(df) < 120:
            continue
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        h, l, c, o = (df[k].to_numpy(float) for k in ("high", "low", "close", "open"))
        ts = df["time"].to_numpy(float)
        days = [datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in ts]
        tr = np.maximum(h - l, np.maximum(abs(h - np.concatenate([[c[0]], c[:-1]])), abs(l - np.concatenate([[c[0]], c[:-1]]))))
        atr = np.array([tr[max(0, i - 13):i + 1].mean() for i in range(len(c))])
        for t in range(20, len(df) - 10):
            W_hi = h[t - 5:t + 1].max(); W_lo = l[t - 5:t + 1].min()
            W = W_hi - W_lo
            if W <= 0:
                continue
            prev3 = h[t - 5:t - 2].max() - l[t - 5:t - 2].min()
            last3 = h[t - 2:t + 1].max() - l[t - 2:t + 1].min()
            if last3 > 0.75 * prev3:
                continue
            if not (0.001 <= W / c[t] <= 0.03):
                continue
            b = t + 1
            body = c[b] - o[b]
            rng = h[b] - l[b]
            if rng <= 0 or atr[t] <= 0:
                continue
            sign = 0
            if c[b] > W_hi and body >= 0.5 * atr[t] and (c[b] - l[b]) >= 0.75 * rng:
                sign = 1
            elif c[b] < W_lo and body <= -0.5 * atr[t] and (h[b] - c[b]) >= 0.75 * rng:
                sign = -1
            if not sign:
                continue
            entry = float(o[t + 2])
            stop = entry - sign * W
            target = entry + sign * 2.0 * W
            bars = bars_from(df, t + 3, 6)   # 90 分钟
            if len(bars) < 3:
                continue
            pnl, kind, _ = replay(bars, sign, entry, stop, target, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            res["compressed"]["pnls"].append(pnl); res["compressed"]["days"].append(days[t])
            res["by_symbol"][code].append(pnl)
    return {
        "compressed": stats(res["compressed"]["pnls"], res["compressed"]["days"]),
        "by_symbol": {k: round(float(np.mean(v)), 1) for k, v in res["by_symbol"].items() if v},
    }


def eval_breakout_control() -> dict:
    """B0 对照：同样 6 根 W 区间 + 下一根强势收盘突破，但不要求压缩。"""
    pnls, days = [], []
    for code in BY_CODE:
        df = store.load_candles(code, "15")
        if df is None or len(df) < 120:
            continue
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        h, l, c, o = (df[k].to_numpy(float) for k in ("high", "low", "close", "open"))
        ts = df["time"].to_numpy(float)
        tr = np.maximum(h - l, np.maximum(abs(h - np.concatenate([[c[0]], c[:-1]])), abs(l - np.concatenate([[c[0]], c[:-1]]))))
        atr = np.array([tr[max(0, i - 13):i + 1].mean() for i in range(len(c))])
        for t in range(20, len(df) - 10):
            W_hi = h[t - 5:t + 1].max(); W_lo = l[t - 5:t + 1].min(); W = W_hi - W_lo
            if W <= 0 or not (0.001 <= W / c[t] <= 0.03) or atr[t] <= 0:
                continue
            b = t + 1
            body = c[b] - o[b]; rng = h[b] - l[b]
            if rng <= 0:
                continue
            sign = 0
            if c[b] > W_hi and body >= 0.5 * atr[t] and (c[b] - l[b]) >= 0.75 * rng:
                sign = 1
            elif c[b] < W_lo and body <= -0.5 * atr[t] and (h[b] - c[b]) >= 0.75 * rng:
                sign = -1
            if not sign:
                continue
            entry = float(o[t + 2]); stop = entry - sign * W; target = entry + sign * 2.0 * W
            bars = bars_from(df, t + 3, 6)
            if len(bars) < 3:
                continue
            pnl, _, _ = replay(bars, sign, entry, stop, target, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            pnls.append(pnl); days.append(datetime.fromtimestamp(ts[t]).strftime("%Y-%m-%d"))
    return stats(pnls, days)


def main() -> None:
    out = {
        "vp_15m": eval_vp("15"),
        "vp_1m": eval_vp("1"),
        "compression": eval_compression(),
        "breakout_control": eval_breakout_control(),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_borrow.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
