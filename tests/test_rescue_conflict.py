"""最小一手豁免 vs 名义墙冲突回归（2026-12-21 玉米开仓挤掉淀粉事故）。

1) 已有其他持仓时不再豁免(不挤掉旧仓)；2) 单手被豁免的独立持仓不会被 enforce_caps 自平；3) 多仓超限仍严格减仓。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from unittest.mock import patch

from workflow import risk as risk_mod
from workflow.broker import Instrument, PaperBroker
from workflow.risk import BY_CODE, enforce_caps, position_limits

FAILS = []


def check(name, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def make_broker(codes, cash=5400.0):
    insts = {c: Instrument(BY_CODE[c].multiplier, BY_CODE[c].margin_rate, BY_CODE[c].fee_per_lot, BY_CODE[c].price_tick) for c in codes}
    return PaperBroker(Path(tempfile.mkdtemp()) / "a.json", insts, initial_cash=cash)


def main():
    b = make_broker(["c", "cs"])
    b.order("cs", -1, 2390.0, 2427.0, None, "持淀粉空")
    eq = b.equity({"c": 2152.0, "cs": 2391.0})
    with patch.object(risk_mod, "MAX_NOTIONAL_LEVERAGE", 3.0):  # 名义不足场景下，有他仓不得靠豁免挤仓
        lim = position_limits(b, "c", 2152.0, 2177.0, eq, {"c": 2152.0, "cs": 2391.0}, leverage=3.0)
    check("名义不足且有他仓→不豁免挤仓", lim["max_lots"] == 0, f"max_lots={lim['max_lots']}")
    check("激进档10x下持cs仍可合法加开c1手", position_limits(b, "c", 2152.0, 2177.0, eq, {"c": 2152.0, "cs": 2391.0}, leverage=10.0)["max_lots"] >= 1)

    b2 = make_broker(["m"])
    b2.order("m", -1, 2859.0, 2895.0, None, "单仓超名义")
    eq2 = b2.equity({"m": 2850.0})
    events = enforce_caps(b2, {"m": 2850.0})
    check("单手豁免仓不被名义墙自平", b2.position("m") is not None and not events, f"events={len(events)}")

    b3 = make_broker(["c", "cs"])
    b3.order("cs", -1, 2390.0, 2427.0, None, "淀粉")
    b3.order("c", -1, 2152.0, 2177.0, None, "玉米")
    with patch.object(risk_mod, "MAX_NOTIONAL_LEVERAGE", 3.0):
        events3 = enforce_caps(b3, {"c": 2152.0, "cs": 2391.0}, leverage=3.0)
    check("多仓超名义墙仍严格减仓", bool(events3), f"events={len(events3)}")
    print(f"=== rescue_conflict {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()