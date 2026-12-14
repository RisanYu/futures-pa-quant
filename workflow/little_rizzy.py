"""Little Rizzy 机械化：回调结构压力线突破 + 等幅投射目标 + 布林带确认。

规则（忠实于描述的可计算近似）：
  摆动点：5根分形高/低点。
  多头：最近一轮上涨 impulse 高点 H 之后出现回调，回调中两个递降低点连线=回调压力线（下降趋势线）；
        h = H 与该趋势线在 H 处的垂直距离；收盘上穿压力线入场；目标=入场+h；止损=回调最低点（ capped 2%）。
  空头镜像。布林带(20,2)：多头要求收盘>中轨，空头<中轨。
  持仓管理：逐bar止损优先，其次目标，超时60根按收盘出；双边手续费+1跳滑点。
输出：逐品种交易数/胜率/净收益/最大回撤 + 全样本与样本外(后30%)对照。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .risk import BY_CODE
from .settings import DATA_DIR, UNIVERSE


def swings(df: pd.DataFrame, k: int = 2):
    h, l = df["high"].values, df["low"].values
    hi, lo = [], []
    for i in range(k, len(df) - k):
        if h[i] == max(h[i - k:i + k + 1]):
            hi.append(i)
        if l[i] == min(l[i - k:i + k + 1]):
            lo.append(i)
    return hi, lo


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0):
    mid = close.rolling(n).mean()
    sd = close.rolling(n).std()
    return mid, mid + k * sd, mid - k * sd


def signals(df: pd.DataFrame):
    """返回 [(i, direction, entry_ref, stop, target)]，i 为信号bar索引。"""
    hi, lo = swings(df)
    close = df["close"].values
    mid, up, dn = bollinger(df["close"])
    out = []
    for i in range(25, len(df) - 1):
        # 多头：H=最近分形高，其后两个递降的分形高构成下降压力线
        Hs = [j for j in hi if j < i - 3]
        if len(Hs) >= 3:
            H = Hs[-3]
            p1, p2 = Hs[-2], Hs[-1]
            if df["high"].values[p2] < df["high"].values[p1] and p2 > H:
                slope = (df["high"].values[p2] - df["high"].values[p1]) / (p2 - p1)
                line = lambda t: df["high"].values[p1] + slope * (t - p1)
                h = df["high"].values[H] - line(H)
                if h > 0 and close[i] > line(i) and close[i - 1] <= line(i - 1) and close[i] > mid.iloc[i]:
                    stop = min(df["low"].values[H:i + 1])
                    out.append((i, "long", close[i], stop, close[i] + h))
        Ls = [j for j in lo if j < i - 3]
        if len(Ls) >= 3:
            L = Ls[-3]
            p1, p2 = Ls[-2], Ls[-1]
            if df["low"].values[p2] > df["low"].values[p1] and p2 > L:
                slope = (df["low"].values[p2] - df["low"].values[p1]) / (p2 - p1)
                line = lambda t: df["low"].values[p1] + slope * (t - p1)
                h = line(L) - df["low"].values[L]
                if h > 0 and close[i] < line(i) and close[i - 1] >= line(i - 1) and close[i] < mid.iloc[i]:
                    stop = max(df["high"].values[L:i + 1])
                    out.append((i, "short", close[i], stop, close[i] - h))
    return out


def backtest(code: str, df: pd.DataFrame) -> dict:
    inst = BY_CODE.get(code)
    mult = inst.multiplier if inst else 10
    tick = inst.price_tick if inst else 1
    fee = inst.fee_per_lot if inst else 1.5
    cost = 2 * (fee + tick * mult)
    sigs = signals(df)
    o, h, l, c = (df[x].values for x in ("open", "high", "low", "close"))
    trades = []
    for i, d, ref, stop, target in sigs:
        entry_i = i + 1
        if entry_i >= len(df):
            continue
        sign = 1 if d == "long" else -1
        entry = o[entry_i] + sign * tick
        # 止损距离 capped 2%
        stop = entry * (1 - sign * 0.02) if abs(entry - stop) > entry * 0.02 else stop
        exit_px, kind, held = None, "timeout", 0
        for j in range(entry_i, min(entry_i + 60, len(df))):
            held = j - entry_i + 1
            if (l[j] <= stop) if sign > 0 else (h[j] >= stop):
                exit_px = (o[j] if (o[j] < stop if sign > 0 else o[j] > stop) else stop) - sign * tick
                kind = "stop"
                break
            if (h[j] >= target) if sign > 0 else (l[j] <= target):
                exit_px = (o[j] if (o[j] > target if sign > 0 else o[j] < target) else target) - sign * tick
                kind = "target"
                break
        if exit_px is None:
            j = min(entry_i + 59, len(df) - 1)
            exit_px = c[j] - sign * tick
        pnl = sign * (exit_px - entry) * mult - cost
        trades.append({"i": entry_i, "dir": d, "pnl": round(pnl, 1), "kind": kind, "held": held})
    if not trades:
        return {"code": code, "trades": 0}
    eq = 10000.0
    curve = [eq]
    for t in trades:
        eq += t["pnl"]
        curve.append(eq)
    peak = curve[0]
    dd = 0.0
    for v in curve:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    rets = np.diff(curve) / np.array(curve[:-1])
    sharpe = float(rets.mean() / rets.std() * np.sqrt(252)) if rets.std() > 0 else 0.0
    split = int(len(df) * 0.7)
    oos = [t for t in trades if t["i"] >= split]
    return {
        "code": code, "trades": len(trades), "wins": wins,
        "win_rate": round(wins / len(trades) * 100, 1),
        "net": round(sum(t["pnl"] for t in trades), 1),
        "max_dd_pct": round(dd * 100, 2), "sharpe": round(sharpe, 2),
        "oos_trades": len(oos), "oos_net": round(sum(t["pnl"] for t in oos), 1),
    }


def main():
    rows = []
    for v in UNIVERSE:
        df = pd.read_parquet(DATA_DIR / f"{v.code}_D1.parquet")
        rows.append(backtest(v.code, df))
    try:
        import akshare as ak

        au = ak.futures_zh_daily_sina(symbol="AU0")
        au = au.rename(columns={"date": "time"})
        au["time"] = pd.to_datetime(au["time"]).astype("int64") // 10**9
        rows.append(backtest("au", au))
    except Exception as exc:  # noqa: BLE001
        print("沪金AU0 获取失败:", exc)
    print(pd.DataFrame(rows).to_string(index=False))
    agg = [r for r in rows if r.get("trades")]
    print("\n合计交易", sum(r["trades"] for r in agg), "净盈亏", round(sum(r["net"] for r in agg), 1),
          "样本外净", round(sum(r["oos_net"] for r in agg), 1))


if __name__ == "__main__":
    main()