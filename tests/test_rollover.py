"""换月规则测试：活跃月推算、换月窗口、主力合约按成交量选取。"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import rollover as ro

FAILS = []


def check(name, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def main():
    check("cs下一活跃月", ro.next_roll_month("cs", date(2026, 12, 22)) == (2027, 1))
    check("cs四月下一活跃月=5月", ro.next_roll_month("cs", date(2026, 4, 10)) == (2026, 5))
    check("rb四月下一活跃月=10月(1-5-10)", ro.next_roll_month("rb", date(2026, 6, 1)) == (2026, 10))
    check("12月1-10日在1月活跃月的换月窗口", ro.roll_window("cs", date(2026, 12, 5)))
    check("12月20日不在换月窗口", not ro.roll_window("cs", date(2026, 12, 20)))
    check("4月8日在5月活跃月的换月窗口", ro.roll_window("cs", date(2026, 4, 8)))
    check("换月清单含cs不含rb(6月)", "cs" in ro.roll_checklist(date(2026, 12, 3)) and "rb" not in ro.roll_checklist(date(2026, 6, 3)))
    check("主力=成交量最大", ro.pick_main({"c2601": 12000, "c2605": 45000, "c2609": 9000}) == "c2605")
    check("空合同表返回None", ro.pick_main({}) is None)
    print(f"=== rollover {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()