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
        with mock.patch.object(ablation, "baseline_decision", return_value=fake_base), \
             mock.patch.object(ablation, "baseline_tail", return_value={**fake_base, "target": None}):
            cands = nodes._screen(state, "long")
        check("explanation: PA观望仍出基线候选", any(c["品种"] == "玻璃" for c in cands), f"n={len(cands)}")
        check("explanation: 候选标注基线+LLM解释", any("基线" in (c.get("分析师理由") or "") for c in cands))
        role_path.write_text(json.dumps({"role": "signal"}), encoding="utf-8")
        with mock.patch.object(ablation, "baseline_decision", return_value=fake_base),              mock.patch.object(ablation, "baseline_tail", return_value={**fake_base, "target": None}):
            cands = nodes._screen(state, "long")
        check("signal(混合): PA观望时规则源兜底仍出候选", bool(cands), f"n={len(cands)}")
        # 单向棘轮：已降级后即使 edge>0 也不自动回升
        role_path.write_text(json.dumps({"role": "explanation"}), encoding="utf-8")
        with mock.patch.object(ablation, "edge_stats", return_value={"配对场景数": 40, "平均edge": 5.0,
                                                                    "LLM平均盈亏": 5, "基线平均盈亏": 0, "edge为正比例": 80}):
            rec = ablation.llm_role_recommendation()
        check("单向: 降级后edge>0不自动回升", rec["role"] == "explanation", rec["reason"][:30])
        # 阈值锁定：env 不能热改常量
        import os
        os.environ["QUANT_ABLATION_MIN_PAIRS"] = "5"
        check("阈值锁定: env不改常量", ablation.ABLATION_MIN_PAIRS == 30 and ablation.ABLATION_EDGE_MAX == 0.0)
        os.environ.pop("QUANT_ABLATION_MIN_PAIRS", None)
        # 人工回升留审计
        audit = STATE_DIR / "llm_role_audit.jsonl"
        aback = audit.read_text(encoding="utf-8") if audit.exists() else None
        ablation.human_promote("tester", "单元测试批准")
        check("人工回升生效", ablation.effective_role() == "signal")
        lines = audit.read_text(encoding="utf-8").splitlines() if audit.exists() else []
        check("审计留痕(谁/何时/改前/改后)", bool(lines) and json.loads(lines[-1])["actor"] == "tester"
              and json.loads(lines[-1])["from"] == "explanation" and json.loads(lines[-1])["to"] == "signal")
        if aback is None:
            audit.unlink(missing_ok=True)
        else:
            audit.write_text(aback, encoding="utf-8")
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