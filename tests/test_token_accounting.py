"""Token 记账回归：无新K线复用上轮 PA 结论时本轮没有 API 调用，usage 必须清零。

否则 run_workflow._usage_totals 会把上一轮的消耗再记一遍（2026-12-23 账本 63.7 元 vs 平台实付 32 元）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import pa_bridge

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    prev = SimpleNamespace(
        stage2_decision={
            "decision": {
                "order_type": "限价单", "order_direction": "做空", "entry_price": 2143.0,
                "stop_loss_price": 2160.0, "take_profit_price": 2138.0,
                "trade_confidence": 50, "diagnosis_confidence": 56, "estimated_win_rate": 40,
                "reasoning": "x",
            },
            "diagnosis_summary": "s",
        },
        exception=None,
        usage_total={"prompt_tokens": 196278, "cached_prompt_tokens": 125824,
                     "completion_tokens": 10339, "total_tokens": 206617},
    )
    d = pa_bridge._reused_decision("c", "玉米", prev, 1798008300000)
    check("复用标记为reuse", d.mode == "reuse")
    check("复用不携带usage(不重复计费)", d.usage == {})
    check("复用仍保留上轮决策", d.direction == "short" and d.entry_price == 2143.0 and d.stop_loss == 2160.0)
    check("复用仍带上轮理由", d.reasoning == "x")
    print(f"=== token_accounting {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
