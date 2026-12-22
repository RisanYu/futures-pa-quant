"""11400 本金多品种并行组合回测（复权日线，含摩擦/止损/40天时间止损/3天冷却/保本线棘轮）。

回答"能不能更快"：单笔凯利=1手；不同品种信号不完全相关时，同时持 K 笔的几何增长是否更高。
用法：python portfolio_study.py
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np

from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

HORIZON = 40
CAPITAL = 11400.0
FLOOR_RATIO = 0.70


def signals(df):
    c = df["close"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    n = len(c)
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    atr = np.zeros(n)
    run = 0.0
    for i in range(n):
        if i >= 1:
            run += tr[i - 1]
            if i >= 15:
                run -= tr[i - 15]
            atr[i] = run / min(i, 14)
    ma = np.array([c[max(0, i - 19):i + 1].mean() if i >= 19 else np.nan for i in range(n)])
    dirs = np.zeros(n, int)
    stops = np.zeros(n)
    for i in range(20, n):
        if not np.isfinite(ma[i]) or atr[i] <= 0:
            continue
        if not (0.002 <= atr[i] / c[i] <= 0.012):
            continue
        if c[i] > ma[i]:
            dirs[i] = 1
        elif c[i] < ma[i]:
            dirs[i] = -1
        if dirs[i]:
            stops[i] = c[i] - dirs[i] * min(1.5 * atr[i], 0.02 * c[i])
    return dirs, stops


def run(K: int) -> dict:
    data = {}
    dates = set()
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        dirs, stops = signals(df)
        data[code] = {
            "t": df["time"].to_numpy(np.int64), "o": df["open"].to_numpy(float), "h": df["high"].to_numpy(float),
            "l": df["low"].to_numpy(float), "c": df["close"].to_numpy(float), "d": dirs, "s": stops,
            "cost": 2 * (BY_CODE[code].fee_per_lot + BY_CODE[code].price_tick * BY_CODE[code].multiplier),
            "mult": BY_CODE[code].multiplier, "idx": {int(x): i for i, x in enumerate(df["time"])},
        }
        dates.update(int(x) for x in df["time"])
    dates = sorted(dates)
    cash = CAPITAL
    positions = []  # dict(code, sign, entry, stop, open_i, lots)
    last_stop = {}
    peak_eq = CAPITAL
    floor_ratchet = CAPITAL * FLOOR_RATIO
    eq_daily = []
    closed = []
    for di, ts in enumerate(dates):
        # 当日各 code 的位置
        live = {}
        for code, d in data.items():
            i = d["idx"].get(ts)
            if i is not None:
                live[code] = i
        # 1) 止损/时间出场（用当日 bar）
        keep = []
        for p in positions:
            d = data[p["code"]]
            i = live.get(p["code"])
            if i is None:
                keep.append(p)
                continue
            hit = (d["l"][i] <= p["stop"]) if p["sign"] > 0 else (d["h"][i] >= p["stop"])
            if hit:
                px = min(d["o"][i], p["stop"]) if p["sign"] > 0 else max(d["o"][i], p["stop"])
                pnl = p["sign"] * (px - p["entry"]) * d["mult"] - d["cost"]
                cash += pnl
                closed.append(pnl)
                last_stop[p["code"]] = di
                continue
            if di - p["open_di"] >= HORIZON:
                pnl = p["sign"] * (d["c"][i] - p["entry"]) * d["mult"] - d["cost"]
                cash += pnl
                closed.append(pnl)
                continue
            keep.append(p)
        positions = keep
        # 2) 开新仓：昨日信号→今日开盘进
        if len(positions) < K:
            cands = []
            for code, d in data.items():
                i = live.get(code)
                if i is None or i == 0 or any(p["code"] == code for p in positions):
                    continue
                if di - last_stop.get(code, -99) < 3:
                    continue
                if d["d"][i - 1] == 0:
                    continue
                cands.append((code, i))
            for code, i in cands:
                if len(positions) >= K:
                    break
                d = data[code]
                sign = int(d["d"][i - 1])
                stop = float(d["s"][i - 1])
                entry = float(d["o"][i])
                if sign * (entry - stop) <= 0:
                    continue
                # 名义5倍墙
                notional = entry * d["mult"]
                equity_now = cash + sum(p["sign"] * (data[p["code"]]["c"][live.get(p["code"], 0)] - p["entry"]) * data[p["code"]]["mult"] for p in positions)
                if sum(abs(p["entry"] * data[p["code"]]["mult"]) for p in positions) + notional > 5 * equity_now:
                    continue
                positions.append({"code": code, "sign": sign, "entry": entry, "stop": stop, "open_di": di})
        # 3) 日终权益（含浮盈）
        eq = cash
        for p in positions:
            d = data[p["code"]]
            i = live.get(p["code"])
            if i is not None:
                eq += p["sign"] * (d["c"][i] - p["entry"]) * d["mult"]
        eq_daily.append(eq)
        peak_eq = max(peak_eq, eq)
        floor_ratchet = max(floor_ratchet, min(peak_eq, eq) * FLOOR_RATIO)
    eq = np.array(eq_daily)
    rets = np.diff(eq) / eq[:-1]
    years = len(dates) / 244
    final = eq[-1]
    cagr = (final / CAPITAL) ** (1 / years) - 1 if years > 0 and final > 0 else None
    monthly = (1 + cagr) ** (1 / 12) - 1 if cagr else None
    peak = np.maximum.accumulate(eq)
    mdd = float(((peak - eq) / peak).max()) if len(eq) else 0.0
    return {"K": K, "trades": len(closed), "win%": round(float(np.mean(np.array(closed) > 0) * 100), 1) if closed else None,
            "final": round(float(final), 0), "cagr%": round(cagr * 100, 1) if cagr is not None else None,
            "monthly_geo%": round(monthly * 100, 2) if monthly is not None else None, "maxDD%": round(mdd * 100, 1),
            "halted": bool(eq[-1] <= floor_ratchet)}


out = {f"K{K}": run(K) for K in (1, 2, 3)}
print(json.dumps(out, ensure_ascii=False, indent=1))
(STATE_DIR / "portfolio_study.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")