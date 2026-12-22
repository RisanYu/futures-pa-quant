"""保本线随滚存本金成正比上移、只升不降、不低于固定下限（人工批准2026-12-18）。

本金/实盘本金状态全部指向临时文件，不写真实状态。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import parallel, risk

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    tmp = Path(tempfile.mkdtemp())
    import workflow.settings as S

    with patch.object(risk, "PRINCIPAL_PATH", tmp / "p.json"), \
         patch.object(parallel, "LIVE_PRINCIPAL_PATH", tmp / "lp.json"):
        risk.roll_principal("2026-12-18", 4800.0)
        check("标准档默认开启→亏损不低于固定下限3500", risk.floor_equity() == 3500.0)
        with patch.object(S, "SIM_FLOOR_ENABLED", False):
            check("手动关开关→保本线0", risk.floor_equity() == 0.0)
        with patch.object(S, "SIM_FLOOR_ENABLED", True), patch.object(risk, "PRINCIPAL_PATH", tmp / "p2.json"):
            risk.roll_principal("2026-12-18", 4800.0)
            check("开启时亏损不低于固定下限3500", risk.floor_equity() == 3500.0)
            risk.roll_principal("2026-12-19", 8000.0)
            check("盈利后保本线=本金×70%", abs(risk.floor_equity() - 5600.0) < 0.01)
            check("容忍度容纳单笔正常止损", 8000.0 - risk.floor_equity() >= 340.0)
            check("当日本金=上日收盘权益", risk.daily_principal() == 8000.0)
            risk.roll_principal("2026-12-20", 7500.0)
            check("回撤日保本线不下移", abs(risk.floor_equity() - 5600.0) < 0.01)
            risk.roll_principal("2026-12-21", 10000.0)
            check("再盈利保本线继续上移", abs(risk.floor_equity() - 7000.0) < 0.01)
        check("恢复开启→回到该账户棘轮值3500", risk.floor_equity() == 3500.0)

        parallel.roll_live_principal("2026-12-18", 5000.0)
        check("实盘起步保本线4500", parallel.live_floor() == 4500.0)
        parallel.roll_live_principal("2026-12-19", 6000.0)
        check("实盘保本线=本金×90%", abs(parallel.live_floor() - 5400.0) < 0.01)
        parallel.roll_live_principal("2026-12-20", 5500.0)
        check("实盘回撤日保本线不下移", abs(parallel.live_floor() - 5400.0) < 0.01)
    print(f"=== floor_ratchet {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()