"""Token 成本计入摩擦成本：每轮 LLM 调用按 DeepSeek 分时单价计费，累计进摩擦合计与净利。

摩擦成本 = 手续费 + 滑点 + token。工作流每轮与夜间练习各自记账（source 区分），
累计存 state/token_cost.json，逐轮明细 state/token_cost.jsonl，供监控/周报/盈利证据扣除。
"""
from __future__ import annotations

import json
from datetime import datetime

from .settings import STATE_DIR

PATH = STATE_DIR / "token_cost.json"
LOG = STATE_DIR / "token_cost.jsonl"


def estimate_cost(prompt: int, completion: int, cached: int, now: datetime | None = None) -> tuple[float, bool]:
    """按 deepseek-flash 官方分时单价估算（元）：高峰 2/0.04/8，空闲 1/0.02/4 每百万 token。"""
    now = now or datetime.now()
    peak = now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18)
    miss, hit, out = (2.0, 0.04, 8.0) if peak else (1.0, 0.02, 4.0)
    return ((prompt - cached) * miss + cached * hit + completion * out) / 1_000_000, peak


def _read() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"total": 0.0, "cycles": 0}


def record_cycle(prompt: int, completion: int, cached: int, source: str = "workflow", now: datetime | None = None) -> float:
    now = now or datetime.now()
    cost, peak = estimate_cost(prompt, completion, cached, now)
    st = _read()
    st["total"] = round(st.get("total", 0.0) + cost, 4)
    st["cycles"] = st.get("cycles", 0) + 1
    st["last_ts"] = now.isoformat(timespec="seconds")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    with open(LOG, "a", encoding="utf-8") as out:
        out.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "source": source,
                              "prompt": prompt, "completion": completion, "cached": cached,
                              "cost": round(cost, 4), "peak": peak}, ensure_ascii=False) + "\n")
    return cost


def record_amount(amount: float, source: str = "backfill", now: datetime | None = None) -> float:
    """补记已发生但未按轮记账的成本（如历史轮次），如实累计。"""
    now = now or datetime.now()
    st = _read()
    st["total"] = round(st.get("total", 0.0) + amount, 4)
    st["cycles"] = st.get("cycles", 0) + 1
    st["last_ts"] = now.isoformat(timespec="seconds")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    with open(LOG, "a", encoding="utf-8") as out:
        out.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "source": source,
                              "cost": round(amount, 4)}, ensure_ascii=False) + "\n")
    return amount


def today_total() -> float:
    today = datetime.now().strftime("%Y-%m-%d")
    total = 0.0
    try:
        with open(LOG, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("ts", "")[:10] == today:
                    total += r.get("cost", 0.0)
    except OSError:
        pass
    return round(total, 2)


def summary() -> dict:
    st = _read()
    return {"token_total": round(st.get("total", 0.0), 2), "token_cycles": st.get("cycles", 0)}
