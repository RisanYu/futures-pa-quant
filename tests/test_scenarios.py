"""场景回放：主力换月 + 极端波动（封板/跳空）穿过 止损/风控/闸门，验证链路不炸。

用临时模拟账户，不碰真实账户。运行：python tests/test_scenarios.py
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from workflow import integrity, store
from workflow.broker import Instrument, PaperBroker
from workflow.risk import enforce_caps, floor_equity

FG = Instrument(20, 0.09, 6.0, 1)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def new_broker(cash=5000):
    p = Path(tempfile.mkdtemp()) / "acct.json"
    return PaperBroker(p, {"fg": FG}, initial_cash=cash)


def case_rollover_gap():
    b = new_broker()
    b.order("fg", 1, 860.0, 843.0, 894.0, "开多")
    # 换月跳空：开盘直接跌穿止损 843 → 应按开盘价成交而非止损价
    fills = b.on_bar("fg", 800.0, 805.0, 795.0, 802.0, "2026-12-14")
    check("换月跳空止损按开盘价成交", fills and abs(fills[0]["price"] - 799.0) < 1.5, f"price={fills[0]['price'] if fills else None}")
    check("跳空后空仓无残留", b.position("fg") is None)


def case_limit_locked():
    b = new_broker()
    b.order("fg", -1, 860.0, 878.0, 826.0, "开空")
    # 封板涨停：高低同价=878（止损价）→ 止损应能在封板价成交（模拟假设可成交）
    fills = b.on_bar("fg", 878.0, 878.0, 878.0, 878.0, "2026-12-14")
    check("封板日止损触发", bool(fills), f"fills={len(fills)}")
    check("封板止损后空仓", b.position("fg") is None)


def case_floor_liquidation():
    from unittest import mock

    import workflow.settings as S

    with mock.patch.object(S, "SIM_FLOOR_ENABLED", True):  # 无保本线开关关闭时该用例不适用
        b = new_broker(cash=3500 - 100)  # 权益低于固定下限保本线
        b.order("fg", 1, 860.0, 843.0, 894.0, "开多")
        events = enforce_caps(b, {"fg": 850.0})
        check("触保本线强制清仓", b.position("fg") is None and bool(events), f"events={len(events)}")


def case_gate_on_scenarios():
    now = datetime(2026, 12, 14, 10, 0)
    base = int(datetime(2026, 12, 14, 9, 0).timestamp())
    rows = []
    pc = 860.0
    for i, (o, h, l, c) in enumerate([(860, 865, 855, 862), (800, 805, 795, 802), (850, 850, 850, 850)]):
        rows.append({"time": base + i * 900, "open": o, "high": h, "low": l, "close": c, "tick_volume": 100})
    store.upsert_candles("zz", "15", pd.DataFrame(rows))
    s, c, g = integrity.series_quality("zz", "15", now)
    check("换月+封板序列→must_stop", any("换月" in x for x in s) or any("封板" in x for x in s), str(s[:2]))
    with store.db() as conn:
        conn.execute("DELETE FROM candles WHERE code='zz'")
    (store.STATE_DIR / "ingest_anomalies.json").unlink(missing_ok=True)


def case_night_session():
    from datetime import datetime as dt

    from workflow import contracts

    mon = dt(2026, 12, 14, 21, 30)
    check("周一21:30属夜盘", contracts.in_night(mon) and contracts.in_session("fg", mon))
    check("22:55触发隔夜缺口保护", contracts.flat_deadline(dt(2026, 12, 14, 22, 55)))
    check("14:55触发日盘保护", contracts.flat_deadline(dt(2026, 12, 14, 14, 55)))
    check("午休不触发保护", not contracts.flat_deadline(dt(2026, 12, 14, 12, 0)))


def main():
    case_rollover_gap()
    case_limit_locked()
    case_floor_liquidation()
    case_gate_on_scenarios()
    case_night_session()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败:", failed)
        sys.exit(1)


if __name__ == "__main__":
    main()