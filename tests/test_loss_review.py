"""亏损复盘与"经理漏给目标不得平仓"回归测试。

只读真实库；broker/行情/入库/推送全部 stub，不写任何真实状态。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import loss_review
from workflow import nodes, parallel, sources
from workflow.risk import make_broker

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def test_classify():
    check("止损触发算正常风控", loss_review.classify("实时止损", 30, "tail") == ("止损触发", "正常风控"))
    check("时间止损算正常风控", loss_review.classify("尾巴单40天时间止损", 50000, "tail")[1] == "正常风控")
    check("风控强平算正常风控", loss_review.classify("隔夜缺口保护强制平", 10, "pa")[1] == "正常风控")
    check("空原因判缺陷", loss_review.classify("", 10, "tail") == ("平仓原因缺失", "缺陷"))
    check("漏给目标判缺陷", loss_review.classify("经理未给目标，维持持仓", 10, "tail")[1] == "缺陷")
    check("尾巴单短持主动平判缺陷", loss_review.classify("经理目标0手，主动平仓", 12, "tail") == ("尾巴单被提前平仓", "缺陷"))
    check("长持主动调仓算正常", loss_review.classify("经理目标0手，主动平仓", 600, "tail")[1] == "正常风控")
    check("信号源识别tail", loss_review._source("尾盘信号tail：日线空头排列") == "tail")
    check("信号源识别reentry", loss_review._source("再入场reentry：回踩MA20") == "reentry")


def test_hold_on_omission():
    real = make_broker()
    calls = []
    pos = SimpleNamespace(symbol="c", direction="short", volume=1, open_price=2158.0,
                          stop_loss=2188.0, take_profit=None, opened_at="2026-12-16T09:51:34")

    def order(code, target, price, stop=None, tp=None, reason=""):
        calls.append((code, target, reason))
        return {"status": "ok", "message": "成交", "fills": []}

    fake = SimpleNamespace(
        positions=[pos], fills=[], cash=5000.0, initial_cash=5000.0, day_start_equity=5500.0,
        instruments=real.instruments, max_lots=real.max_lots,
        equity=lambda prices: 5500.0, begin_day=lambda *a, **k: None,
        replay_stops=lambda *a, **k: [], order=order,
        position=lambda code: pos if code == "c" else None,
        required_margin=real.required_margin, round_trip_cost=real.round_trip_cost,
    )
    prices = {code: 2159.0 for code in nodes.NAMES}
    state = {"prices": prices, "date": "2026-12-16", "pa_mode": "盘中15分钟",
             "plan": {"targets": [], "pending": []}, "integrity_ok": True}
    tmp = Path(tempfile.mkdtemp()) / "pending.json"
    with patch.object(nodes, "_broker", return_value=fake), \
         patch.object(sources, "fetch_quotes_chain", return_value=({}, "test")), \
         patch.object(nodes.md, "quote_age_seconds", return_value=0), \
         patch.object(nodes, "roll_principal", lambda *a, **k: None), \
         patch.object(nodes, "enforce_caps", return_value=[]), \
         patch.object(nodes, "PENDING_ORDERS_PATH", tmp), \
         patch.object(nodes.notify, "emit", lambda *a, **k: None), \
         patch.object(nodes.store, "log_cycle", lambda *a, **k: None), \
         patch.object(nodes.store, "sync_fills", lambda *a, **k: 0), \
         patch.object(nodes.memory, "ingest_fills", lambda *a, **k: None), \
         patch.object(nodes, "_friction_with_token", lambda broker: {}), \
         patch.object(parallel, "mirror_live", lambda *a, **k: {}):
        out = nodes._execute_locked(state)
    check("经理漏给目标不平仓", not any(c == "c" and t == 0 for c, t, _ in calls))
    check("持仓仍在", len(fake.positions) == 1)
    hold = [o for o in out["orders"] if o["品种"] == "玉米"]
    check("订单记录为维持持仓", bool(hold) and hold[0]["动作"] == "维持持仓")


def main():
    test_classify()
    test_hold_on_omission()
    print(f"=== loss_review {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()