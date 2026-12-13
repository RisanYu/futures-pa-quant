"""执行层故障注入测试：断连 / 拒单 / 滑点。运行：python tests/test_executor.py"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow.executor import ExecParams, OrderIntent, execute_with_protection


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class ScriptedBackend:
    def __init__(self, outcomes, connected=True, price_path=None, afford=None):
        self.outcomes = list(outcomes)
        self.i = 0
        self.orders = {}
        self.cancels = []
        self._connected = connected
        self.price = 2900.0
        self.price_path = list(price_path or [])
        self.pi = 0
        self.afford = afford
        self.clock = None

    def connected(self):
        return self._connected

    def market_price(self, symbol):
        return self.price

    def send_limit(self, intent, price):
        oid = f"o{self.i}"
        spec = self.outcomes[self.i] if self.i < len(self.outcomes) else {"fill_after": 1}
        self.i += 1
        self.orders[oid] = {"spec": spec, "calls": 0, "status": "pending", "filled_volume": 0, "avg_price": None, "error": "", "price": price, "volume": intent.volume}
        return oid

    def order_state(self, oid):
        self.clock.sleep(1)
        if self.pi < len(self.price_path):
            self.price = self.price_path[self.pi]
            self.pi += 1
        rec = self.orders[oid]
        rec["calls"] += 1
        spec = rec["spec"]
        if "reject" in spec and rec["calls"] >= spec.get("reject_after", 1):
            rec["status"] = "rejected"
            rec["error"] = spec["reject"]
        elif rec["calls"] >= spec.get("fill_after", 10**9):
            rec["status"] = "filled"
            rec["filled_volume"] = rec["volume"]
            rec["avg_price"] = rec["price"]
        return {k: rec[k] for k in ("status", "filled_volume", "avg_price", "error")}

    def cancel(self, oid):
        self.cancels.append(oid)
        self.orders[oid]["status"] = "cancelled"
        return True

    def affordable_volume(self, intent, price):
        return self.afford if self.afford is not None else intent.volume


def intent(**kw):
    base = dict(symbol="m", direction="long", offset="open", volume=1, ref_price=2900.0)
    base.update(kw)
    return OrderIntent(**base)


def run(name, backend, it, params=None, expect_status=None, expect_action=None):
    clock = FakeClock()
    backend.clock = clock
    result = execute_with_protection(backend, it, params or ExecParams(), clock=clock)
    ok = True
    if expect_status and result.status != expect_status:
        ok = False
    if expect_action and not any(expect_action in a for a in result.actions):
        ok = False
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: status={result.status} actions={result.actions} err={result.error}")
    return ok


def main():
    results = []
    results.append(run("正常成交", ScriptedBackend([{"fill_after": 2}]), intent(), expect_status="filled"))
    results.append(run("断连进入HALTED并入队", ScriptedBackend([], connected=False), intent(), expect_status="halted", expect_action="queue_until_reconnect"))
    results.append(run("资金不足降手数后成交", ScriptedBackend([{"reject": "资金不足"}, {"fill_after": 1}], afford=1), intent(volume=2), expect_status="filled", expect_action="reduce_volume"))
    results.append(run("资金不足且买不起则放弃", ScriptedBackend([{"reject": "资金不足"}], afford=0), intent(), expect_status="rejected", expect_action="skip_insufficient_fund"))
    results.append(run("平今受限改平昨后成交", ScriptedBackend([{"reject": "平今仓受限"}, {"fill_after": 1}]), intent(offset="close_today"), expect_status="filled", expect_action="switch_to_close_yesterday"))
    results.append(run("流控退避重试后成交", ScriptedBackend([{"reject": "流量控制"}, {"fill_after": 1}]), intent(), expect_status="filled", expect_action="backoff_retry"))
    results.append(run("滑点超容忍撤单重挂后成交", ScriptedBackend([{"fill_after": 999}, {"fill_after": 1}], price_path=[2900, 2900, 2900, 2900, 2910]), intent(), expect_status="filled", expect_action="cancel_requote"))
    results.append(run("重挂次数用尽放弃", ScriptedBackend([{"fill_after": 999}] * 3, price_path=[2910] * 30), intent(), params=ExecParams(max_chase=1), expect_status="abandoned", expect_action="cancel_abandon"))
    print(f"\n{sum(results)}/{len(results)} 通过")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
