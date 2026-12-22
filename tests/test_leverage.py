"""杠杆梯子(激进档2026-12-22)：证据源且非惩罚→满名义杠杆上限10x；惩罚/放弃/请求只可下调。"""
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
    check("小本金+证据源→满名义杠杆上限10x", L(equity=5502) == 10.0, L(equity=5502))
    check("factor源同样放行", L(source="factor", equity=5502) == 10.0)
    check("非证据源(pa)→无杠杆", L(source="pa", equity=5502) == 1.0)
    check("记分卡惩罚→无杠杆", L(bonus=-1) == 1.0)
    check("rollout放弃→无杠杆", L(rec="放弃") == 1.0)
    check("现金紧→无杠杆", L(margin_room=500) == 1.0)
    check("经理请求只可下调(求1→1)", L(req=1) == 1.0)
    check("经理请求5→封顶5不超上限", L(req=5) == 5.0)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()