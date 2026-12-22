"""因子独立信号源测试：阈值/方向/OOS通过门槛/开关。"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import workflow.settings as S
from workflow import nodes

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    tmp = Path(tempfile.mkdtemp())
    (tmp / "metrics_c.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
    (tmp / "metrics_cs.json").write_text(json.dumps({"passed": False}), encoding="utf-8")
    with patch.object(nodes, "ALPHA_WORK_DIR", tmp):
        ok = lambda code, pos: {"state": "ok", "position": pos}
        check("正pos≥0.3→long", nodes._factor_decision("c", {"c": ok("c", 0.5)})["direction"] == "long")
        check("负pos≤-0.3→short", nodes._factor_decision("c", {"c": ok("c", -0.35)})["direction"] == "short")
        check("|pos|<0.3→无信号", nodes._factor_decision("c", {"c": ok("c", 0.2)}) is None)
        check("OOS未通过→拒绝", nodes._factor_decision("cs", {"cs": ok("cs", 0.9)}) is None)
        check("state非ok→无信号", nodes._factor_decision("c", {"c": {"state": "no_model", "position": 0.9}}) is None)
        check("缺metrics→无信号", nodes._factor_decision("m", {"m": ok("m", 0.9)}) is None)
        with patch.object(S, "FACTOR_SOURCE_ENABLED", False):
            check("开关关闭→无信号", nodes._factor_decision("c", {"c": ok("c", 0.9)}) is None)
    print(f"=== factor_source {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()