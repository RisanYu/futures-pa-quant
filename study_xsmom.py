"""横截面排名动量(xsmom) + 次日开盘成交口径 离线检验（复权日线）。

xsmom：月末按过去 L 日收益排名，多前3空后3（各1手等权），持有下月，换仓计双边摩擦。
next-open：同一尾巴信号，收盘价成交 vs 次日开盘成交的期望差（CTP课程强调防偷价）。
用法：python study_xsmom.py
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from study_capacity import replay
from study_intraday import series
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR


def load_panel():
    closes = {}
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        idx = pd.to_datetime(df["time"].astype("int64"), unit="s").dt.normalize()
        s = pd.Series(df["close"].to_numpy(float), index=idx)
        closes[code] = s[~s.index.duplicated(keep="last")]
    panel = pd.DataFrame(closes).sort_index()
    return panel


def xsmom(panel: pd.DataFrame, lookback: int, k: int = 3, start: str = "2021-01-01") -> dict:
    p = panel.loc[start:].dropna(how="all")
    monthly = p.resample("ME").last().dropna()
    if len(monthly) < lookback // 20 + 3:
        return {}
    codes = list(p.columns)
    rets = []
    for i in range(1, len(monthly)):
        dt = monthly.index[i]
        # 信号日：上月末
        hist = monthly.iloc[: i + 1]
        if len(hist) < lookback // 20 + 2:
            continue
        mom = hist.iloc[-1] / hist.iloc[-1 - lookback // 20] - 1
        mom = mom.dropna()
        if len(mom) < 2 * k:
            continue
        nxt = monthly.iloc[i] if i < len(monthly) else None
        if i + 1 >= len(monthly):
            break
        h = monthly.iloc[i + 1] / monthly.iloc[i] - 1
        longs = mom.nlargest(k).index
        shorts = mom.nsmallest(k).index
        r = h[longs].mean() - h[shorts].mean()
        cost = 0.0
        for c in list(longs) + list(shorts):
            inst = BY_CODE[c]
            px = float(panel[c].dropna().iloc[-1])
            one_way = (inst.fee_per_lot + inst.price_tick * inst.multiplier) / (px * inst.multiplier)
            cost += one_way * 2  # 每腿按换仓双边半（卖出旧+买入新近似）计
        cost /= 2 * k
        rets.append(r - cost)
    r = np.array(rets)
    if len(r) < 6:
        return {}
    eq = np.cumprod(1 + r)
    years = len(r) / 12
    cagr = eq[-1] ** (1 / years) - 1 if years > 0 else 0
    dd = float(((np.maximum.accumulate(eq) - eq) / np.maximum.accumulate(eq)).max())
    sharpe = float(r.mean() / r.std(ddof=1) * np.sqrt(12)) if r.std(ddof=1) > 0 else 0
    return {"lookback": lookback, "months": len(r), "cagr%": round(float(cagr) * 100, 1), "sharpe": round(sharpe, 2),
            "maxDD%": round(dd * 100, 1), "win%": round(float((r > 0).mean() * 100), 1), "t": round(float(r.mean() / (r.std(ddof=1) / np.sqrt(len(r)))), 2)}


def next_open_check() -> dict:
    rng = np.random.default_rng(777)
    close_e, open_e = [], []
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c, h, l, ma20, ma60, hi20, lo20, atr = series(df)
        o = df["open"].to_numpy(float)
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
            stop = ref - sign * min(1.5 * a, 0.02 * ref)
            bars_c = [(float(o[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 41)]
            p1, _, _ = replay(bars_c, sign, ref, stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            close_e.append(p1)
            entry2 = float(o[t + 1])
            stop2 = entry2 - sign * min(1.5 * a, 0.02 * entry2)
            p2, _, _ = replay(bars_c, sign, entry2, stop2, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
            open_e.append(p2)
    a1, a2 = np.array(close_e), np.array(open_e)
    return {"n": len(a1), "close_entry_mean": round(float(a1.mean()), 1), "next_open_mean": round(float(a2.mean()), 1),
            "diff": round(float(a2.mean() - a1.mean()), 1)}


def main() -> None:
    panel = load_panel()
    out = {"xsmom": [xsmom(panel, lb) for lb in (20, 60, 120)], "next_open": next_open_check()}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_xsmom.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()