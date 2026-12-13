"""LLM 角色开关：explanation 时候选来自规则基线（PA 仅解释）；signal 时候选只来自 PA。"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from workflow import ablation, nodes, store
from workflow.settings import DATA_DIR, STATE_DIR, UNIVERSE

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def main():
    prices = {v.code: float(pd.read_parquet(DATA_DIR / f"{v.code}_D1.parquet").close.iloc[-1]) for v in UNIVERSE}
    now = datetime.now().isoformat(timespec="seconds")
    state = {
        "prices": prices, "signals": {}, "levels": {}, "pa_mode": "收盘日线",
        "pa_decisions": {"fg": {"direction": None, "order_type": "不下单", "trade_confidence": 50,
                               "reasoning": "PA观望", "analyzed_at": now}},
    }
    role_path = STATE_DIR / "llm_role.json"
    backup = role_path.read_text(encoding="utf-8") if role_path.exists() else None
    fake_base = {"direction": "long", "order_type": "市价单", "stop": prices["fg"] * 0.98,
                 "target": prices["fg"] * 1.03, "reason": "测试基线"}
    try:
        role_path.write_text(json.dumps({"role": "explanation"}), encoding="utf-8")
        with mock.patch.object(ablation, "baseline_decision", return_value=fake_base):
            cands = nodes._screen(state, "long")
        check("explanation: PA观望仍出基线候选", any(c["品种"] == "玻璃" for c in cands), f"n={len(cands)}")
        check("explanation: 候选标注基线+LLM解释", any("基线" in (c.get("分析师理由") or "") for c in cands))
        role_path.write_text(json.dumps({"role": "signal"}), encoding="utf-8")
        with mock.patch.object(ablation, "baseline_decision", return_value=fake_base):
            cands = nodes._screen(state, "long")
        check("signal: PA观望无候选", not cands, f"n={len(cands)}")
    finally:
        if backup is None:
            role_path.unlink(missing_ok=True)
        else:
            role_path.write_text(backup, encoding="utf-8")
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()