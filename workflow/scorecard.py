"""奖惩记分卡：每笔决策事后按结果打分，token 花销换回可累积的战绩与效率。

打分（决策的后续真实结果出来后结算）：
  盈利 +max(1, 盈亏/200)；亏损 -1；躲过亏损 +0.5；错过盈利 -0.3；
  不下单且后续平静 +0.1；不下单但错过≥2%大行情 -0.4。
奖惩落地：
  品种分≥REWARD_POINTS → 杠杆档 +1（仍受本金薄/现金紧封顶）、分析优先级提升；
  品种分≤PENALTY_POINTS → 降权、杠杆压到无杠杆、连续为负则暂停该品种开仓。
token 效率 = 已实现盈亏 / 累计 token 成本，进监控与经理提示词，防止"白花token"。
"""
from __future__ import annotations

import json
from datetime import datetime

from . import review, store, token_cost
from .settings import STATE_DIR

PATH = STATE_DIR / "scorecard.json"
REWARD_POINTS = 3.0
PENALTY_POINTS = -1.5


def _read() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"symbols": {}, "scored": [], "total_points": 0.0}


def _write(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _points(verdict: str, pnl: float | None) -> float:
    if verdict == "盈利":
        return max(1.0, (pnl or 0) / 200.0)
    if verdict == "亏损":
        return -1.0
    if verdict == "躲过亏损":
        return 0.5
    if verdict == "错过盈利":
        return -0.3
    if verdict == "后续平静":
        return 0.1
    if verdict == "后续有大行情":
        return -0.4
    return 0.0


def refresh(days: int = 30, limit: int = 300) -> dict:
    """结算已出结果的决策，更新品种分与总分。幂等：按 decision id 去重。"""
    sc = _read()
    scored = set(sc.get("scored", []))
    cutoff = (datetime.now()).isoformat(timespec="seconds")
    rows = store.query("SELECT * FROM decisions WHERE ts<? ORDER BY id DESC LIMIT ?", (cutoff, limit))
    cache: dict = {}
    changed = False
    for r in rows:
        if r["id"] in scored:
            continue
        item = review.evaluate(r, cache)
        if item["status"] != "ok":
            continue  # 后续K线未到，留待下次
        pts = _points(item.get("verdict", ""), item.get("actual_pnl") if item.get("actual_pnl") is not None else item.get("hyp_pnl"))
        s = sc["symbols"].setdefault(r["code"], {"points": 0.0, "trades": 0, "skips": 0})
        s["points"] = round(s["points"] + pts, 2)
        if item.get("traded"):
            s["trades"] += 1
        else:
            s["skips"] += 1
        sc["total_points"] = round(sc["total_points"] + pts, 2)
        scored.add(r["id"])
        changed = True
    sc["scored"] = sorted(scored)[-2000:]
    if changed:
        sc["updated"] = datetime.now().isoformat(timespec="seconds")
        _write(sc)
    return summary()


def symbol_points(code: str) -> float:
    return float(_read()["symbols"].get(code, {}).get("points", 0.0))


def leverage_bonus(code: str) -> int:
    """奖励/惩罚映射到杠杆档：+1 升档，-1 强制无杠杆，0 不变。"""
    p = symbol_points(code)
    if p >= REWARD_POINTS:
        return 1
    if p <= PENALTY_POINTS:
        return -1
    return 0


def suspended(code: str) -> bool:
    """连续惩罚：分≤-3 且有过亏损交易 → 暂停开仓（需人工或后续正分恢复）。"""
    s = _read()["symbols"].get(code) or {}
    return s.get("points", 0) <= -3.0 and s.get("trades", 0) >= 2


def summary() -> dict:
    sc = _read()
    tc = token_cost.summary()
    closed = store.query("SELECT COALESCE(SUM(pnl),0) s FROM fills WHERE action LIKE 'close_%'")
    pnl_total = round(float(closed[0]["s"] or 0), 2)
    eff = round(pnl_total / tc["token_total"], 2) if tc["token_total"] else None
    return {
        "总分": sc.get("total_points", 0.0),
        "品种分": {c: round(v["points"], 2) for c, v in sc.get("symbols", {}).items()},
        "奖励品种": [c for c, v in sc.get("symbols", {}).items() if v["points"] >= REWARD_POINTS],
        "惩罚品种": [c for c, v in sc.get("symbols", {}).items() if v["points"] <= PENALTY_POINTS],
        "暂停品种": [c for c, v in sc.get("symbols", {}).items() if (v["points"] <= -3.0 and v.get("trades", 0) >= 2)],
        "token成本": tc["token_total"],
        "已实现盈亏": pnl_total,
        "token效率": eff,
        "结算时间": sc.get("updated"),
    }