"""抬夏普实验（组合级日权益曲线）：源合并/并行K/逆波动选品/波动状态过滤/因子强度排序。

11400本金、1手/仓、次日开盘进、ATR1.5×止损(≤2%)、40日时间止损、3日冷却、含摩擦。
对比 V0 尾巴单源K1（改动前）→ V1 +因子 K1 → V2 +因子 K2 → V3 因子仅OOS通过 → V4 高波动日过滤 → V5 逆波动选品。
用法：python study_sharpe.py
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

import os
START = os.environ.get("QS_START", "2012-01-01")
END = os.environ.get("QS_END", "")
HORIZON = 40
CAPITAL = 11400.0
THR = 0.3


def load_all():
    data = {}
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 400:
            continue
        inst = BY_CODE[code]
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        fp = Path(f"outputs/factor_{code}.json")
        fpos = {}
        if fp.exists():
            j = json.loads(fp.read_text(encoding="utf-8"))
            fpos = dict(zip(j["time"], j["pos"]))
        try:
            mp = json.loads(Path(f"F:/量化交易/alpha_work/metrics_{code}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            mp = {}
        data[code] = {
            "df": df, "mult": inst.multiplier, "tick": inst.price_tick, "cost": cost,
            "fpos": fpos, "passed": bool(mp.get("passed")),
        }
    return data


def precompute(df):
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
    ma = pd.Series(c).rolling(20).mean().to_numpy()
    tail = np.zeros(n, int)
    for i in range(20, n):
        if np.isfinite(ma[i]) and atr[i] > 0 and 0.002 <= atr[i] / c[i] <= 0.012:
            if c[i] > ma[i]:
                tail[i] = 1
            elif c[i] < ma[i]:
                tail[i] = -1
    return atr, tail


def run_variant(data, pre, maxk, use_factor, factor_pass_only, vol_filter, inv_vol_pick):
    all_ts = sorted({int(t) for code in data for t in data[code]["df"]["time"]})
    idx_maps = {code: {int(t): i for i, t in enumerate(data[code]["df"]["time"])} for code in data}
    cash = CAPITAL
    pos = []  # {code, sign, entry, stop, open_di}
    last_stop = {}
    eq_curve = []
    trades = []
    # 滚动年化的截面平均 ATR%（波动过滤用）
    atr_hist = []
    for di, ts in enumerate(all_ts):
        live = {}
        for code in data:
            i = idx_maps[code].get(ts)
            if i is not None and i > 0:
                live[code] = i
        # 出场
        keep = []
        for p in pos:
            code = p["code"]
            i = live.get(code)
            if i is None:
                keep.append(p)
                continue
            df = data[code]["df"]
            h = float(df["high"].iloc[i]); l = float(df["low"].iloc[i]); o = float(df["open"].iloc[i]); c = float(df["close"].iloc[i])
            hit = (l <= p["stop"]) if p["sign"] > 0 else (h >= p["stop"])
            if hit:
                px = min(o, p["stop"]) if p["sign"] > 0 else max(o, p["stop"])
                pnl = p["sign"] * (px - p["entry"]) * data[code]["mult"] - data[code]["cost"]
                cash += pnl; trades.append(pnl); last_stop[code] = di
                continue
            if di - p["open_di"] >= HORIZON:
                pnl = p["sign"] * (c - p["entry"]) * data[code]["mult"] - data[code]["cost"]
                cash += pnl; trades.append(pnl)
                continue
            keep.append(p)
        pos = keep
        # 波动过滤：截面平均ATR%的20日分位
        avg_atr = np.mean([pre[c][0][live[c]] / float(data[c]["df"]["close"].iloc[live[c]]) for c in live]) if live else 0.006
        atr_hist.append(avg_atr)
        regime_ok = True
        if vol_filter is not None and len(atr_hist) > 60:
            thr = np.percentile(atr_hist[-60:], vol_filter)
            regime_ok = avg_atr <= thr
        # 开仓候选
        if len(pos) < maxk and regime_ok:
            cands = []
            for code, i in live.items():
                if any(p["code"] == code for p in pos) or di - last_stop.get(code, -99) < 3:
                    continue
                atr, tail = pre[code]
                a = atr[i - 1]
                if a <= 0:
                    continue
                cf = float(data[code]["df"]["close"].iloc[i - 1])
                tsign = int(tail[i - 1])
                tsig = int(data[code]["df"]["time"].iloc[i - 1])
                fpos = data[code]["fpos"].get(tsig)
                fsign = 0
                if use_factor and fpos is not None and abs(fpos) >= THR and (data[code]["passed"] or not factor_pass_only):
                    fsign = 1 if fpos > 0 else -1
                if tsign:
                    cands.append({"code": code, "sign": tsign, "score": 1.0 + (abs(fpos) if fpos else 0),
                                  "atrp": a / cf, "a": a, "src": "tail"})
                elif fsign:
                    cands.append({"code": code, "sign": fsign, "score": abs(fpos), "atrp": a / cf, "a": a, "src": "factor"})
            if inv_vol_pick:
                cands.sort(key=lambda x: x["atrp"])  # 低波动优先
            else:
                cands.sort(key=lambda x: -x["score"])
            for cd in cands:
                if len(pos) >= maxk:
                    break
                code = cd["code"]
                i = live[code]
                df = data[code]["df"]
                entry = float(df["open"].iloc[i])
                stop = entry - cd["sign"] * min(1.5 * cd["a"], 0.02 * entry)
                pos.append({"code": code, "sign": cd["sign"], "entry": entry, "stop": stop, "open_di": di})
                last_stop[code] = -99
        # 日终 MTM
        eq = cash
        for p in pos:
            code = p["code"]
            i = live.get(code)
            if i is not None:
                eq += p["sign"] * (float(data[code]["df"]["close"].iloc[i]) - p["entry"]) * data[code]["mult"]
        eq_curve.append(eq)
        # 冷却使用开仓日不重置
    eq = np.array(eq_curve)
    rets = np.diff(eq) / eq[:-1]
    years = len(eq) / 244
    cagr = eq[-1] / CAPITAL
    cagr = cagr ** (1 / years) - 1 if years > 0 and eq[-1] > 0 else None
    sharpe = rets.mean() / rets.std(ddof=1) * np.sqrt(244) if rets.std(ddof=1) > 0 else 0
    dd = float(((np.maximum.accumulate(eq) - eq) / np.maximum.accumulate(eq)).max())
    tr = np.array(trades) if trades else np.array([0.0])
    import math
    da = float(rets.mean()) * 100 if len(rets) else 0.0
    dg = (float(np.exp(np.log1p(rets).mean())) - 1) * 100 if len(rets) and (1 + rets).min() > 0 else None
    return {"trades": len(trades), "win%": round(float((tr > 0).mean() * 100), 1),
            "daily_arith%": round(da, 3), "daily_geo%": round(dg, 3) if dg is not None else None,
            "daily_sd%": round(float(rets.std(ddof=1)) * 100, 2) if len(rets) else 0.0, "final": round(float(eq[-1]), 0),
            "cagr%": round(cagr * 100, 1) if cagr is not None else None, "sharpe": round(float(sharpe), 2),
            "maxDD%": round(dd * 100, 1), "mean_trade": round(float(tr.mean()), 1)}


def main() -> None:
    raw = load_all()
    pre = {c: precompute(d["df"]) for c, d in raw.items()}
    start_ts = pd.Timestamp(START).timestamp()
    data = {}
    for c, d in raw.items():
        df = d["df"]
        mask = df["time"] >= start_ts
        if END:
            mask = mask & (df["time"] <= pd.Timestamp(END).timestamp())
        df = df[mask].reset_index(drop=True)
        d2 = dict(d); d2["df"] = df
        data[c] = d2
    pre = {c: precompute(d["df"]) for c, d in data.items()}
    out = {
        "V0_tail_only_K1": run_variant(data, pre, 1, False, True, None, False),
        "V1_tail+factor_K1": run_variant(data, pre, 1, True, False, None, False),
        "V2_tail+factor_K2": run_variant(data, pre, 2, True, False, None, False),
        "V3_K2_factor_passedonly": run_variant(data, pre, 2, True, True, None, False),
        "V4_K2_volfilter80": run_variant(data, pre, 2, True, False, 80, False),
        "V5_K2_invvol_pick": run_variant(data, pre, 2, True, False, None, True),
        "V6_tailK1_volfilter80": run_variant(data, pre, 1, False, True, 80, False),
        "V7_K2_passedonly_vf80": run_variant(data, pre, 2, True, True, 80, False),
        "V8_K2_vf70": run_variant(data, pre, 2, True, False, 70, False),
        "V9_K2_vf90": run_variant(data, pre, 2, True, False, 90, False),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_sharpe.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()