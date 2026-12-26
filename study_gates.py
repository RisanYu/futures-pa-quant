"""约束层 EV 贡献的双背景 Shapley 分解（离线、免费、只读）。

四层：V=波动率带 F=摩擦门槛(风险>=3×摩擦) G=缺口不安全仅日内 C=5000本金资金墙(可开>=1手的品种)。
对 16 个开关组合各跑同一批采样，value(S)=全采样平均盈亏(被滤掉记0)，
Shapley 值=该层在所有背景下的边际贡献加权平均，四层相加恰等于 full-base（可加性自检）。
用法：python study_gates.py [--per-code 200]
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np

from study_capacity import replay
from study_intraday import series
from workflow import store
from workflow.broker import Instrument, PaperBroker
from workflow.risk import BY_CODE, gap_unsafe, gap_overnight_allowed, position_limits
from workflow.settings import STATE_DIR

HORIZON = 40
LAYERS = ("V", "F", "G", "C")


def affordable_codes() -> set:
    ok = set()
    for code, inst in BY_CODE.items():
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 90:
            continue
        px = float(df["close"].iloc[-1])
        b = PaperBroker(Path(tempfile.mkdtemp()) / "a.json",
                        {code: Instrument(inst.multiplier, inst.margin_rate, inst.fee_per_lot, inst.price_tick)},
                        initial_cash=5000)
        lim = position_limits(b, code, px, px * 0.985, 5000.0, {code: px})
        if lim["max_lots"] >= 1:
            ok.add(code)
    return ok


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-code", type=int, default=200)
    ap.add_argument("--seed", type=int, default=777)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    afford = affordable_codes()
    samples = []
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
            up, dn = ref > ma20[t], ref < ma20[t]
            if not (up or dn):
                continue
            sign = 1 if up else -1
            stop = ref - sign * min(1.5 * a, 0.02 * ref)
            bars = [(float(df["open"].iloc[i]), float(h[i]), float(l[i]), float(c[i])) for i in range(t + 1, t + 1 + HORIZON)]
            samples.append({
                "code": code, "sign": sign, "ref": ref, "stop": stop, "bars": bars,
                "fwd_c": [float(c[i]) for i in range(t + 1, t + 1 + HORIZON)],
                "fwd_ma": [float(ma20[i]) for i in range(t + 1, t + 1 + HORIZON)],
                "fwd_atr": [float(atr[i]) for i in range(t + 1, t + 1 + HORIZON)],
                "vol_ok": 0.002 <= a / ref <= 0.012,
                "risk": abs(ref - stop) * inst.multiplier, "cost": cost,
                "mult": inst.multiplier, "tick": inst.price_tick,
                "gap": gap_unsafe(code, ref, 5000.0) and not gap_overnight_allowed(code, ref, 5000.0, 1), "afford": code in afford,
            })
    n = len(samples)
    values = {}
    for mask in range(16):
        on = {LAYERS[i] for i in range(4) if mask >> i & 1}
        tot = 0.0
        for s in samples:
            if "V" in on and not s["vol_ok"]:
                continue
            if "F" in on and s["risk"] < 3 * s["cost"]:
                continue
            if "C" in on and not s["afford"]:
                continue
            if "G" in on and s["gap"]:
                # 日内代理：趋势仍在则每日开盘再进、当日收盘平（含每日摩擦），不留隔夜
                pnl = 0.0
                for i, (o, hi, lo, cl) in enumerate(s["bars"]):
                    if not (s["fwd_c"][i] > s["fwd_ma"][i] if s["sign"] > 0 else s["fwd_c"][i] < s["fwd_ma"][i]):
                        continue
                    a = s["fwd_atr"][i]
                    if a <= 0:
                        continue
                    if "V" in on and not (0.002 <= a / cl <= 0.012):
                        continue
                    st = cl - s["sign"] * min(1.5 * a, 0.02 * cl)
                    p, _, _ = replay([(o, hi, lo, cl)], s["sign"], o, st, None, s["mult"], s["cost"], False, s["tick"], time_bars=0)
                    pnl += p
            else:
                pnl, _, _ = replay(s["bars"], s["sign"], s["ref"], s["stop"], None, s["mult"], s["cost"], False, s["tick"], time_bars=0)
            tot += pnl
        values[mask] = tot / n if n else 0.0
    shap = {}
    for i, name in enumerate(LAYERS):
        acc = 0.0
        for mask in range(16):
            if mask >> i & 1:
                continue
            s_size = bin(mask).count("1")
            w = math.factorial(s_size) * math.factorial(4 - s_size - 1) / math.factorial(4)
            acc += w * (values[mask | (1 << i)] - values[mask])
        shap[name] = round(acc, 2)
    labels = {"V": "波动率带", "F": "摩擦门槛", "G": "缺口仅日内", "C": "5000资金墙"}
    out = {
        "n": n, "affordable_codes": sorted(afford),
        "base_ev": round(values[0], 2), "full_ev": round(values[15], 2),
        "shapley": {labels[k]: v for k, v in shap.items()},
        "additivity_gap": round(values[15] - values[0] - sum(shap.values()), 4),
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    print(f"=== 约束层 Shapley 分解（{n} 采样, 40根前向）===")
    print(f"    全关 base 每采样EV {out['base_ev']} 元 → 全开 full {out['full_ev']} 元")
    for k, v in out["shapley"].items():
        print(f"    {k:8} 贡献 {v:+8.2f} 元/采样")
    print(f"    可加性残差 {out['additivity_gap']}（应≈0）")
    print(f"    5000可开品种: {', '.join(out['affordable_codes'])}")
    (STATE_DIR / "study_gates.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()