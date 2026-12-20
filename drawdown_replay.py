"""真实历史回撤回放：把各品种史上最痛的回撤/逼空段按部署口径穿过风控引擎。

不用合成数据：直接从日线找最大回撤峰谷区间，在窗口内按真实规则执行
（波动率带+MA20趋势入场、ATR×1.5止损、无目标、40天时间止损、缺口平隔夜、保本线棘轮），
记录权益最大回撤、是否触保本线、止损触发位置与平仓笔数。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd

from workflow.broker import Instrument, PaperBroker
from workflow.risk import BY_CODE, floor_equity
from workflow.settings import DATA_DIR, PRINCIPAL, PRINCIPAL_FLOOR, SIM_FLOOR_PCT, UNIVERSE


def worst_episode(df: pd.DataFrame, window: int = 60):
    """滚动 window 日最差回撤峰谷：压力窗匹配策略持仓horizon（40天时间止损），不用全历史峰谷。"""
    close = df["close"]
    runmax = close.rolling(window, min_periods=1).max()
    dd = close / runmax - 1
    trough = int(dd.idxmin())
    lo = max(0, trough - window)
    peak = int(close.loc[lo:trough].idxmax())
    return peak, trough, float(dd.min())


def replay(code: str, direction: str, start: int, end: int, tol: float | None = None) -> dict:
    """在压力窗口内按部署口径执行：波动率带+MA20趋势入场、ATR×1.5止损、无目标、40天时间止损、
    缺口品种平隔夜、保本线棘轮(本金×70%只升不降)。direction 仅保留签名兼容，方向由规则决定。"""
    df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet")
    seg = df.iloc[start : end + 1]
    inst = BY_CODE[code]
    b = PaperBroker(Path(tempfile.mkdtemp()) / "a.json", {code: Instrument(inst.multiplier, inst.margin_rate, inst.fee_per_lot, inst.price_tick)}, initial_cash=5000)
    from workflow import ablation
    from workflow.risk import gap_unsafe, gap_overnight_allowed, position_limits

    entry0 = float(seg["close"].iloc[0])
    intraday_only = gap_unsafe(code, entry0, 5000.0) and not gap_overnight_allowed(code, entry0, 5000.0, 1)
    peak_eq = 5000.0
    max_dd = 0.0
    floor_ratchet = PRINCIPAL * (1 - (SIM_FLOOR_PCT if tol is None else tol))
    principal = 5000.0
    breached = False
    closes = 0
    stop_bar = None
    opened_bar = None
    cur_day = None
    prev_close = entry0
    last_lots = 0
    trade_pnls: list[float] = []
    last_stop_i = -10 ** 9
    from workflow.settings import STOP_COOLDOWN_DAYS
    for i, r in enumerate(seg.itertuples()):
        day = str(r.time)[:10] if isinstance(r.time, str) else __import__("datetime").datetime.fromtimestamp(int(r.time)).strftime("%Y-%m-%d")
        if cur_day is not None and day != cur_day:
            principal = b.equity({code: prev_close})
            floor_ratchet = max(floor_ratchet, principal * (1 - (SIM_FLOOR_PCT if tol is None else tol)))
        cur_day = day
        o, hi, lo, px = float(r.open), float(r.high), float(r.low), float(r.close)
        if intraday_only:
            # 日内代理：前一日收盘信号→当日开盘进→当日收盘平（含日内止损），不留隔夜
            sig = ablation.baseline_tail(code, df.iloc[: start + i])
            if sig.get("direction") and (i - last_stop_i) >= STOP_COOLDOWN_DAYS:
                sign = 1 if sig["direction"] == "long" else -1
                stop = sig.get("stop")
                limits = position_limits(b, code, o, stop, b.equity({code: o}), {code: o},
                                         floor=floor_ratchet, principal=principal)
                if limits["max_lots"] >= 1:
                    b.order(code, sign * limits["max_lots"], o, stop, None, "回放日内开")
                    last_lots = limits["max_lots"]
                    fills = b.on_bar(code, o, hi, lo, px, str(r.time))
                    if fills:
                        if stop_bar is None:
                            stop_bar = i
                        last_stop_i = i
                        trade_pnls += [f.get("pnl", 0) - f.get("fee", 0) for f in fills]
                    else:
                        r0 = b.order(code, 0, px, reason="回放日内平")
                        trade_pnls += [f.get("pnl", 0) - f.get("fee", 0) for f in r0.get("fills", [])]
                    closes += 1
        elif b.position(code) is None:
            sig = ablation.baseline_tail(code, df.iloc[: start + i + 1])
            if sig.get("direction") and (i - last_stop_i) >= STOP_COOLDOWN_DAYS:
                sign = 1 if sig["direction"] == "long" else -1
                stop = sig.get("stop")
                limits = position_limits(b, code, px, stop, b.equity({code: px}), {code: px},
                                         floor=floor_ratchet, principal=principal)
                if limits["max_lots"] >= 1:
                    b.order(code, sign * limits["max_lots"], px, stop, None, "回放tail")
                    opened_bar = i
                    last_lots = limits["max_lots"]
        else:
            fills = b.on_bar(code, o, hi, lo, px, str(r.time))
            if fills:
                if stop_bar is None:
                    stop_bar = i
                last_stop_i = i
                trade_pnls += [f.get("pnl", 0) - f.get("fee", 0) for f in fills]
                closes += 1
                opened_bar = None
            elif opened_bar is not None and i - opened_bar >= 40:
                r0 = b.order(code, 0, px, reason="回放40天时间止损")
                trade_pnls += [f.get("pnl", 0) - f.get("fee", 0) for f in r0.get("fills", [])]
                closes += 1
                opened_bar = None
        prev_close = px
        eq = b.equity({code: px})
        peak_eq = max(peak_eq, eq)
        max_dd = max(max_dd, (peak_eq - eq) / peak_eq)
        if eq <= floor_ratchet:
            breached = True
            break
    if b.position(code) is not None:
        r0 = b.order(code, 0, prev_close, reason="回放结束平")
        trade_pnls += [f.get("pnl", 0) - f.get("fee", 0) for f in r0.get("fills", [])]
        closes += 1
    return {
        "code": code, "direction": direction,
        "bars": len(seg), "max_dd_pct": round(max_dd * 100, 2),
        "floor_breached": breached, "stop_bar": stop_bar, "closes": closes,
        "trade_pnls": [round(p, 1) for p in trade_pnls],
        "end_equity": round(b.equity({code: prev_close}), 1),
        "lots": last_lots,
    }


def main() -> dict:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--tolerance", type=float, default=None, help="保本线容忍比例（默认用 settings.SIM_FLOOR_PCT）")
    args = ap.parse_args()
    results = []
    for v in UNIVERSE:
        df = pd.read_parquet(DATA_DIR / f"{v.code}_D1.parquet")
        if len(df) < 60:
            continue
        peak, trough, dd = worst_episode(df)
        results.append(replay(v.code, "long", peak, min(trough + 5, len(df) - 1), args.tolerance))   # 多头骑最大回撤
        close = df["close"]
        runmin = close.rolling(60, min_periods=1).min()
        rr = close / runmin - 1
        surge = int(rr.idxmax())
        base = int(close.loc[max(0, surge - 60):surge].idxmin())
        results.append(replay(v.code, "short", base, min(surge + 5, len(df) - 1), args.tolerance))  # 空头骑最大逼空
    worst = max(results, key=lambda r: r["max_dd_pct"])
    breaches = [r for r in results if r["floor_breached"]]
    summary = {"回放段数": len(results), "最大权益回撤%": worst["max_dd_pct"], "触保本线段数": len(breaches), "worst": worst}
    print(pd.DataFrame(results).to_string(index=False))
    print("\n汇总:", summary)
    return summary


if __name__ == "__main__":
    main()