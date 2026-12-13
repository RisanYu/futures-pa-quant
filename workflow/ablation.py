"""LLM 消融：同一历史窗口，LLM 决策 vs 无LLM基线，对照真实后续盈亏，孤立 LLM 层的贡献。

基线 = 规则候选（20日突破方向）+ 日线趋势过滤 + rollout 期望值闸门（无 LLM、零 token）。
LLM 侧来自 nightly_practice 记录。edge = LLM盈亏 - 基线盈亏（同场景配对）。
基线不是实盘策略，仅用于消融对照；实盘候选仍只来自 PA。
"""
from __future__ import annotations

import pandas as pd

from . import review, store
from .risk import BY_CODE
from .rollout import RolloutParams, rollout_symbol


def baseline_decision(code: str, hist: pd.DataFrame) -> dict:
    """无LLM基线：20日突破方向 + 日线趋势同向 + rollout EV>0 才入场。"""
    if len(hist) < 80:
        return {"direction": None, "order_type": "不下单", "reason": "样本不足"}
    close = hist["close"]
    ref = float(close.iloc[-1])
    hi20 = float(hist["high"].iloc[-21:-1].max())
    lo20 = float(hist["low"].iloc[-21:-1].min())
    ma20 = float(close.rolling(20).mean().iloc[-1])
    direction = "long" if ref > hi20 else "short" if ref < lo20 else None
    if direction is None:
        return {"direction": None, "order_type": "不下单", "reason": "无突破"}
    trend_up = ref > ma20
    if (direction == "long") != trend_up:
        return {"direction": None, "order_type": "不下单", "reason": "突破与日线趋势反向"}
    sign = 1 if direction == "long" else -1
    stop = ref * (1 - sign * 0.02)
    target = ref * (1 + sign * 0.03)
    plan = rollout_symbol(code, direction, ref, stop, target, None, RolloutParams(paths=300), df=hist)
    if plan.get("error") or plan.get("建议") == "放弃":
        return {"direction": None, "order_type": "不下单", "reason": "rollout EV 非正"}
    return {"direction": direction, "order_type": "市价单", "stop": stop, "target": target, "reason": "突破+趋势+rollout正EV"}


def score_forward(code: str, direction, stop, target, ahead: pd.DataFrame) -> dict:
    inst = BY_CODE[code]
    if not direction or ahead.empty:
        return {"pnl": 0.0, "kind": "不下单"}
    sign = 1 if direction == "long" else -1
    ref = float(ahead["close"].iloc[0])  # 近似：用首根收盘作参考
    entry = ref + sign * inst.price_tick
    bars = [(float(r.open), float(r.high), float(r.low), float(r.close)) for r in ahead.itertuples()]
    _, kind, pnl, held = review._forward(sign, entry, stop, target, bars, inst)
    return {"pnl": round(pnl, 1), "kind": kind, "bars_held": held}


def record_baseline(code: str, scenario_ts: int, horizon: int = 10) -> dict | None:
    """对某历史场景补记无LLM基线行（kind=baseline），供配对消融。"""
    df = pd.read_parquet(__import__("workflow.settings", fromlist=["DATA_DIR"]).DATA_DIR / f"{code}_D1.parquet")
    idx = df.index[df["time"] == scenario_ts]
    if not len(idx):
        return None
    t = int(idx[0])
    hist = df.iloc[: t + 1]
    ahead = df.iloc[t + 1 : t + 1 + horizon]
    dec = baseline_decision(code, hist)
    row = {
        "ts": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "code": code, "name": store.NAMES.get(code, code), "tf": "D1",
        "scenario_ts": scenario_ts, "ref_price": float(hist["close"].iloc[-1]),
        "direction": dec["direction"], "order_type": dec["order_type"], "confidence": None,
        "entry": None, "stop": dec.get("stop"), "target": dec.get("target"),
        "reason": dec["reason"], "tokens": 0,
    }
    sc = score_forward(code, dec["direction"], dec.get("stop"), dec.get("target"), ahead)
    row.update(exit_price=None, exit_kind=sc["kind"], pnl=sc["pnl"], mfe=None, mae=None, bars_held=sc.get("bars_held"))
    store.insert_practice(row, kind="baseline")
    return row


def llm_role_recommendation() -> dict:
    """消融决策规则：配对>=30 且 edge<=0 → LLM 退到解释层不碰信号；edge>0 → 保留信号权；样本不足→维持现状。"""
    e = edge_stats()
    n = e["配对场景数"] or 0
    edge = e["平均edge"]
    if n < 30:
        role = "signal"
        reason = f"配对{n}<30，样本不足，维持LLM信号权"
    elif edge is not None and edge <= 0:
        role = "explanation"
        reason = f"配对{n}且edge={edge}<=0：规则不输LLM，LLM退到解释层"
    else:
        role = "signal"
        reason = f"配对{n}且edge={edge}>0：LLM有正贡献，保留信号权"
    return {"role": role, "reason": reason, **e}


def effective_role() -> str:
    import json as _json

    from .settings import STATE_DIR

    try:
        return _json.loads((STATE_DIR / "llm_role.json").read_text(encoding="utf-8")).get("role", "signal")
    except (OSError, ValueError):
        import os

        return os.environ.get("QUANT_LLM_ROLE", "signal")


def edge_stats() -> dict:
    """配对消融：同 scenario 的 llm 与 baseline 盈亏差。"""
    llm = {r["scenario_ts"]: r for r in store.query("SELECT * FROM practice WHERE kind='llm' AND pnl IS NOT NULL")}
    base = {r["scenario_ts"]: r for r in store.query("SELECT * FROM practice WHERE kind='baseline' AND pnl IS NOT NULL")}
    pairs = [(code_ts, llm[code_ts]["pnl"] - base[code_ts]["pnl"]) for code_ts in llm if code_ts in base]
    n = len(pairs)
    return {
        "配对场景数": n,
        "LLM平均盈亏": round(sum(r["pnl"] for r in llm.values()) / len(llm), 1) if llm else None,
        "基线平均盈亏": round(sum(r["pnl"] for r in base.values()) / len(base), 1) if base else None,
        "平均edge": round(sum(d for _, d in pairs) / n, 1) if n else None,
        "edge为正比例": round(sum(1 for _, d in pairs if d > 0) / n * 100, 1) if n else None,
    }