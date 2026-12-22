"""节流已取消(人工批准2026-12-19 token不省)：任何streak/波动/持仓状态都run、固定间隔与品种数。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_session as rs
from workflow.settings import INTRADAY_PA_SYMBOLS, SESSION_INTERVAL_MIN

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def main():
    for streak in (0, 2, 3, 6, 12):
        for snap in ({"fg": 860.0}, {"fg": 800.0}, {}):
            mode, pa, iv = rs.governor(streak, snap)
            check(f"streak{streak} snap{len(snap)}→run固定档", mode == "run" and pa == INTRADAY_PA_SYMBOLS and iv == SESSION_INTERVAL_MIN, f"{mode}/{pa}/{iv}")
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()