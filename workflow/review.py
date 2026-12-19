"""决策复盘：用真实后续K线评估每笔 PA 决策与经理取舍（对应参考架构的 TradeTally 复盘）。

三类审计：
  - 实际开仓：真实盈亏，对照最大有利/不利偏移（MFE/MAE）看离场质量
  - 经理跳过的候选：按 PA 计划假设执行，判断是躲过亏损还是错过盈利
  - PA 不下单：后续行情是否平静，有没有坐过大行情
另对照 rollout 建议与真实结果，统计路径规划的命中率。
真实成交独立于决策行配对（real_trades），保证与实时盈亏同源一致。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import store
from .risk import BY_CODE

HORIZON = 10
TRADE_TYPES = ("市价单", "限价单", "突破单")


def _forward(sign: int, entry: float, stop, target, bars: list, inst) -> tuple:
    """真实K线逐根检查止损/止盈，跳空按开盘价成交，含双边摩擦成本。"""
    tick = inst.price_tick
    cost = 2 * (inst.fee_per_lot + tick * inst.multiplier)
    for i, (o, h, l, c) in enumerate(bars):
        if stop is not None and ((l <= stop) if sign > 0 else (h >= stop)):
            px = o if (o < stop if sign > 0 else o > stop) else stop
            px -= tick * sign
            return px, "止损", sign * (px - entry) * inst.multiplier - cost, i + 1
        if target is not None and ((h >= target) if sign > 0 else (l <= target)):
            px = o if (o > target if sign > 0 else o < target) else target
            px -= tick * sign
            return px, "止盈", sign * (px - entry) * inst.multiplier - cost, i + 1
    px = bars[-1][3] - tick * sign
    return px, "超时", sign * (px - entry) * inst.multiplier - cost, len(bars)


def evaluate(row: dict, cache: dict | None = None) -> dict:
    code = row["code"]
    inst = BY_CODE.get(code)
    tf = "15" if "盘中" in (row.get("mode") or "") else "D1"
    out = {
        "id": row["id"], "ts": row["ts"], "code": code, "name": row["name"], "tf": tf,
        "pa": row.get("pa_order_type") or "不下单",
        "direction": row.get("pa_direction"),
        "confidence": row.get("pa_confidence"),
        "candidate": bool(row.get("candidate")),
        "manager_lots": row.get("manager_lots"),
        "manager_reason": row.get("manager_reason"),
        "pa_reason": row.get("pa_reason"),
        "status": "ok",
    }
    if inst is None:
        out["status"] = "未知品种"
        return out
    cache = cache if cache is not None else {}
    key = (code, tf)
    if key not in cache:
        cache[key] = store.load_candles(code, tf)
    df = cache[key]
    if df is None or df.empty:
        out["status"] = "无K线"
        return out
    dec_ts = int(datetime.fromisoformat(row["ts"]).timestamp())
    past = df[df["time"] <= dec_ts]
    ahead = df[df["time"] > dec_ts].head(HORIZON)
    if past.empty:
        out["status"] = "决策前无K线"
        return out
    ref = float(past["close"].iloc[-1])
    out["ref"] = ref
    if ahead.empty:
        out["status"] = "等待后续K线"
        return out
    bars = [(float(r.open), float(r.high), float(r.low), float(r.close)) for r in ahead.itertuples()]
    out["bars_ahead"] = len(bars)
    sign = 1 if row.get("pa_direction") == "long" else -1 if row.get("pa_direction") == "short" else 0

    if sign:
        out["mfe"] = round(max(sign * (h - ref) for _, h, _, _ in bars) * inst.multiplier, 1)
        out["mae"] = round(min(sign * (l - ref) for _, _, l, _ in bars) * inst.multiplier, 1)
        # 三重障碍标签补全（借鉴 Self-Evolving_Trader labels.py）：mfe_bar / 持有到时间障碍的R
        risk_px = abs(ref - float(row["pa_stop"])) if row.get("pa_stop") else ref * 0.02
        if risk_px > 0:
            ups = [sign * (h - ref) for _, h, _, _ in bars]
            out["mfe_bar"] = int(max(range(len(ups)), key=lambda i: ups[i])) + 1
            out["mfe_R"] = round(max(ups) / risk_px, 3)
            out["mae_R"] = round(min(sign * (l - ref) for _, _, l, _ in bars) / risk_px, 3)
            out["hold_to_time_R"] = round(sign * (bars[-1][3] - ref) / risk_px, 3)
    up = max(h / ref - 1 for _, h, _, _ in bars) * 100
    dn = min(l / ref - 1 for _, _, l, _ in bars) * 100
    out["max_up_pct"] = round(up, 2)
    out["max_down_pct"] = round(dn, 2)
    out["big_move"] = max(up, -dn) >= 2.0

    if sign and row.get("pa_order_type") in TRADE_TYPES:
        stop, target = row.get("pa_stop"), row.get("pa_target")
        if row["pa_order_type"] == "限价单" and row.get("pa_entry"):
            entry = float(row["pa_entry"])
            o, h, l, _ = bars[0]
            if not ((l <= entry) if sign > 0 else (h >= entry)):
                out["hyp_kind"], out["hyp_pnl"] = "未成交", 0.0
            else:
                _, kind, pnl, held = _forward(sign, entry, stop, target, bars, inst)
                out.update(hyp_kind=kind, hyp_pnl=round(pnl, 1), bars_held=held)
        else:
            entry = ref + sign * inst.price_tick
            _, kind, pnl, held = _forward(sign, entry, stop, target, bars, inst)
            out.update(hyp_kind=kind, hyp_pnl=round(pnl, 1), bars_held=held)
        if row.get("rollout_json"):
            try:
                rec = json.loads(row["rollout_json"]).get("建议")
            except (json.JSONDecodeError, TypeError):
                rec = None
            if rec and out.get("hyp_pnl") is not None:
                out["rollout_rec"] = rec
                out["rollout_hit"] = (rec == "放弃" and out["hyp_pnl"] <= 0) or (rec != "放弃" and out["hyp_pnl"] > 0)

    fills = store.query(
        "SELECT time, action, pnl, fee, slippage FROM fills WHERE code=? AND time>=? AND time<=? ORDER BY time",
        (code, row["ts"], (datetime.fromisoformat(row["ts"]) + timedelta(minutes=30)).isoformat(timespec="seconds")),
    )
    opened = next((f for f in fills if (f["action"] or "").startswith("open_")), None)
    out["traded"] = opened is not None
    if opened:
        closed = next((f for f in fills if (f["action"] or "").startswith("close_") and f["time"] > opened["time"]), None)
        if closed:
            # 滑点已含在成交价(pnl)中，只再扣双边手续费
            out["actual_pnl"] = round(closed["pnl"] - closed["fee"] - opened["fee"], 1)
        else:
            out["actual_pnl"] = None

    if out["traded"] and out.get("actual_pnl") is not None:
        out["verdict"] = "盈利" if out["actual_pnl"] > 0 else "亏损"
    elif out["traded"]:
        out["verdict"] = "持仓中"
    elif out["candidate"] and out.get("hyp_pnl") is not None:
        out["verdict"] = "躲过亏损" if out["hyp_pnl"] < 0 else "错过盈利" if out["hyp_pnl"] > 0 else "跳过持平"
    elif not sign:
        if out["big_move"]:
            out["verdict"] = "候选被跳过·后有大行情" if out["candidate"] else "PA不下单·后有大行情"
        else:
            out["verdict"] = "后续平静"
    else:
        out["verdict"] = "未执行"
    return out


def build_heatmap() -> dict:
    """品种 × 星期 的练习胜率热力图（夜间练习的假设交易，按场景去重）。

    注意：练习用"带止盈目标 + 10根日线"口径，实盘尾巴单不设目标、40天时间止损，
    两者不是同一策略，热力图不能当作实盘预期。
    """
    rows = store.query(
        """WITH dedup AS (
               SELECT code, scenario_ts, direction, kind, pnl,
                      CAST(strftime('%w', scenario_ts, 'unixepoch', 'localtime') AS INTEGER) AS wd
               FROM practice
               WHERE pnl IS NOT NULL AND exit_kind NOT IN ('不下单', '未成交', '分析失败', '无后续K线')
               GROUP BY code, scenario_ts, direction, kind
           )
           SELECT code, wd, COUNT(*) AS n, SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins, AVG(pnl) AS avg_pnl
           FROM dedup GROUP BY code, wd"""
    )
    weekdays = ("周日", "周一", "周二", "周三", "周四", "周五", "周六")
    cells = [
        {
            "code": r["code"], "name": store.NAMES.get(r["code"], r["code"]),
            "bucket": weekdays[r["wd"]], "n": r["n"],
            "win_rate": round(r["wins"] / r["n"] * 100, 1), "avg_pnl": round(r["avg_pnl"], 1),
            "样本不足": r["n"] < 5,
        }
        for r in rows
    ]
    cells.sort(key=lambda c: (c["code"], (weekdays.index(c["bucket"]) + 6) % 7))
    total = sum(c["n"] for c in cells)
    return {"cells": cells, "total": total, "口径提示": "练习=带止盈目标+10根日线；实盘尾巴单=无目标+40天时间止损，二者不可直接对比"}


def real_trades() -> list[dict]:
    """真实成交配对（开→平），独立于决策行，保证与实时盈亏一致。"""
    fills = store.query("SELECT time,code,action,volume,price,pnl,fee,slippage,reason FROM fills ORDER BY time")
    open_ctx: dict = {}
    out = []
    for f in fills:
        code = f["code"]
        act = f["action"] or ""
        if act.startswith("open_"):
            open_ctx[code] = f
        elif act.startswith("close_") and code in open_ctx:
            o = open_ctx.pop(code)
            # 滑点已含在成交价(pnl)中，只再扣双边手续费，避免重复扣除
            net = (f["pnl"] or 0) - (f["fee"] or 0) - (o["fee"] or 0)
            out.append({
                "code": code, "name": store.NAMES.get(code, code),
                "open_time": o["time"], "close_time": f["time"],
                "direction": "多" if act == "close_long" else "空",
                "volume": f["volume"], "open_price": o["price"], "close_price": f["price"],
                "pnl": round(net, 1), "reason": f["reason"] or "",
            })
    return out


def build_review(days: int = 14, limit: int = 400) -> dict:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = store.query("SELECT * FROM decisions WHERE ts>=? ORDER BY id DESC LIMIT ?", (cutoff, limit))
    cache: dict = {}
    items = [evaluate(r, cache) for r in rows]
    done = [i for i in items if i["status"] == "ok"]
    traded = [i for i in done if i.get("traded") and i.get("actual_pnl") is not None]
    skipped = [i for i in done if i["candidate"] and not i.get("traded") and i.get("hyp_pnl") is not None]
    noorder = [i for i in done if not i["candidate"] and not i.get("direction")]
    rollout = [i for i in done if i.get("rollout_hit") is not None]
    rt = real_trades()
    wins = sum(1 for t in rt if t["pnl"] > 0)
    win_pnl = [t["pnl"] for t in rt if t["pnl"] > 0]
    loss_pnl = [t["pnl"] for t in rt if t["pnl"] <= 0]
    avg_win = sum(win_pnl) / len(win_pnl) if win_pnl else 0.0
    avg_loss = sum(loss_pnl) / len(loss_pnl) if loss_pnl else 0.0
    return {
        "days": days,
        "horizon": HORIZON,
        "real_trades": rt,
        "summary": {
            "决策数": len(items),
            "等待后续K线": sum(1 for i in items if i["status"] == "等待后续K线"),
            "实际开仓": len(rt),
            "开仓胜率": round(wins / len(rt) * 100, 1) if rt else None,
            "平均盈利": round(avg_win, 1),
            "平均亏损": round(avg_loss, 1),
            "盈亏比": round(avg_win / abs(avg_loss), 2) if avg_loss else None,
            "单笔期望": round(sum(t["pnl"] for t in rt) / len(rt), 1) if rt else None,
            "实际净盈亏": round(sum(t["pnl"] for t in rt), 1) if rt else 0.0,
            "经理跳过": len(skipped),
            "躲过亏损": sum(1 for i in skipped if i["hyp_pnl"] < 0),
            "错过盈利": sum(1 for i in skipped if i["hyp_pnl"] > 0),
            "错过盈利合计": round(sum(i["hyp_pnl"] for i in skipped if i["hyp_pnl"] > 0), 1),
            "PA不下单": len(noorder),
            "不下单后大行情": sum(1 for i in noorder if i.get("big_move")),
            "rollout样本": len(rollout),
            "rollout命中率": round(sum(1 for i in rollout if i["rollout_hit"]) / len(rollout) * 100, 1) if rollout else None,
        },
        "items": items,
    }
