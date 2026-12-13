"""交易记忆库：记录开平仓与决策，把近期战绩回灌给大模型提示词。

文件：
  state/trade_memory.jsonl     已平仓交易（含开仓理由、PA信心、因子强度、盈亏、耗时）
  state/open_context.json      当前持仓的开仓上下文（平仓时配对）
"""
from __future__ import annotations

import json
from datetime import datetime

from .settings import STATE_DIR, UNIVERSE

NAMES = {v.code: v.name for v in UNIVERSE}
TRADES = STATE_DIR / "trade_memory.jsonl"
OPEN_CTX = STATE_DIR / "open_context.json"
MAX_RECENT = 10


def _load_ctx() -> dict:
    try:
        return json.loads(OPEN_CTX.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_ctx(ctx: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    OPEN_CTX.write_text(json.dumps(ctx, ensure_ascii=False, indent=2), encoding="utf-8")


def ingest_fills(fills: list[dict], decisions: dict | None = None, signals: dict | None = None) -> None:
    """把券商成交并入记忆：开仓记录上下文，平仓生成战绩。"""
    ctx = _load_ctx()
    for fill in fills:
        code = fill.get("symbol")
        if not code:
            continue
        action = fill.get("action", "")
        if action.startswith("open_"):
            decision = (decisions or {}).get(code, {})
            signal = (signals or {}).get(code, {})
            ctx[code] = {
                "direction": "long" if "long" in action else "short",
                "open_price": fill.get("price"),
                "open_time": fill.get("time"),
                "reason": fill.get("reason", ""),
                "pa_confidence": decision.get("trade_confidence"),
                "factor_strength": signal.get("strength"),
                "factor_direction": signal.get("direction"),
            }
        elif action.startswith("close_"):
            info = ctx.pop(code, {})
            try:
                opened = datetime.fromisoformat(info.get("open_time", fill.get("time")))
                closed = datetime.fromisoformat(fill.get("time"))
                hours = round((closed - opened).total_seconds() / 3600, 1)
            except (TypeError, ValueError):
                hours = None
            record = {
                "time": fill.get("time"),
                "code": code,
                "name": NAMES.get(code, code),
                "direction": info.get("direction", "long" if "long" in action else "short"),
                "open_price": info.get("open_price"),
                "close_price": fill.get("price"),
                "volume": fill.get("volume"),
                "pnl": fill.get("pnl"),
                "fee": fill.get("fee"),
                "reason": fill.get("reason", ""),
                "open_reason": info.get("reason", ""),
                "pa_confidence": info.get("pa_confidence"),
                "factor_strength": info.get("factor_strength"),
                "holding_hours": hours,
            }
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            with open(TRADES, "a", encoding="utf-8") as out:
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
    _save_ctx(ctx)


def closed_trades(n: int = MAX_RECENT) -> list[dict]:
    try:
        lines = TRADES.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines[-max(n * 3, n):]:
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records[-n:]


def summary() -> dict:
    """给大模型用的紧凑版记忆。"""
    recent = closed_trades(MAX_RECENT)
    stats: dict[str, dict] = {}
    try:
        all_lines = TRADES.read_text(encoding="utf-8").splitlines()
    except OSError:
        all_lines = []
    for line in all_lines:
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        s = stats.setdefault(r["name"], {"次数": 0, "胜": 0, "累计盈亏": 0.0})
        s["次数"] += 1
        if (r.get("pnl") or 0) > 0:
            s["胜"] += 1
        s["累计盈亏"] = round(s["累计盈亏"] + (r.get("pnl") or 0), 2)
    for s in stats.values():
        s["胜率"] = round(s["胜"] / s["次数"] * 100, 1) if s["次数"] else 0
    return {
        "近期平仓": [
            {
                "品种": r["name"],
                "方向": "多" if r["direction"] == "long" else "空",
                "开仓": r.get("open_price"),
                "平仓": r.get("close_price"),
                "盈亏": r.get("pnl"),
                "持有小时": r.get("holding_hours"),
                "平仓原因": r.get("reason"),
                "开仓理由": (r.get("open_reason") or "")[:60],
            }
            for r in recent
        ],
        "各品种战绩": stats,
    }


def bootstrap(fills: list[dict]) -> None:
    """把账户里已有成交导入记忆（用于首次启用）。"""
    ingest_fills(fills)
