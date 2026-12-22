"""LLM 消融：同一历史窗口，LLM 决策 vs 无LLM基线，对照真实后续盈亏，孤立 LLM 层的贡献。

基线 = 规则候选（20日突破方向）+ 日线趋势过滤 + rollout 期望值闸门（无 LLM、零 token）。
LLM 侧来自 nightly_practice 记录。edge = LLM盈亏 - 基线盈亏（同场景配对）。
基线不是实盘策略，仅用于消融对照；实盘候选仍只来自 PA。
"""
from __future__ import annotations

import numpy as np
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


def baseline_intraday(code: str, hist: pd.DataFrame) -> dict:
    """盘中基线（15m）：20根突破 + 15m趋势同向 + 15m rollout正EV。与B8的2h时间止损周期匹配。"""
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
    if (direction == "long") != (ref > ma20):
        return {"direction": None, "order_type": "不下单", "reason": "突破与15m趋势反向"}
    sign = 1 if direction == "long" else -1
    stop = ref * (1 - sign * 0.02)
    target = ref * (1 + sign * 0.03)
    plan = rollout_symbol(code, direction, ref, stop, target, None, RolloutParams(paths=300), df=hist)
    if plan.get("error") or plan.get("建议") == "放弃":
        return {"direction": None, "order_type": "不下单", "reason": "rollout EV 非正"}
    return {"direction": direction, "order_type": "市价单", "stop": stop, "target": target, "reason": "15m突破+趋势+rollout正EV"}


def baseline_tail(code: str, hist: pd.DataFrame) -> dict:
    """日线尾巴信号源：波动率带 + MA20趋势 + ATR止损 + 无固定目标（40天时间止损离场）。

    离线实验最优（e≈0.25，跨种子稳定）；不设目标以保留尾巴，移动止损被证伪故不用。
    """
    from .settings import ENTRY_ATR_MULT, STOP_DISTANCE_PCT, VOL_BAND_HIGH, VOL_BAND_LOW

    if len(hist) < 80:
        return {"direction": None, "order_type": "不下单", "reason": "样本不足"}
    close = hist["close"]
    ref = float(close.iloc[-1])
    h = hist["high"].to_numpy(float)
    l = hist["low"].to_numpy(float)
    c = close.to_numpy(float)
    prev = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - prev), np.abs(l[1:] - prev)))
    atr = float(tr[-14:].mean()) if len(tr) >= 14 else 0.0
    if atr <= 0 or not (VOL_BAND_LOW <= atr / ref <= VOL_BAND_HIGH):
        return {"direction": None, "order_type": "不下单", "reason": "波动率带外"}
    ma20 = float(close.rolling(20).mean().iloc[-1])
    direction = "long" if ref > ma20 else "short" if ref < ma20 else None
    if direction is None:
        return {"direction": None, "order_type": "不下单", "reason": "无趋势"}
    sign = 1 if direction == "long" else -1
    stop = ref - sign * min(ENTRY_ATR_MULT * atr, ref * STOP_DISTANCE_PCT)
    return {"direction": direction, "order_type": "市价单", "stop": stop, "target": None,
            "reason": f"波动率带{atr / ref:.3f}+MA20趋势+无目标尾巴"}


def stop_cooldown_active(code: str, fills: list, now_ts: float, days: int | None = None) -> bool:
    """止损后冷却期内（默认 STOP_COOLDOWN_DAYS）禁止 tail 立即再进场；回踩再入场源不受限。"""
    from datetime import datetime

    from .settings import STOP_COOLDOWN_DAYS

    d = STOP_COOLDOWN_DAYS if days is None else days
    last_stop = None
    for f in fills:
        if f.get("code") != code or not (f.get("action") or "").startswith("close_"):
            continue
        if "止损" not in (f.get("reason") or ""):
            continue
        try:
            ts = datetime.fromisoformat(f["time"]).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if last_stop is None or ts > last_stop:
            last_stop = ts
    return last_stop is not None and (now_ts - last_stop) < d * 86400


def reentry_signal(code: str, hist: pd.DataFrame, equity: float) -> dict | None:
    """止损后趋势未坏+回踩MA20再入场（离线 e=0.281，人工批准采纳）。状态less：从成交流水读上次止损。"""
    from datetime import datetime

    from .settings import REENTRY_ENABLED, VOL_BAND_HIGH, VOL_BAND_LOW

    if not REENTRY_ENABLED or len(hist) < 80:
        return None
    last = store.query("SELECT time,action,reason FROM fills WHERE code=? AND action LIKE 'close_%' ORDER BY time DESC LIMIT 1", (code,))
    if not last:
        return None
    f = last[0]
    if "止损" not in (f["reason"] or ""):
        return None
    try:
        age = (datetime.now() - datetime.fromisoformat(f["time"])).days
    except ValueError:
        return None
    if age > 40:
        return None
    sign = 1 if f["action"] == "close_long" else -1
    close = hist["close"]
    ref = float(close.iloc[-1])
    h = hist["high"].to_numpy(float)
    l = hist["low"].to_numpy(float)
    c = close.to_numpy(float)
    prev = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - prev), np.abs(l[1:] - prev)))
    atr = float(tr[-14:].mean()) if len(tr) >= 14 else 0.0
    if atr <= 0 or not (VOL_BAND_LOW <= atr / ref <= VOL_BAND_HIGH):
        return None
    ma20 = float(close.rolling(20).mean().iloc[-1])
    trend = 1 if ref > ma20 else -1 if ref < ma20 else 0
    if trend != sign:
        return None
    pull = (l[-1] <= ma20 and ref > ma20) if sign > 0 else (h[-1] >= ma20 and ref < ma20)
    if not pull:
        return None
    stop = ref - sign * min(1.5 * atr, 0.02 * ref)
    return {"direction": "long" if sign > 0 else "short", "order_type": "市价单", "stop": stop,
            "target": None, "reason": "止损后趋势未坏+回踩MA20再入场"}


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


