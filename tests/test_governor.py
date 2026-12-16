"""节流阀测试：空仓无波动跳过、连续无动作拉长间隔减品种；日预算已取消(2026-12-16)不再gate。"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_session as rs

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


class FakeBroker:
    def __init__(self, positions): self.positions = positions


def main():
    snap = {"fg": 860.0}
    with mock.patch.object(rs, "md_live_prices", return_value={"fg": 861.0}), \
         mock.patch("workflow.risk.make_broker", return_value=FakeBroker([])), \
         mock.patch("workflow.token_cost.today_total", return_value=1.0), \
         mock.patch("builtins.open", mock.mock_open(read_data="[]")):
        mode, pa, iv = rs.governor(0, snap)
        check("有波动/初始→run", mode == "run", mode)
        mode, pa, iv = rs.governor(2, {"fg": 860.0})
        check("空仓无波动streak2→skip", mode == "skip", mode)
        mode, pa, iv = rs.governor(3, {"fg": 800.0})
        check("streak3→pa2间隔20", mode == "run" and pa == 2 and iv == 20, f"{pa}/{iv}")
        mode, pa, iv = rs.governor(6, {"fg": 800.0})
        check("streak6→pa1间隔30", mode == "run" and pa == 1 and iv == 30, f"{pa}/{iv}")
    with mock.patch.object(rs, "md_live_prices", return_value={"fg": 861.0}), \
         mock.patch("workflow.risk.make_broker", return_value=FakeBroker([])), \
         mock.patch("workflow.token_cost.today_total", return_value=99.0), \
         mock.patch("builtins.open", mock.mock_open(read_data="[]")):
        mode, pa, iv = rs.governor(0, snap)
        check("预算已取消: 高token不再gate, streak0→run", mode == "run", mode)
    with mock.patch.object(rs, "md_live_prices", return_value={"fg": 900.0}), \
         mock.patch("workflow.risk.make_broker", return_value=FakeBroker([])), \
         mock.patch("workflow.token_cost.today_total", return_value=99.0), \
         mock.patch("builtins.open", mock.mock_open(read_data="[]")):
        mode, pa, iv = rs.governor(0, snap)
        check("超预算但急变→仍run", mode == "run", mode)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
