"""杠杆梯子(标准档2026-12-22回滚)：本金<1万一律无杠杆；≥1万+证据源+记分卡奖励→2倍；惩罚/放弃/请求只可下调。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow.risk import choose_leverage

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def L(source="tail", rec=None, req=None, equity=5502, margin_room=4000, price=860, mult=20, mr=0.09, bonus=0):
    return choose_leverage(source, rec, req, equity, margin_room, price, mult, mr, bonus=bonus)


def main():
    check("小本金一律无杠杆(即使奖励)", L(equity=5502, bonus=1) == 1.0, L(equity=5502, bonus=1))
    check("1万+证据源+奖励→2倍", L(equity=20000, margin_room=15000, bonus=1) == 2.0)
    check("1万+证据源无奖励→1", L(equity=20000, margin_room=15000, bonus=0) == 1.0)
    check("factor源同样可升2倍", L(source="factor", equity=20000, margin_room=15000, bonus=1) == 2.0)
    check("非证据源(pa)→1", L(source="pa", equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("记分卡惩罚→1", L(equity=20000, margin_room=15000, bonus=-1) == 1.0)
    check("rollout放弃→1", L(rec="放弃", equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("现金紧→1", L(margin_room=1000, equity=20000, bonus=1) == 1.0)
    check("经理请求只可下调(求1→1)", L(req=1, equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("经理请求5→仍封顶2", L(req=5, equity=20000, margin_room=15000, bonus=1) == 2.0)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()