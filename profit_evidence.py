"""盈利证据汇总：把"能赚"拆成可检验的四块证据，给出 证明/未证明 判定与缺口。

证据：①因子样本外(OOS)净期望 ②LLM消融edge(同场景配对) ③真实历史回撤回放保本线 ④模拟盘平仓样本量/期望。
门槛（全满足才谈实盘）：OOS采用>=6且均净>0；消融配对>=30且edge>=0；回放射保本线0次；模拟平仓>=200笔或观察>=90天。
半个月模拟不足以证明盈利——本工具如实报"未证明"与缺口，不美化。
"""
from __future__ import annotations

import json
from datetime import datetime

from workflow import ablation, memory, store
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
    days = (datetime.now() - datetime.fromisoformat(min(t["time"] for t in closed))).days if closed else 0
    gates = {
        "OOS采用>=6且均净>0": len(adopted) >= 6 and bool(oos_nets) and sum(oos_nets) / len(oos_nets) > 0,
        "消融配对>=30且edge>=0": (edge["配对场景数"] or 0) >= 30 and (edge["平均edge"] or -1) >= 0,
        "真实回放射保本线0次": dd is not None and dd["触保本线段数"] == 0,
        "模拟平仓>=200笔或>=90天": len(closed) >= 200 or days >= 90,
    }
    gaps = [k for k, v in gates.items() if not v]
    out = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "OOS": {"采用": len(adopted), "均净": round(sum(oos_nets) / len(oos_nets), 1) if oos_nets else None},
        "消融": edge,
        "回撤": dd,
        "模拟": {"平仓笔数": len(closed), "观察天数": days, "均盈亏": round(sum(pnls) / len(pnls), 1) if pnls else None},
        "门槛": gates,
        "缺口": gaps,
        "判定": "已证明" if not gaps else "未证明",
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "profit_evidence.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: out[k] for k in ("OOS", "消融", "模拟", "门槛", "缺口", "判定")}, ensure_ascii=False, indent=1))
    return out


if __name__ == "__main__":
    build()