"""Alpha 诊断（只读，不下单不改策略）：信号漏斗 + 否决原因 + 品种矩阵 + 表现基线。

回答：信号在哪一层消失最多？是否在正确过滤垃圾、还是把有价值机会也滤掉了？
数据源：decisions（每轮每品种 PA 决策/候选/路径规划/经理结果）、fills、review.real_trades()。
缺失即 null，不把缺失当 0。用法：python alpha_diagnostic.py [--days 30]
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta

from workflow import review, store
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR

ORDER_TYPES = ("市价单", "限价单", "突破单")

REJECT_PATTERNS = [
    ("摩擦门槛", "friction_gate"), ("波动率带外", "signal_vol_band"), ("无趋势", "signal_no_trend"),
    ("风控可开手数为 0", "risk_limit"), ("可开手数为0", "risk_limit"), ("风控可开手数为0", "risk_limit"),
    ("保证金", "insufficient_margin"), ("现金储备", "insufficient_margin"), ("名义", "risk_notional"),
    ("风险预算", "risk_budget"), ("保本线", "floor_halt"), ("记分卡", "scorecard"),
    ("高波动状态过滤", "vol_regime"), ("冷却", "cooldown"), ("缺口", "gap_guard"),
    ("建议放弃", "rollout_veto"), ("放弃", "rollout_or_manager"), ("维持", "hold_existing"),
    ("目标0手", "manager_close"), ("经理未给目标", "manager_omission"),
]


def _classify_reject(reason: str, cand: int, lots) -> str:
    r = reason or ""
    if not cand:
        if "不下单" in r or not r:
            return "pa_no_signal"
        return "not_candidate"
    if lots:
        return "acted"
    for kw, code in REJECT_PATTERNS:
        if kw in r:
            return code
    return "manager_other" if r else "manager_omission"


def build(days: int = 30) -> dict:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = store.query("SELECT * FROM decisions WHERE ts>=? ORDER BY id", (cutoff,))
    fills = store.query("SELECT time,code,action,volume,price,pnl,fee,reason FROM fills ORDER BY time")
    rt = review.real_trades()

    total = len(rows)
    integrity_failed = sum(1 for r in rows if "数据完整性校验未过" in (r["pa_reason"] or ""))
    pa_tradable = sum(1 for r in rows if r["pa_order_type"] in ORDER_TYPES and r["pa_direction"] in ("long", "short"))
    candidate_rows = [r for r in rows if r["candidate"]]
    cand_n = len(candidate_rows)
    acted = [r for r in candidate_rows if r["manager_lots"] or r["pending_json"]]
    rejects = Counter()
    source_hints = Counter()
    rollout_recs = Counter()
    for r in candidate_rows:
        p = json.loads(r["rollout_json"] or "{}")
        rec = p.get("建议")
        if rec:
            rollout_recs[rec] += 1
        reason = r["manager_reason"] or ""
        rejects[_classify_reject(reason, 1, r["manager_lots"])] += 1
        for tag, label in (("尾盘", "tail"), ("tail", "tail"), ("再入场", "reentry"), ("因子独立源", "factor"), ("PA决策", "pa"), ("PA反向", "pa")):
            if tag in reason:
                source_hints[label] += 1
                break
    # 非候选行的主因（PA 不下单 vs 规则/门槛淘汰）
    noncand_reasons = Counter()
    for r in rows:
        if r["candidate"]:
            continue
        if r["pa_order_type"] in ("不下单", "等待", None, ""):
            noncand_reasons["pa_no_signal"] += 1
        else:
            noncand_reasons["dropped_by_screen_gates"] += 1

    # 成交匹配：候选后有开仓成交
    open_fills = [f for f in fills if (f["action"] or "").startswith("open_")]
    filled_codes = Counter(f["code"] for f in open_fills)
    closed = [t for t in rt]
    pnls = [t["pnl"] for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    pf = round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else None
    eq = 5000.0
    peak = eq
    mdd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak if peak else 0)

    # 品种矩阵
    matrix = {}
    for code in BY_CODE:
        crow = [r for r in rows if r["code"] == code]
        ct = [t for t in closed if t["code"] == code]
        cp = [t["pnl"] for t in ct]
        matrix[code] = {
            "scan_rows": len(crow),
            "pa_tradable": sum(1 for r in crow if r["pa_order_type"] in ORDER_TYPES and r["pa_direction"] in ("long", "short")),
            "candidates": sum(1 for r in crow if r["candidate"]),
            "filled_opens": sum(1 for f in open_fills if f["code"] == code),
            "closed_trades": len(ct),
            "win_rate": round(sum(1 for x in cp if x > 0) / len(cp) * 100, 1) if cp else None,
            "net_pnl": round(sum(cp), 1) if cp else None,
            "avg_pnl": round(sum(cp) / len(cp), 1) if cp else None,
        }

    out = {
        "project": "futures-pa-quant",
        "audit_version": "1.0",
        "window_days": days,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "funnel": {
            "total_scan_rows": total,
            "integrity_failed": integrity_failed,
            "integrity_passed": total - integrity_failed,
            "pa_tradable": pa_tradable,
            "candidates": cand_n,
            "manager_acted": len(acted),
            "filled_opens": len(open_fills),
            "closed_trades": len(closed),
        },
        "rates": {
            "R_pa_tradable": round(pa_tradable / total * 100, 2) if total else None,
            "R_candidate_given_pa": round(cand_n / pa_tradable * 100, 2) if pa_tradable else None,
            "R_acted_given_candidate": round(len(acted) / cand_n * 100, 2) if cand_n else None,
            "R_fill_given_candidate": round(len(open_fills) / cand_n * 100, 2) if cand_n else None,
            "note": "fill 为全期开仓成交数（含非候选路径如恢复开仓），仅作量级参照",
        },
        "rejected_by_stage_candidate_rows": dict(rejects),
        "non_candidate_reasons": dict(noncand_reasons),
        "rollout_suggestions_in_candidates": dict(rollout_recs),
        "source_hints_in_candidate_reasons": dict(source_hints),
        "performance": {
            "closed_n": len(closed),
            "win_rate": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
            "expectancy": round(sum(pnls) / len(pnls), 1) if pnls else None,
            "profit_factor": pf,
            "net_pnl": round(sum(pnls), 1) if pnls else None,
            "max_drawdown_pct": round(mdd * 100, 1) if pnls else None,
            "insufficient_sample": len(pnls) < 30,
        },
        "per_symbol": matrix,
        "conclusion": "insufficient_evidence" if len(pnls) < 30 else "sample_reached_30",
    }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()
    out = build(args.days)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "alpha_diagnostic.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    f = out["funnel"]
    lines = [
        f"# Alpha 诊断（近{out['window_days']}天，只读）",
        f"漏斗: 扫描 {f['total_scan_rows']} → 完整性过 {f['integrity_passed']} → PA可交易 {f['pa_tradable']} → 候选 {f['candidates']} → 经理给手数/挂单 {f['manager_acted']} → 开仓成交 {f['filled_opens']} → 已平仓 {f['closed_trades']}",
        f"通过率: PA可交易 {out['rates']['R_pa_tradable']}% / 候选(PAb内) {out['rates']['R_candidate_given_pa']}% / 经理行动(候选内) {out['rates']['R_acted_given_candidate']}%",
        f"候选行否决原因: {out['rejected_by_stage_candidate_rows']}",
        f"非候选主因: {out['non_candidate_reasons']}",
        f"候选 rollout 建议分布: {out['rollout_suggestions_in_candidates']}",
        f"候选源线索: {out['source_hints_in_candidate_reasons']}",
        f"表现: 平仓{out['performance']['closed_n']}笔 胜率{out['performance']['win_rate']}% 期望{out['performance']['expectancy']} PF{out['performance']['profit_factor']} 净{out['performance']['net_pnl']} 回撤{out['performance']['max_drawdown_pct']}%",
    ]
    for code, m in out["per_symbol"].items():
        if m["scan_rows"] or m["closed_trades"]:
            lines.append(f"- {code}: 扫描{m['scan_rows']} PA可交易{m['pa_tradable']} 候选{m['candidates']} 开仓{m['filled_opens']} 平仓{m['closed_trades']} 胜率{m['win_rate']} 净{m['net_pnl']}")
    (STATE_DIR / "alpha_diagnostic.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()