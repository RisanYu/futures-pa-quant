"""统计 rollout 规划器：从历史 K 线块采样未来路径，评估入场动作的期望收益。

不调用大模型。纯 numpy，毫秒级。
思路：给定方向、参考价、止损止盈，生成 N 条未来 H 根的路径（块采样保留涨跌自相关，
按当前波动率缩放），逐 bar 检查止损/止盈，比较「立即入场 / 限价入场 / 放弃」的
期望值、胜率、止损概率。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd

from .risk import BY_CODE
from .settings import DATA_DIR, STATE_DIR

AUDIT_LOG = STATE_DIR / "rollout_log.jsonl"


@dataclass
class RolloutParams:
    paths: int = 1000
    horizon: int = 10
    block: int = 5
    lookback: int = 500
    slippage_ticks: int = 1
    fill_bars: int = 2


def _seed(code: str, direction: str, ref: float) -> int:
    base = sum(ord(c) for c in code) * 1000 + (1 if direction == "long" else 2) * 100
    return (base + int(round(ref * 10))) % (2**32 - 1)


def rollout_symbol(
    code: str,
    direction: str,
    ref_price: float,
    stop_loss: float | None,
    take_profit: float | None,
    limit_price: float | None = None,
    params: RolloutParams | None = None,
    df: pd.DataFrame | None = None,
) -> dict:
    params = params or RolloutParams()
    inst = BY_CODE.get(code)
    if inst is None:
        return {"error": "未知品种"}
    if df is None:
        try:
            df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet").tail(params.lookback)
        except OSError:
            return {"error": "无数据"}
    else:
        df = df.tail(params.lookback)
    if len(df) < 80:
        return {"error": "样本不足"}

    closes = df["close"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    prev = np.concatenate(([closes[0]], closes[:-1]))
    r = closes / prev - 1.0
    hr = highs / prev - 1.0
    lr = lows / prev - 1.0
    r, hr, lr = r[1:], hr[1:], lr[1:]
    n = len(r)
    if n < 60:
        return {"error": "样本不足"}

    cur_vol = float(np.mean(np.abs(r[-20:]))) or 1e-9
    hist_vol = float(np.mean(np.abs(r))) or 1e-9
    scale = min(max(cur_vol / hist_vol, 0.5), 2.0)

    rng = np.random.default_rng(_seed(code, direction, ref_price))
    n_blocks = math.ceil(params.horizon / params.block)
    starts = rng.integers(0, max(1, n - params.block), size=(params.paths, n_blocks))
    offsets = np.arange(params.block)
    idx = np.concatenate([starts[:, k:k + 1] + offsets for k in range(n_blocks)], axis=1)[:, : params.horizon]

    ret = r[idx] * scale
    hret = hr[idx] * scale
    lret = lr[idx] * scale
    path_close = ref_price * np.cumprod(1.0 + ret, axis=1)
    prev_close = np.concatenate([np.full((params.paths, 1), ref_price), path_close[:, :-1]], axis=1)
    path_high = prev_close * (1.0 + hret)
    path_low = prev_close * (1.0 + lret)

    sign = 1 if direction == "long" else -1
    tick = inst.price_tick * params.slippage_ticks
    mult = inst.multiplier
    cost = 2.0 * (inst.fee_per_lot + tick * mult)
    stop_px = stop_loss if stop_loss else ref_price * (1 - sign * 0.02)
    tp_px = take_profit

    def evaluate(action: str) -> dict:
        if action == "market":
            entry = ref_price + sign * tick
            filled = np.ones(params.paths, dtype=bool)
            fill_t = np.zeros(params.paths, dtype=int)
        else:
            entry = float(limit_price)
            # 挂单在 TTL 内等待触发（默认2根=30分钟），不是只赌下一根；成交时点逐路径记录
            fb = max(1, min(params.horizon, params.fill_bars))
            touch = (path_low[:, :fb] <= entry) if sign > 0 else (path_high[:, :fb] >= entry)
            filled = touch.any(axis=1)
            fill_t = np.where(filled, touch.argmax(axis=1), params.horizon)
        stop_ok = stop_px < entry if sign > 0 else stop_px > entry
        if not stop_ok:
            return {"动作": "立即入场" if action == "market" else "限价入场", "期望收益": 0.0,
                    "胜率": 0.0, "止损概率": 0.0, "止盈概率": 0.0, "成交率": 0.0,
                    "最差5%": 0.0, "最好5%": 0.0, "无效": "止损价不在入场价正确一侧"}
        tp = tp_px if tp_px is not None and ((tp_px > entry) if sign > 0 else (tp_px < entry)) else None
        exit_price = np.full(params.paths, np.nan)
        outcome = np.full(params.paths, "timeout", dtype=object)
        active = filled.copy()
        for t in range(params.horizon):
            if not active.any():
                break
            live = active & (t >= fill_t)
            hit_stop = live & ((path_low[:, t] <= stop_px) if sign > 0 else (path_high[:, t] >= stop_px))
            if tp is not None:
                hit_tp = live & (~hit_stop) & (((path_high[:, t] >= tp) if sign > 0 else (path_low[:, t] <= tp)))
            else:
                hit_tp = np.zeros(params.paths, dtype=bool)
            exit_price[hit_stop] = stop_px - sign * tick
            outcome[hit_stop] = "stop"
            if tp is not None:
                exit_price[hit_tp] = tp - sign * tick
                outcome[hit_tp] = "target"
            active &= ~(hit_stop | hit_tp)
        exit_price[active] = path_close[active, -1] - sign * tick
        pnl = sign * (exit_price - entry) * mult - cost
        pnl[~filled] = 0.0
        return {
            "动作": "立即入场" if action == "market" else "限价入场",
            "期望收益": round(float(np.mean(pnl)), 1),
            "胜率": round(float(np.mean(pnl[filled] > 0)) * 100, 1) if filled.any() else 0.0,
            "止损概率": round(float(np.mean(outcome[filled] == "stop")) * 100, 1) if filled.any() else 0.0,
            "止盈概率": round(float(np.mean(outcome[filled] == "target")) * 100, 1) if filled.any() else 0.0,
            "成交率": round(float(np.mean(filled)) * 100, 1),
            "最差5%": round(float(np.percentile(pnl, 5)), 0),
            "最好5%": round(float(np.percentile(pnl, 95)), 0),
        }

    market = evaluate("market")
    result = {"market": market, "skip": {"动作": "放弃", "期望收益": 0.0}}
    if limit_price:
        result["limit"] = evaluate("limit")

    limit = result.get("limit")
    limit_ok = limit is not None and "无效" not in limit and limit["成交率"] >= 40 and limit["期望收益"] > 0
    market_ok = "无效" not in market and market["期望收益"] > 0
    if limit_ok and limit["期望收益"] > market["期望收益"]:
        recommendation = "限价入场"
    elif market_ok:
        recommendation = "立即入场"
    else:
        recommendation = "放弃"
    result["建议"] = recommendation
    result["参数"] = {"路径数": params.paths, "未来根数": params.horizon, "块长": params.block, "波动缩放": round(scale, 2)}

    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8") as out:
            out.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "code": code, "direction": direction,
                                  "ref": ref_price, "stop": stop_px, "target": tp_px, "limit": limit_price,
                                  **{k: v for k, v in result.items() if k != "参数"}}, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return result
