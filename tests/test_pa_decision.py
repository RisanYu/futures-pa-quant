"""PA决策层回归(人工批准2026-12-22回升): 非解释层+可交易方向+置信≥60→PA优先候选；解释层/低置信→None走规则兜底。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import ablation, nodes
from workflow.settings import STATE_DIR

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    pa = {"direction": "long", "order_type": "市价单", "trade_confidence": 72, "stop_loss": 2400, "take_profit": 2500, "reasoning": "看涨"}
    check("信号层+置信72+市价→PA优先", nodes._pa_overrides(pa, "signal") is not None)
    check("解释层→不夺决策", nodes._pa_overrides(pa, "explanation") is None)
    check("置信低于60→走规则兜底", nodes._pa_overrides({**pa, "trade_confidence": 55}, "signal") is None)
    check("PA不下单→None", nodes._pa_overrides({**pa, "order_type": "不下单"}, "signal") is None)
    check("PA报错→None", nodes._pa_overrides({**pa, "error": "x"}, "signal") is None)
    role = json.loads((STATE_DIR / "llm_role.json").read_text(encoding="utf-8"))
    check("角色文件为signal且带人工标记", role.get("role") == "signal" and bool(role.get("human")))
    check("当前有效角色=signal", ablation.effective_role() == "signal")
    print(f"=== pa_decision {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
