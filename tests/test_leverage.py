"""杠杆确定性梯子（与LLM置信度解耦）：本金线+证据源+记分卡+现金余量；请求/惩罚/放弃只可下调。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow.risk import choose_leverage

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


# 玻璃：乘数20 保证金率0.09
def L(source="tail", rec=None, req=None, equity=5502, margin_room=4000, price=860, mult=20, mr=0.09, bonus=0):
    return choose_leverage(source, rec, req, equity, margin_room, price, mult, mr, bonus=bonus)


def main():
    check("小本金一律无杠杆(即使记分卡奖励)", L(equity=5502, bonus=1) == 1.0, L(equity=5502, bonus=1))
    check("1万+证据源+奖励→2倍", L(equity=20000, margin_room=15000, bonus=1) == 2.0, L(equity=20000, margin_room=15000, bonus=1))
    check("1万+证据源但无奖励→无杠杆", L(equity=20000, margin_room=15000, bonus=0) == 1.0)
    check("非证据源(pa)即使奖励→无杠杆", L(source="pa", equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("记分卡惩罚→无杠杆", L(equity=20000, margin_room=15000, bonus=-1) == 1.0)
    check("rollout放弃→无杠杆", L(rec="放弃", equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("现金紧→无杠杆", L(equity=20000, margin_room=1000, bonus=1) == 1.0)
    check("经理请求只可下调", L(req=1, equity=20000, margin_room=15000, bonus=1) == 1.0)
    check("经理请求不可上调", L(req=5, equity=20000, margin_room=15000, bonus=1) == 2.0)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()