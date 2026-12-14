"""杠杆自选分级：本金薄/现金紧/rollout放弃→无杠杆；高把握+现金足→可加杠杆；经理请求只可下调。"""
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
def L(conf, rec=None, req=None, equity=5502, margin_room=4000, price=860, mult=20, mr=0.09):
    return choose_leverage(conf, rec, req, equity, margin_room, price, mult, mr)


def main():
    check("本金薄+一般把握→无杠杆", L(70) == 1.0, L(70))
    check("本金薄+极高把握→可加杠杆", L(90) > 1.0, L(90))
    check("本金足+高把握→到阶段上限", L(90, equity=20000, margin_room=15000) >= 2.0, L(90, equity=20000, margin_room=15000))
    check("中把握→最多2倍", L(70, equity=20000, margin_room=15000) <= 2.0, L(70, equity=20000, margin_room=15000))
    check("rollout放弃→无杠杆", L(90, rec="放弃", equity=20000, margin_room=15000) == 1.0, L(90, rec="放弃", equity=20000, margin_room=15000))
    check("现金紧→无杠杆", L(90, margin_room=1000, equity=20000) == 1.0, L(90, margin_room=1000, equity=20000))
    check("经理请求只可下调", L(90, req=1, equity=20000, margin_room=15000) == 1.0, L(90, req=1, equity=20000, margin_room=15000))
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()