"""真实历史回撤回放：把各品种史上最痛的20日回撤/逼空段穿过风控引擎，看保本线/止损/强平是否按预期。

不用合成数据：直接从日线找最大回撤峰谷区间，临时账户持相反方向单 rides 该段，
记录权益最大回撤、是否触保本线、止损触发位置。回答"半个月碰不上真回撤"的压测缺口。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd

from workflow.broker import Instrument, PaperBroker
from workflow.risk import BY_CODE, floor_equity
from workflow.settings import DATA_DIR, UNIVERSE


def worst_episode(df: pd.DataFrame, window: int = 20):
    close = df["close"]
    runmax = close.cummax()
    dd = close / runmax - 1
    trough = int(dd.idxmin())
    peak = int(close.loc[:trough].idxmax())
    return peak, trough, float(dd.min())


def replay(code: str, direction: str, start: int, end: int) -> dict:
    df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet")
    seg = df.iloc[start : end + 1]
    inst = BY_CODE[code]
    b = PaperBroker(Path(tempfile.mkdtemp()) / "a.json", {code: Instrument(inst.multiplier, inst.margin_rate, inst.fee_per_lot, inst.price_tick)}, initial_cash=5000)
    entry = float(seg["close"].iloc[0])
    sign = 1 if direction == "long" else -1
    stop = entry * (1 - sign * 0.02)
    from workflow.risk import position_limits

    limits = position_limits(b, code, entry, stop, b.equity({code: entry}), {code: entry})
    lots = limits["max_lots"]
    if lots <= 0:
        return {"code": code, "direction": direction, "bars": len(seg), "max_dd_pct": 0.0,
                "floor_breached": False, "stop_bar": None, "end_equity": 5000.0, "lots": 0,
                "note": limits["reason"][:60]}
    b.order(code, sign * lots, entry, stop, entry * (1 + sign * 0.03), "回放")
    from workflow.risk import gap_unsafe

    intraday_only = gap_unsafe(code, entry, 5000.0)
    peak_eq = 5000.0
    max_dd = 0.0
    stop_bar = None
    cur_day = None
    prev_close = entry
    for i, r in enumerate(seg.itertuples()):
        day = str(r.time)[:10] if isinstance(r.time, str) else __import__("datetime").datetime.fromtimestamp(int(r.time)).strftime("%Y-%m-%d")
        if intraday_only and cur_day is not None and day != cur_day:
            b.order(code, 0, prev_close, reason="隔夜缺口保护平隔夜")
            b.order(code, sign * lots, float(r.open), float(r.open) * (1 - sign * 0.02), float(r.open) * (1 + sign * 0.03), "回放日内")
        cur_day = day
        fills = b.on_bar(code, float(r.open), float(r.high), float(r.low), float(r.close), str(r.time))
        if fills and stop_bar is None:
            stop_bar = i
        prev_close = float(r.close)
        eq = b.equity({code: float(r.close)})
        peak_eq = max(peak_eq, eq)
        max_dd = max(max_dd, (peak_eq - eq) / peak_eq)
        if b.position(code) is None and not intraday_only:
            break
    if intraday_only and b.position(code) is not None:
        b.order(code, 0, prev_close, reason="回放结束平")
    return {
        "code": code, "direction": direction,
        "bars": len(seg), "max_dd_pct": round(max_dd * 100, 2),
        "floor_breached": b.equity({code: float(seg['close'].iloc[-1])}) <= floor_equity(),
        "stop_bar": stop_bar, "end_equity": round(b.equity({code: float(seg["close"].iloc[-1])}), 1),
        "lots": lots,
    }


def main() -> dict:
    results = []
    for v in UNIVERSE:
        df = pd.read_parquet(DATA_DIR / f"{v.code}_D1.parquet")
        if len(df) < 60:
            continue
        peak, trough, dd = worst_episode(df)
        results.append(replay(v.code, "long", peak, min(trough + 5, len(df) - 1)))   # 多头骑最大回撤
        close = df["close"]
        runmin = close.cummin()
        rr = close / runmin - 1
        surge = int(rr.idxmax())
        base = int(close.loc[:surge].idxmin())
        results.append(replay(v.code, "short", base, min(surge + 5, len(df) - 1)))  # 空头骑最大逼空
    worst = max(results, key=lambda r: r["max_dd_pct"])
    breaches = [r for r in results if r["floor_breached"]]
    summary = {"回放段数": len(results), "最大权益回撤%": worst["max_dd_pct"], "触保本线段数": len(breaches), "worst": worst}
    print(pd.DataFrame(results).to_string(index=False))
    print("\n汇总:", summary)
    return summary


if __name__ == "__main__":
    main()