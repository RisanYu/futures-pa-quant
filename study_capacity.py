"""容量与期望研究（只读）：B8 持仓管理配对A/B + 日均分布 + 权益/风险档容量与击穿概率。

输入为 practice 表里已有计划（entry/stop/target/scenario_ts），用其后真实K线逐根重放：
  baseline = 固定止损/止盈/超时；managed = 加时间止损+ATR移动止损（ATR只用当时已走过的K线，无 lookahead）。
输出：配对期望差、日均净利分布（含净≥500占比）、e×预算容量表、不同日风险档的击穿概率。
用法：python study_capacity.py [--horizon 16]
"""
from __future__ import annotations

import argparse
import json
import random
from datetime import datetime

import numpy as np

from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

FLOOR = 4900.0


def prefix_atr(h, l, c, n=14):
    if len(c) < n + 1:
        return None
    prev = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - prev), np.abs(l[1:] - prev)))
    v = float(tr[-n:].mean())
    return v if v > 0 else None


def replay(bars, sign, entry, stop, target, mult, cost, manage, tick, time_bars=8, trail_mult=1.5):
    h = np.array([b[1] for b in bars]); l = np.array([b[2] for b in bars]); c = np.array([b[3] for b in bars])
    risk0 = abs(entry - stop) * mult if stop else None
    cur_stop = stop
    for t in range(len(bars)):
        o, hi, lo, cl = bars[t]
        if cur_stop is not None and ((lo <= cur_stop) if sign > 0 else (hi >= cur_stop)):
            px = o if (o < cur_stop if sign > 0 else o > cur_stop) else cur_stop
            return sign * (px - entry) * mult - cost, "stop", t + 1
        if target is not None and ((hi >= target) if sign > 0 else (lo <= target)):
            px = o if (o > target if sign > 0 else o < target) else target
            return sign * (px - entry) * mult - cost, "target", t + 1
        if manage:
            unreal = sign * (cl - entry) * mult
            if time_bars and t + 1 >= time_bars and unreal <= 0:
                return unreal - cost, "time", t + 1
            if risk0 and unreal >= risk0:
                a = prefix_atr(h[:t + 1], l[:t + 1], c[:t + 1])
                if a:
                    trail = cl - sign * trail_mult * a
                    be = entry + sign * 2 * tick
                    cand = max(trail, be) if sign > 0 else min(trail, be)
                    if cur_stop is None or sign * (cand - cur_stop) > 0:
                        cur_stop = cand
    return sign * (c[-1] - entry) * mult - cost, "timeout", len(bars)


def practice_pairs(horizon):
    raw = store.query("SELECT * FROM practice WHERE direction IS NOT NULL AND entry IS NOT NULL AND stop IS NOT NULL ORDER BY id")
    dedup = {}
    for r in raw:
        dedup[(r["code"], r["scenario_ts"], r["kind"])] = r
    rows = list(dedup.values())
    pairs = []
    cache = {}
    for r in rows:
        inst = BY_CODE.get(r["code"])
        if inst is None:
            continue
        key = (r["code"], r["tf"])
        if key not in cache:
            cache[key] = store.load_candles(*key)
        df = cache[key]
        if df is None or df.empty:
            continue
        ahead = df[df["time"] > r["scenario_ts"]].head(horizon)
        if len(ahead) < 4:
            continue
        bars = [(float(x.open), float(x.high), float(x.low), float(x.close)) for x in ahead.itertuples()]
        sign = 1 if r["direction"] == "long" else -1
        cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
        b = replay(bars, sign, float(r["entry"]), float(r["stop"]), float(r["target"]) if r["target"] else None, inst.multiplier, cost, False, inst.price_tick)
        m = replay(bars, sign, float(r["entry"]), float(r["stop"]), float(r["target"]) if r["target"] else None, inst.multiplier, cost, True, inst.price_tick)
        pairs.append({"code": r["code"], "day": datetime.fromtimestamp(r["scenario_ts"]).strftime("%Y-%m-%d"),
                      "risk": abs(float(r["entry"]) - float(r["stop"])) * inst.multiplier,
                      "base": b[0], "mgmt": m[0], "base_kind": b[1], "mgmt_kind": m[1]})
    return pairs


