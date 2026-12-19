"""熔断移除后的经理行为测试：无候选无持仓跳过LLM；LLM失败规则经理接管；门槛仍硬校验。

只读真实库/账户，不写状态；broker 用 stub 隔离持仓假设。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import nodes
from workflow.risk import make_broker

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    real = make_broker()
    stub = SimpleNamespace(positions=[], cash=real.cash, instruments=real.instruments,
                           max_lots=real.max_lots, equity=real.equity,
                           round_trip_cost=real.round_trip_cost, required_margin=real.required_margin)
    lv = nodes.sr_scan({})
    state = {"prices": {}, "pa_mode": "盘中15分钟", "levels": lv["levels"], "levels_intraday": lv["levels_intraday"],
             "long_candidates": [], "short_candidates": []}
    with patch.object(nodes, "_broker", return_value=stub), \
         patch.object(nodes, "build_llm", side_effect=RuntimeError("模拟DS故障")):
        out = nodes.portfolio(state)
        check("无候选无持仓也跑经理(token不省)→DS故障时规则接管", "规则经理接管" in out["plan"]["summary"])

    from workflow import market_data as md
    prices = md.live_prices(["fg"])
    state["prices"] = prices
    cand = {"品种": "玻璃", "风控可开手数": 1, "摩擦门槛": "通过", "入场精修": {"盈亏比": 2.0},
            "路径规划": {"建议": "限价入场"}}
    groups = {"做多候选": [cand], "做空候选": []}
    with patch.object(nodes, "_broker", return_value=stub):
        plan = nodes._rule_manager(state, stub, prices, groups)["plan"]
        check("规则经理产出计划或明确拒绝", plan["targets"] or plan["pending"] or "规则经理" in plan["summary"])
        check("规则经理零token", plan["usage"]["total_tokens"] == 0)
        bad = {**cand, "摩擦门槛": "盈亏比 1.00 < 1.5"}
        plan2 = nodes._rule_manager(state, stub, prices, {"做多候选": [bad], "做空候选": []})["plan"]
        check("门槛未过仍被硬拒", not plan2["targets"] and not plan2["pending"])
        with patch.object(nodes, "build_llm", side_effect=RuntimeError("模拟DS故障")):
            state["long_candidates"] = [cand]
            out3 = nodes.portfolio(state)
            check("DS失败→规则经理接管而非停摆", "规则经理接管" in out3["plan"]["summary"] and not out3["plan"].get("halt"))
        with patch.object(nodes, "build_llm", side_effect=AssertionError("开盘快速通道不应调LLM")):
            state["open_fast"] = True
            out4 = nodes.portfolio(state)
            check("开盘快速通道跳过经理LLM", "开盘快速通道" in out4["plan"]["summary"] and out4["plan"]["usage"]["total_tokens"] == 0)
            state.pop("open_fast")
    import inspect

    import run_session

    src = inspect.getsource(run_session.main)
    check("时段首轮标记opening并传open_fast", "opening = not was_in_session" in src and "open_fast=opening" in src)
    print(f"=== manager_fallback {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()