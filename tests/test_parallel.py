"""双账户并行隔离：实盘开关/底线/手数独立，实盘故障不波及模拟盘；证据门槛=加仓门槛。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import parallel, risk, store
from workflow.settings import LIVE_FLOOR, LIVE_MAX_LOTS_PRE_PROOF

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


class Backend:
    def __init__(self): self.sends = 0
    def connected(self): return True
    def market_price(self, s): return 860.0
    def send_limit(self, i, p): self.sends += 1; return f"o{self.sends}"
    def order_state(self, o): return {"status": "filled", "filled_volume": i_volume[0], "avg_price": 860.0}
    def cancel(self, o): return True
    def affordable_volume(self, i, p): return 99
    def reconcile(self): pass
    def sync_to_local(self, b): return []


i_volume = [1]


def main():
    tmp = Path(tempfile.mkdtemp()) / "live.json"
    halt_backup = parallel.LIVE_HALT_PATH.read_text(encoding="utf-8") if parallel.LIVE_HALT_PATH.exists() else None
    backend = Backend()
    try:
        with mock.patch.object(parallel, "LIVE_ACCOUNT_PATH", tmp), \
             mock.patch.object(parallel, "LIVE_PRINCIPAL_PATH", tmp.parent / "live_principal.json"), \
             mock.patch.object(parallel, "live_config", return_value={"enabled": True, "environment": "simnow"}), \
             mock.patch.object(parallel, "get_backend", return_value=backend), \
             mock.patch.object(store, "sync_fills", return_value=0):
            parallel.clear_live_halt()
            state = {"prices": {"fg": 860.0}}
            bad = [
                {"品种": "玻璃", "动作": "拒绝", "目标手数": 3, "原因": "风控可开手数为0"},
                {"品种": "玻璃", "动作": "维持持仓", "目标手数": -1, "状态": "skip", "原因": "经理未给目标，维持持仓"},
                {"品种": "玻璃", "动作": "开多", "目标手数": 2, "状态": "rejected", "原因": "可用资金不足"},
            ]
            r3 = parallel.mirror_live(state, bad)
            check("拒绝/维持持仓/未成交不镜像到实盘", not r3.get("orders") and not r3.get("skipped") and backend.sends == 0, str(r3))
            orders = [{"品种": "玻璃", "目标手数": 3, "状态": "ok", "止损价": 856.0, "止盈价": 894.0, "原因": "t"}]
            r = parallel.mirror_live(state, orders)
            check("证据未全满实盘限1手", r["orders"] and r["orders"][0]["target"] == LIVE_MAX_LOTS_PRE_PROOF, str(r))
            sends0 = backend.sends
            flip = [{"品种": "玻璃", "动作": "反手", "目标手数": -1, "状态": "ok", "止损价": 864.0, "止盈价": 820.0, "原因": "PA反向反手"}]
            rf = parallel.mirror_live(state, flip)
            pos = parallel.live_broker().position("fg")
            check("反手镜像=先平旧仓再开新仓(2笔)", backend.sends == sends0 + 2 and pos is not None and pos.direction == "short" and abs(pos.volume) == 1,
                  f"sends={backend.sends - sends0} pos={pos}")
            _lb = parallel.live_broker()
            _lb.order("fg", 0, 859.0, reason="测试清理")
            _lb.save()
            # 一键停实盘 → 跳过，模拟盘订单不受影响
            parallel.set_live_halt("测试停实盘")
            r2 = parallel.mirror_live(state, orders)
            check("停实盘只跳过实盘", r2.get("skipped") == "测试停实盘", str(r2))
            sim_floor = risk.floor_equity()
            check("停实盘不改模拟盘底线", risk.floor_equity() == sim_floor)
            parallel.clear_live_halt()
            # 实盘独立底线：把实盘账户现金打到低于 LIVE_FLOOR → 触线停实盘
            lb = parallel.live_broker()
            lb.cash = LIVE_FLOOR - 100
            lb.save()
            parallel.live_risk_tick()
            check("实盘触独立底线一键停", parallel.live_halted() is not None, str(parallel.live_halted()))
            check("实盘停不影响模拟底线", risk.floor_equity() == sim_floor)
    finally:
        parallel.clear_live_halt()
        if halt_backup is not None:
            parallel.LIVE_HALT_PATH.write_text(halt_backup, encoding="utf-8")
        tmp.unlink(missing_ok=True)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()