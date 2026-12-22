"""盈利证据汇总：把"能赚"拆成可检验的四块证据，给出 证明/未证明 判定与缺口。

证据：①因子样本外(OOS)净期望 ②LLM消融edge(同场景配对) ③真实历史回撤回放保本线 ④模拟盘平仓样本量/期望。
门槛（全满足才谈实盘）：OOS采用>=6且均净>0；消融配对>=30且edge>=0；回放射保本线0次；模拟平仓>=200笔或观察>=90天。
半个月模拟不足以证明盈利——本工具如实报"未证明"与缺口，不美化。
"""
from __future__ import annotations

import json
from datetime import datetime

from workflow import ablation, memory, store, token_cost
from workflow.settings import ALPHA_WORK_DIR, STATE_DIR


def build(run_replay: bool = True) -> dict:
    metrics = []
    for p in sorted(ALPHA_WORK_DIR.glob("metrics_*.json")):
        try:
            metrics.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    adopted = [m for m in metrics if m.get("passed")]
    oos_nets = [m["oos"]["total_return"] for m in adopted if m.get("oos") and m["oos"].get("total_return") is not None]
    edge = ablation.edge_stats()
    dd = None
    if run_replay:
        import drawdown_replay

        dd = drawdown_replay.main()
    closed = memory.closed_trades()
    pnls = [t.get("pnl", 0) for t in closed]
    obs_path = STATE_DIR / "observation_start.json"
    try:
        obs = json.loads(obs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        first = min((t["time"] for t in closed), default=datetime.now().isoformat(timespec="seconds"))
        obs = {"start": first}
        obs_path.write_text(json.dumps(obs, ensure_ascii=False), encoding="utf-8")
    start = datetime.fromisoformat(obs["start"])
    days = (datetime.now() - start).days
    from datetime import timedelta

    target_date = (start + timedelta(days=90)).strftime("%Y-%m-%d")
    role_rec = ablation.llm_role_recommendation()
    role_path = STATE_DIR / "llm_role.json"
    try:
        _role_raw = json.loads(role_path.read_text(encoding="utf-8"))
        prev_role = _role_raw.get("role")
        human_override = bool(_role_raw.get("human"))
    except (OSError, json.JSONDecodeError):
        prev_role, human_override = None, False
    if role_rec["role"] == "explanation" and prev_role != "explanation" and not human_override:
        # 单向：自动只降级不回升；回升走 llm_role.py --promote（人工）
        role_path.write_text(json.dumps(role_rec, ensure_ascii=False), encoding="utf-8")
        ablation._audit("demote", "auto(ablation)", prev_role, "explanation", role_rec["reason"],
                        {"pairs": role_rec["配对场景数"], "edge": role_rec["平均edge"]})
        from workflow import notify

        notify.emit("alert", f"【LLM角色降级·单向】{role_rec['reason']}（回升需人工批准）")
    gates = {
        "OOS采用>=6且均净>0": len(adopted) >= 6 and bool(oos_nets) and sum(oos_nets) / len(oos_nets) > 0,
        "消融配对>=30且edge>=0": (edge["配对场景数"] or 0) >= 30 and (edge["平均edge"] or -1) >= 0,
        "真实回放射保本线0次": dd is not None and dd["触保本线段数"] == 0,
        "模拟平仓>=200笔或>=90天": len(closed) >= 200 or days >= 90,
    }
    gaps = [k for k, v in gates.items() if not v]
    # 组合证据口径（人工批准2026-12-18）：离线t>=3 + 回放0触线 + 模拟>=30笔 + 无未修复缺陷亏损
    # 只升级判定标签，不解锁实盘放量（放量仍看原四门槛全满）
    try:
        tail = json.loads((STATE_DIR / "study_tail.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        tail = {}
    offline_t = (tail.get("T4") or tail.get("T2") or {}).get("base_t") or 0.0
    import loss_review

    unfixed = sum(loss_review.build().get("未修复重复", {}).values())
    combo = {
        "离线t>=3": offline_t >= 3,
        "回放0触线": gates["真实回放射保本线0次"],
        "模拟>=30笔": len(closed) >= 30,
        "未修复缺陷亏损==0": unfixed == 0,
    }
    combo_ok = all(combo.values())
    verdict = "已证明" if not gaps else ("有证据(组合口径,模拟未独立显著)" if combo_ok else "未证明")
    out = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "OOS": {"采用": len(adopted), "均净": round(sum(oos_nets) / len(oos_nets), 1) if oos_nets else None},
        "消融": edge,
        "回撤": dd,
        "模拟": {"平仓笔数": len(closed), "观察天数": days, "均盈亏": round(sum(pnls) / len(pnls), 1) if pnls else None,
                 "token成本": token_cost.summary()["token_total"],
                 "含token净盈亏": round(sum(pnls) - token_cost.summary()["token_total"], 1)},
        "观察": {"起点": obs["start"], "天数": days, "目标天": 90, "预计达标": target_date, "目标笔": 200},
        "LLM角色": role_rec,
        "门槛": gates,
        "缺口": gaps,
        "离线t": offline_t,
        "组合门槛": combo,
        "判定": verdict,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "profit_evidence.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: out[k] for k in ("OOS", "消融", "模拟", "观察", "LLM角色", "门槛", "缺口", "离线t", "组合门槛", "判定")}, ensure_ascii=False, indent=1))
    return out


if __name__ == "__main__":
    build()