# ── 阈值锁定（git 审计，不可热改）─────────────────────────────────────────────
# 指标：同场景配对盈亏差 mean(LLM pnl − 基线 pnl)，元/手，含摩擦（review._forward 双边成本）。
# 窗口：全部已累积配对（expanding，不滚动、不挑窗口），防过拟合来回切换。
# 修改这些常量必须走 git 提交（提交即审计：谁/何时/改前值）。
ABLATION_MIN_PAIRS = 30
ABLATION_EDGE_MAX = 0.0  # edge <= 该值 → 降级
ROLE_METRIC = "mean_paired_pnl_diff_llm_minus_baseline"
ROLE_WINDOW = "expanding_all_pairs"


def _audit(action: str, actor: str, frm, to, reason: str, extra: dict | None = None) -> None:
    import json as _json

    from .settings import STATE_DIR

    rec = {"ts": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
           "action": action, "actor": actor, "from": frm, "to": to, "reason": reason,
           "min_pairs": ABLATION_MIN_PAIRS, "edge_max": ABLATION_EDGE_MAX,
           "metric": ROLE_METRIC, "window": ROLE_WINDOW, **(extra or {})}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "llm_role_audit.jsonl", "a", encoding="utf-8") as out:
        out.write(_json.dumps(rec, ensure_ascii=False) + "\n")


def llm_role_recommendation() -> dict:
    """消融决策规则 + 单向棘轮：已降级到 explanation 后不自动回升，回升须人工批准。"""
    e = edge_stats()
    n = e["配对场景数"] or 0
    edge = e["平均edge"]
    current = effective_role()
    if current == "explanation":
        return {"role": "explanation", "reason": "单向锁：已降级到解释层，回升需人工批准（llm_role.py --promote）", **e}
    if n < ABLATION_MIN_PAIRS:
        role = "signal"
        reason = f"配对{n}<{ABLATION_MIN_PAIRS}，样本不足，维持LLM信号权"
    elif edge is not None and edge <= ABLATION_EDGE_MAX:
        role = "explanation"
        reason = f"配对{n}且edge={edge}<={ABLATION_EDGE_MAX}：规则不输LLM，LLM退到解释层"
    else:
        role = "signal"
        reason = f"配对{n}且edge={edge}>{ABLATION_EDGE_MAX}：LLM有正贡献，保留信号权"
    return {"role": role, "reason": reason, **e}


def human_promote(by: str, reason: str) -> dict:
    """人工批准回升到信号层（唯一回升路径），留审计。"""
    import json as _json

    from .settings import STATE_DIR

    prev = effective_role()
    rec = llm_role_recommendation()
    path = STATE_DIR / "llm_role.json"
    path.write_text(_json.dumps({**rec, "role": "signal", "human": True, "by": by, "reason": reason}, ensure_ascii=False), encoding="utf-8")
    _audit("promote", by, prev, "signal", reason, {"pairs": rec["配对场景数"], "edge": rec["平均edge"]})
    return {"role": "signal", "from": prev, "by": by}


def effective_role() -> str:
    import json as _json

    from .settings import STATE_DIR

    try:
        return _json.loads((STATE_DIR / "llm_role.json").read_text(encoding="utf-8")).get("role", "signal")
    except (OSError, ValueError):
        import os

        return os.environ.get("QUANT_LLM_ROLE", "signal")


def local_vs_deepseek() -> dict:
    """同场景本地小模型 vs DeepSeek 的盈亏差（本地免费，质量不输才放量）。"""
    llm = {(r["code"], r["scenario_ts"]): r for r in store.query(
        "SELECT code,scenario_ts,pnl,exit_kind FROM practice WHERE kind='llm' AND pnl IS NOT NULL")}
    loc = {(r["code"], r["scenario_ts"]): r for r in store.query(
        "SELECT code,scenario_ts,pnl,exit_kind FROM practice WHERE kind='local' AND pnl IS NOT NULL")}
    pairs = [(k, loc[k]["pnl"] - llm[k]["pnl"]) for k in loc if k in llm]
    n = len(pairs)
    return {
        "配对场景数": n,
        "本地平均盈亏": round(sum(r["pnl"] for r in loc.values()) / len(loc), 1) if loc else None,
        "DeepSeek平均盈亏": round(sum(r["pnl"] for r in llm.values()) / len(llm), 1) if llm else None,
        "本地减DeepSeek": round(sum(d for _, d in pairs) / n, 1) if n else None,
    }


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
