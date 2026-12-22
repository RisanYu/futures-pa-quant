"""PA反向反手测试(人工要求2026-12-22 玉米早盘反例): 持空+PA高置信多头候选过门槛→反手多1手；低置信/非PA/被拒→不反手。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import nodes

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    def cand(**kw):
        base = {"品种": "玉米", "信号源": "pa", "分析师交易信心": 65, "风控可开手数": 1, "摩擦门槛": "通过",
                "入场精修": {"盈亏比": 2.0}, "分析师止损价": 2140.0, "分析师止盈价": 2170.0, "分析师理由": "看涨"}
        base.update(kw)
        return base

    st = lambda cands: {"long_candidates": cands, "short_candidates": []}
    r = nodes._pa_flip(st([cand()]), "c", -1, True, False, 2148.0)
    check("持空+PA多65→反手多1手", r and r["lots"] == 1 and "反手" in r["reason"])
    check("低置信59→不反手", nodes._pa_flip(st([cand(分析师交易信心=59)]), "c", -1, True, False, 2148.0) is None)
    check("非PA源→不反手", nodes._pa_flip(st([cand(信号源="tail")]), "c", -1, True, False, 2148.0) is None)
    check("高波动禁止→不反手", nodes._pa_flip(st([cand()]), "c", -1, False, False, 2148.0) is None)
    check("熔断halt→不反手", nodes._pa_flip(st([cand()]), "c", -1, True, True, 2148.0) is None)
    check("入场精修被拒→不反手", nodes._pa_flip(st([cand(入场精修={"拒绝": "RR不足"})]), "c", -1, True, False, 2148.0) is None)
    check("持多+short侧PA空→反手空1手", nodes._pa_flip({"long_candidates": [], "short_candidates": [cand(分析师止损价=2160.0)]}, "c", 1, True, False, 2150.0)["lots"] == -1)
    check("无持仓→None", nodes._pa_flip(st([cand()]), "c", 0, True, False, 2148.0) is None)
    print(f"=== pa_reversal {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