def generate_pairs(n, horizon):
    """自生成历史15m盘中基线场景（免费无LLM）：信号与B8周期匹配，配对才有效。"""
    from workflow import ablation

    rng = random.Random(20261215)
    codes = list(BY_CODE)
    rng.shuffle(codes)
    pairs = []
    cache = {}
    rounds = 0
    while len(pairs) < n and rounds < 10:
        for code in codes:
            if len(pairs) >= n:
                break
            if code not in cache:
                cache[code] = store.load_candles(code, "15")
            df = cache[code]
            if df is None or len(df) < 120:
                continue
            t = rng.randint(90, len(df) - horizon - 1)
            hist = df.iloc[:t + 1]
            ref = float(df["close"].iloc[t])
            ma20 = float(hist["close"].rolling(20).mean().iloc[-1])
            # 研究B8需要"有仓可管"的信号流：用15m趋势方向，不加突破/rollout入场门
            direction = "long" if ref > ma20 else "short"
            h = hist["high"].to_numpy(float); l = hist["low"].to_numpy(float); c = hist["close"].to_numpy(float)
            a = prefix_atr(h, l, c)
            if not a:
                continue
            sign = 1 if direction == "long" else -1
            inst = BY_CODE[code]
            stop_dist = min(1.5 * a, 0.02 * ref)
            stop = ref - sign * stop_dist
            extreme = float(hist["high"].iloc[-20:].max()) if sign > 0 else float(hist["low"].iloc[-20:].min())
            target_dist = max(1.5 * stop_dist, abs(extreme - ref))
            target = ref + sign * target_dist
            ahead = df.iloc[t + 1:t + 1 + horizon]
            bars = [(float(x.open), float(x.high), float(x.low), float(x.close)) for x in ahead.itertuples()]
            cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
            base = replay(bars, sign, ref, stop, target, inst.multiplier, cost, False, inst.price_tick)
            mgmt = replay(bars, sign, ref, stop, target, inst.multiplier, cost, True, inst.price_tick)
            pairs.append({"code": code, "day": datetime.fromtimestamp(int(df["time"].iloc[t])).strftime("%Y-%m-%d"),
                          "risk": stop_dist * inst.multiplier,
                          "base": base[0], "mgmt": mgmt[0], "base_kind": base[1], "mgmt_kind": mgmt[1]})
        rounds += 1
    return pairs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizon", type=int, default=16)
    ap.add_argument("--generate", type=int, default=0, help="自生成N个历史15m基线场景做B8配对（免费无LLM）")
    args = ap.parse_args()
    pairs = generate_pairs(args.generate, args.horizon) if args.generate else practice_pairs(args.horizon)
    print(f"=== 容量研究：配对 {len(pairs)} 组 ===")
    if len(pairs) < 30:
        print(f"[WARN] 配对不足30（{len(pairs)}），B8 结论待夜间练习积累；以下容量表为解析式")
    if pairs:
        d = np.array([p["mgmt"] - p["base"] for p in pairs])
        mb = np.mean([p["base"] for p in pairs]); mm = np.mean([p["mgmt"] for p in pairs])
        print(f"baseline 均盈亏 {mb:.1f} / managed 均盈亏 {mm:.1f} / 配对差均值 {d.mean():.1f}（中位 {np.median(d):.1f}）")
        print(f"managed 胜率 {np.mean([p['mgmt'] > 0 for p in pairs]) * 100:.1f}% / 出场分布 "
              f"{ {k: sum(1 for p in pairs if p['mgmt_kind'] == k) for k in ('stop', 'target', 'time', 'timeout')} }")
        days = {}
        for p in pairs:
            days.setdefault(p["day"], []).append(p["mgmt"])
        dn = np.array([sum(v) for v in days.values()])
        print(f"日均净利 {dn.mean():.1f} / 中位 {np.median(dn):.1f} / 净≥500占比 {np.mean(dn >= 500) * 100:.1f}%（{len(dn)} 天）")
        e = mm / np.mean([p["risk"] for p in pairs]) if np.mean([p["risk"] for p in pairs]) else 0
    else:
        e = None
    print("--- 容量表：日均期望 = e × min(12%×权益, 权益-4900) − 摩擦(按3笔×30元) ---")
    for ee in ([e] if e is not None else []) + [0.35, 0.6, 1.0]:
        line = []
        for E in (5502, 10000, 15000, 20000):
            budget = min(0.12 * E, E - FLOOR)
            line.append(f"E{E}:{ee * budget - 90:.0f}")
        tag = "实测e" if ee == e else "假设e"
        print(f"{tag}={ee:.2f} -> " + " ".join(line))
    print("--- 击穿概率（蒙特卡洛，日风险档 f×权益，经验分布缺失时用 e=0.35/rr2/p45% 合成） ---")
    rng = random.Random(7)
    for f in (0.12, 0.20, 0.30):
        for E in (5502, 15000):
            ruin20 = ruin60 = 0
            for _ in range(2000):
                eq = E
                hit20 = hit60 = False
                for day in range(60):
                    n = 3
                    r = f * E / n
                    pnl = sum((2 * r if rng.random() < 0.45 else -r) - 30 for _ in range(n))
                    eq += pnl
                    if eq <= FLOOR:
                        hit60 = True
                        if day < 20:
                            hit20 = True
                        break
                ruin20 += hit20
                ruin60 += hit60
            print(f"f={f:.0%} E={E}: P(20天内击穿)={ruin20 / 2000:.1%} P(60天内)={ruin60 / 2000:.1%}")
    (STATE_DIR / "capacity_study.json").write_text(json.dumps({"pairs": len(pairs), "e": e}, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()