"""执行层状态机补充覆盖：部分成交/流控退避/平今切换/资金不足降手/重挂上限/幽灵单/在途锁。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import executor
from workflow.executor import ExecParams, OrderIntent, execute_with_protection

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


class Clock(executor.Clock):
    def __init__(self): self.t = 0.0
    def time(self): return self.t
    def sleep(self, s): self.t += s


class Backend:
    def __init__(self, script):
        self.script = list(script)  # 每次 send 后的状态序列
        self.sends = 0
        self.cancels = 0
        self.price = 100.0
        self.state = {"status": "pending"}
        self.afford = 99
    def connected(self): return True
    def market_price(self, s): return self.price
    def send_limit(self, i, p):
        self.sends += 1
        self.state = self.script[min(self.sends - 1, len(self.script) - 1)]
        return f"o{self.sends}"
    def order_state(self, o): return dict(self.state)
    def cancel(self, o): self.cancels += 1; self.state = {"status": "cancelled"}; return True
    def affordable_volume(self, i, p): return self.afford
    def reconcile(self): pass


def intent(**kw):
    base = dict(symbol="fg", direction="long", offset="open", volume=2, ref_price=100.0)
    base.update(kw)
    return OrderIntent(**base)


def main():
    b = Backend([{"status": "partial", "filled_volume": 1, "avg_price": 100.0}])
    r = execute_with_protection(b, intent(), ExecParams(), Clock())
    check("部分成交回报", r.status == "partial" and r.filled_volume == 1, f"{r.status}/{r.filled_volume}")

    b = Backend([{"status": "rejected", "error": "流量控制过于频繁"}, {"status": "filled", "filled_volume": 2, "avg_price": 100.0}])
    r = execute_with_protection(b, intent(), ExecParams(max_retries=2), Clock())
    check("流控退避后重试成交", r.status == "filled" and b.sends == 2, f"sends={b.sends}")

    b = Backend([{"status": "rejected", "error": "平今仓受限"}, {"status": "filled", "filled_volume": 2, "avg_price": 100.0}])
    r = execute_with_protection(b, intent(offset="close_today"), ExecParams(), Clock())
    check("平今受限改平昨", r.status == "filled" and any("switch_to_close_yesterday" in a for a in r.actions), str(r.actions))

    b = Backend([{"status": "rejected", "error": "资金不足"}, {"status": "filled", "filled_volume": 1, "avg_price": 100.0}])
    b.afford = 1
    r = execute_with_protection(b, intent(volume=2), ExecParams(), Clock())
    check("资金不足降手数", r.status == "filled" and any("reduce_volume" in a for a in r.actions), str(r.actions))

    class Jump(Backend):
        def market_price(self, s):
            self.price += 5.0
            return self.price
    b = Jump([{"status": "pending"}])
    r = execute_with_protection(b, intent(), ExecParams(fill_timeout=1, max_chase=2), Clock())
    check("重挂上限后放弃", r.status == "abandoned" and b.sends == 3, f"sends={b.sends}")

    b = Backend([{"status": "submitting"}])
    r = execute_with_protection(b, intent(), ExecParams(fill_timeout=1), Clock())
    check("无回执不补单", r.status == "abandoned" and b.sends == 1 and any("ghost_safe" in a for a in r.actions), str(r.actions))

    executor._INFLIGHT["fg"] = "x"
    b = Backend([{"status": "filled", "filled_volume": 2}])
    r = execute_with_protection(b, intent(), ExecParams(), Clock())
    check("在途锁拒重复", r.status == "halted" and b.sends == 0 and "duplicate_blocked" in r.actions)
    executor._INFLIGHT.pop("fg", None)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败:", failed)
        sys.exit(1)


if __name__ == "__main__":
    main()