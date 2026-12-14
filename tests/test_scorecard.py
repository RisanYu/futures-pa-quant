"""记分卡结算与奖惩阈值测试（用临时文件+mock，不碰真实库）。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import scorecard, store

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def main():
    tmp = Path(tempfile.mkdtemp()) / "sc.json"
    decisions = [
        {"id": 1, "code": "fg", "ts": "2026-12-10T10:00:00", "name": "玻璃"},
        {"id": 2, "code": "fg", "ts": "2026-12-10T11:00:00", "name": "玻璃"},
        {"id": 3, "code": "ma", "ts": "2026-12-10T10:00:00", "name": "甲醇"},
    ]
    evals = {
        1: {"status": "ok", "verdict": "盈利", "actual_pnl": 400.0, "traded": True},
        2: {"status": "ok", "verdict": "亏损", "actual_pnl": -300.0, "traded": True},
        3: {"status": "ok", "verdict": "躲过亏损", "hyp_pnl": -200.0, "traded": False},
    }
    with mock.patch.object(scorecard, "PATH", tmp), \
         mock.patch.object(store, "query", side_effect=lambda sql, params=(): decisions if "decisions" in sql else [{"s": 100.0}]), \
         mock.patch.object(scorecard.review, "evaluate", side_effect=lambda r, cache=None: evals[r["id"]]):
        sc = scorecard.refresh()
        check("盈利+2(400/200)", abs(scorecard.symbol_points("fg") - 1.0) < 0.01, scorecard.symbol_points("fg"))  # 2 + (-1) = 1
        check("躲过亏损+0.5", abs(scorecard.symbol_points("ma") - 0.5) < 0.01, scorecard.symbol_points("ma"))
        check("幂等不重复计分", abs(scorecard.refresh()["总分"] - sc["总分"]) < 0.01)
        # 奖惩阈值
        data = {"symbols": {"a": {"points": 3.0, "trades": 2, "skips": 0}, "b": {"points": -2.0, "trades": 3, "skips": 0},
                            "c": {"points": -3.0, "trades": 2, "skips": 0}}, "total_points": -2.0, "scored": []}
        tmp.write_text(__import__("json").dumps(data), encoding="utf-8")
        check("高分→升档bonus+1", scorecard.leverage_bonus("a") == 1)
        check("低分→压无杠杆bonus-1", scorecard.leverage_bonus("b") == -1)
        check("连续亏→暂停", scorecard.suspended("c"))
        check("summary含token效率", "token效率" in scorecard.summary())
    tmp.unlink(missing_ok=True)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()