"""亏损复盘台账：每笔亏损平仓归因，重复同类缺陷告警，避免再犯同一个错。

只读成交流水与复盘配对；追加 state/loss_journal.jsonl，汇总写 state/loss_review.md。
用法：python loss_review.py [--days 14]
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta

from workflow import notify, review, store
from workflow.settings import STATE_DIR

JOURNAL = STATE_DIR / "loss_journal.jsonl"
SUMMARY = STATE_DIR / "loss_review.md"

# 已修复的缺陷指纹 → 修复说明（修复后仍统计历史，但不再算"未修复重复"）
FIXED = {
    "经理未给目标即平仓": "2026-12-16 已修：经理漏给目标不再平到0手，持仓交由风控守护；平仓原因不再写空",
    "平仓原因缺失": "2026-12-16 已修：主动平仓必须带原因（经理目标0手，主动平仓）",
}


def _source(open_reason: str) -> str:
    r = open_reason or ""
    if "reentry" in r or "再入场" in r:
        return "reentry"
    if "tail" in r or "尾巴" in r or "尾盘" in r:
        return "tail"
    return "pa"


def classify(reason: str, hold_min: float, src: str) -> tuple[str, str]:
    """返回 (原因指纹, 性质)。性质：正常风控 / 缺陷 / 待归因。"""
    r = (reason or "").strip()
    if "时间止损" in r:
        return "40天时间止损", "正常风控"
    if "止损" in r:
        return "止损触发", "正常风控"
    if any(k in r for k in ("缺口", "杠杆", "保本线", "风控", "上限", "强平")):
        return "风控强平", "正常风控"
    if not r:
        return "平仓原因缺失", "缺陷"
    if "未给目标" in r:
        return "经理未给目标即平仓", "缺陷"
    if "目标0手" in r or "主动平仓" in r:
        if src in ("tail", "reentry") and hold_min < 240:
            return "尾巴单被提前平仓", "缺陷"
        return "经理主动调仓", "正常风控"
    return "其他平仓", "待归因"


def build(days: int = 14) -> dict:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    trades = [t for t in review.real_trades() if (t["close_time"] or "") >= cutoff]
    fills = store.query("SELECT time,code,action,reason FROM fills")
    close_reason = {(f["code"], f["time"]): f["reason"] or "" for f in fills if (f["action"] or "").startswith("close_")}
    open_reason = {(f["code"], f["time"]): f["reason"] or "" for f in fills if (f["action"] or "").startswith("open_")}
    losses = []
    for t in trades:
        if t["pnl"] > 0:
            continue
        reason = close_reason.get((t["code"], t["close_time"]), "")
        src = _source(open_reason.get((t["code"], t["open_time"]), ""))
        hold_min = (datetime.fromisoformat(t["close_time"]) - datetime.fromisoformat(t["open_time"])).total_seconds() / 60
        cause, kind = classify(reason, hold_min, src)
        losses.append({
            "key": f"{t['code']}|{t['open_time']}",
            "name": t["name"], "direction": t["direction"],
            "open_time": t["open_time"], "close_time": t["close_time"],
            "pnl": t["pnl"], "hold_min": round(hold_min, 1), "source": src,
            "close_reason": reason, "cause": cause, "kind": kind,
            "fixed": FIXED.get(cause, ""),
        })
    repeats = Counter(x["cause"] for x in losses if x["kind"] == "缺陷" and not x["fixed"])
    return {
        "window_days": days,
        "closed": len(trades),
        "losses": losses,
        "loss_count": len(losses),
        "loss_total": round(sum(x["pnl"] for x in losses), 1),
        "未修复重复": dict(repeats),
        "归因分布": dict(Counter(x["cause"] for x in losses)),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    r = build(args.days)
    seen = set()
    if JOURNAL.exists():
        for line in JOURNAL.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(json.loads(line)["key"])
            except (json.JSONDecodeError, KeyError):
                continue
    new = [x for x in r["losses"] if x["key"] not in seen]
    if new:
        with open(JOURNAL, "a", encoding="utf-8") as out:
            for x in new:
                out.write(json.dumps({**x, "recorded_at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")
    lines = [
        f"【亏损复盘】近{r['window_days']}天 平仓{r['closed']}笔，亏{r['loss_count']}笔，合计{r['loss_total']:+.1f}元",
        "归因分布：" + ("；".join(f"{k}×{v}" for k, v in r["归因分布"].items()) or "无亏损"),
    ]
    for x in r["losses"]:
        lines.append(
            f"- {x['name']} {x['direction']} {x['open_time'][5:16]}→{x['close_time'][11:16]} "
            f"{x['pnl']:+.1f}元 持{x['hold_min']:.0f}分 源{x['source']}｜{x['cause']}（{x['kind']}）"
            + (f"｜已修复：{x['fixed']}" if x["fixed"] else f"｜平仓原因：{x['close_reason'] or '(空)'}")
        )
    if r["未修复重复"]:
        lines.append("重复未修复缺陷：" + "；".join(f"{k}×{v}" for k, v in r["未修复重复"].items()))
    text = "\n".join(lines)
    SUMMARY.write_text(text + "\n", encoding="utf-8")
    print(text)
    notify.emit("alert" if r["未修复重复"] else "loss_review", text, r)


if __name__ == "__main__":
    main()