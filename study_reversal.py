"""顶底反弹的形态胜率研究（离线，只读复权日线）：触底反弹后是继续突破还是续跌？触顶回落后续涨还是续跌？

事件定义（日线）：
  触底反弹：前20日从高点回落≥2.5ATR 且 收盘<MA20（下跌趋势），当日阳线且收在当日上40%且涨幅≥0.5ATR。
  触顶回落：前20日从低点上涨≥2.5ATR 且 收盘>MA20（上涨趋势），当日阴线且收在当日下40%且跌幅≥0.5ATR。
特征：深度(≥4ATR)、放量(量≥1.3×5日均量)、逆大周期(MA60方向相反)。
结果：未来10日/20日收益、是否续创新低/新高、继续突破概率。
另测：尾巴信号遇到"2日内反向强反弹事件"时，后续40日期望是否显著变差（决定加不加否决旗标）。
用法：python study_reversal.py
"""
from __future__ import annotations

import json

import numpy as np

from study_capacity import replay
from workflow import store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR


def main() -> None:
    bottom_events, top_events, tail_after_bottom, tail_all = [], [], [], []
    last_strong_bottom: dict = {}
    last_strong_top: dict = {}
    for code in BY_CODE:
        df = store.load_candles(code, "D1")
        if df is None or len(df) < 200:
            continue
        c = df["close"].to_numpy(float)
        o = df["open"].to_numpy(float)
        h = df["high"].to_numpy(float)
        l = df["low"].to_numpy(float)
        v = df["volume"].to_numpy(float) if "volume" in df else df["tick_volume"].to_numpy(float)
        n = len(c)
        tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
        atr = np.full(n, np.nan)
        atr[1:] = tr
        for i in range(1, n):
            atr[i] = np.nanmean(atr[max(1, i - 13):i + 1]) if i >= 1 else np.nan
        ma20 = np.full(n, np.nan)
        ma60 = np.full(n, np.nan)
        for i in range(19, n):
            ma20[i] = c[i - 19:i + 1].mean()
        for i in range(59, n):
            ma60[i] = c[i - 59:i + 1].mean()
        for i in range(70, n - 21):
            a = atr[i]
            if not np.isfinite(a) or a <= 0:
                continue
            rng = h[i] - l[i] + 1e-9
            clv = (c[i] - l[i]) / rng
            r20h = h[max(0, i - 20):i].max()
            r20l = l[max(0, i - 20):i].min()
            v5 = v[max(0, i - 5):i].mean() + 1e-9
            f10 = (c[i + 10] / c[i] - 1) * 100
            f20 = (c[i + 20] / c[i] - 1) * 100
            new_low = l[i + 1:i + 11].min() < l[i]
            new_high = h[i + 1:i + 11].max() > h[i]
            # 触底反弹
            drop = (r20h - l[i - 1]) / a
            if drop >= 2.5 and c[i - 1] < ma20[i - 1] and c[i] > o[i] and clv >= 0.6 and (c[i] - c[i - 1]) >= 0.5 * a:
                bottom_events.append({
                    "code": code, "deep": drop >= 4.0, "vol": v[i] >= 1.3 * v5,
                    "against_ma60": c[i] < ma60[i], "f10": f10, "f20": f20,
                    "cont_up": bool(f10 > 0 and not new_low), "new_low": bool(new_low),
                })
                if drop >= 4.0 and v[i] >= 1.3 * v5:
                    last_strong_bottom[code] = i
            # 触顶回落
            rally = (h[i - 1] - r20l) / a
            if rally >= 2.5 and c[i - 1] > ma20[i - 1] and c[i] < o[i] and (1 - clv) >= 0.6 and (c[i - 1] - c[i]) >= 0.5 * a:
                top_events.append({
                    "code": code, "deep": rally >= 4.0, "vol": v[i] >= 1.3 * v5,
                    "against_ma60": c[i] > ma60[i], "f10": f10, "f20": f20,
                    "cont_down": bool(f10 < 0 and not new_high), "new_high": bool(new_high),
                })
                if rally >= 4.0 and v[i] >= 1.3 * v5:
                    last_strong_top[code] = i
            # 尾巴信号与反向反弹事件交互
            if c[i] > ma20[i]:
                direction = 1
            elif c[i] < ma20[i]:
                direction = -1
            else:
                direction = 0
            if direction and 0.002 <= a / c[i] <= 0.012:
                bars = [(float(o[j]), float(h[j]), float(l[j]), float(c[j])) for j in range(i + 1, min(i + 41, n))]
                if len(bars) < 40:
                    continue
                inst = BY_CODE[code]
                cost = 2 * (inst.fee_per_lot + inst.price_tick * inst.multiplier)
                stop = c[i] - direction * min(1.5 * a, 0.02 * c[i])
                p, _, _ = replay(bars, direction, c[i], stop, None, inst.multiplier, cost, False, inst.price_tick, time_bars=0)
                # 近2日是否出现反向强反弹事件（对空头是触底反弹；对多头是触顶回落）
                recent_bottom = (i - last_strong_bottom.get(code, -99)) <= 2
                recent_top = (i - last_strong_top.get(code, -99)) <= 2
                if direction < 0 and recent_bottom:
                    tail_after_bottom.append(p)
                elif direction > 0 and recent_top:
                    tail_after_bottom.append(p)
                else:
                    tail_all.append(p)

    def summ(evs, up_key):
        if not evs:
            return {}
        f10 = np.array([e["f10"] for e in evs])
        cont = np.mean([e[up_key] for e in evs]) * 100
        return {"n": len(evs), "继续突破%": round(float(cont), 1),
                "10日均%": round(float(f10.mean()), 2), "创新高低%": round(float(np.mean([e["new_low" if up_key == "cont_up" else "new_high"] for e in evs])) * 100, 1)}

    out = {
        "bottom_all": summ(bottom_events, "cont_up"),
        "bottom_deep_vol": summ([e for e in bottom_events if e["deep"] and e["vol"]], "cont_up"),
        "bottom_deep_weakvol": summ([e for e in bottom_events if e["deep"] and not e["vol"]], "cont_up"),
        "bottom_counter_ma60": summ([e for e in bottom_events if e["against_ma60"]], "cont_up"),
        "bottom_with_ma60": summ([e for e in bottom_events if not e["against_ma60"]], "cont_up"),
        "top_all": summ(top_events, "cont_down"),
        "top_deep_vol": summ([e for e in top_events if e["deep"] and e["vol"]], "cont_down"),
        "top_deep_weakvol": summ([e for e in top_events if e["deep"] and not e["vol"]], "cont_down"),
        "tail_after_reversal_n": len(tail_after_bottom),
        "tail_after_reversal_mean": round(float(np.mean(tail_after_bottom)), 1) if tail_after_bottom else None,
        "tail_normal_n": len(tail_all),
        "tail_normal_mean": round(float(np.mean(tail_all)), 1) if tail_all else None,
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    (STATE_DIR / "study_reversal.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()