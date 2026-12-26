"""动态缺口闸（人工批准2026-12-20）：缓冲>=最坏跌停缺口才许留隔夜；实盘小缓冲自动仅日内。"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import drawdown_replay
from workflow import risk, store

FAILS = []


def check(name, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def main():
    px = float(store.load_candles("cs", "D1")["close"].iloc[-1])
    check("5000缓冲1500>=cs最坏缺口→许隔夜", risk.gap_overnight_allowed("cs", px, 5000.0, 1, floor=3500.0))
    check("缓冲500<最坏缺口→仅日内", not risk.gap_overnight_allowed("cs", px, 4000.0, 1, floor=3500.0))
    spx = float(store.load_candles("sr", "D1")["close"].iloc[-1])
    check("sr最坏缺口>缓冲→仅日内", not risk.gap_overnight_allowed("sr", spx, 5000.0, 1, floor=3500.0))
    check("实盘10%缓冲→cs仅日内", not risk.gap_overnight_allowed("cs", px, 5000.0, 1, floor=4500.0))
    check("2手最坏缺口翻倍→更难过闸", not risk.gap_overnight_allowed("cs", px, 5000.0, 2, floor=3500.0)
          or risk.gap_overnight_allowed("cs", px, 5000.0, 1, floor=3500.0))
    import workflow.settings as S
    with patch.object(S, "GAP_DYNAMIC_GUARD", False):
        check("开关关闭→回到一刀切仅日内", not risk.gap_overnight_allowed("cs", px, 5000.0, 1, floor=3500.0))
    df = store.load_candles("cs", "D1")
    r = drawdown_replay.replay("cs", "auto", len(df) - 200, len(df) - 140)
    check("cs回放不再全是零价差摩擦单", len(set(r["trade_pnls"])) > 1, str(r["trade_pnls"][:6]))
    print(f"=== gap_guard {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()