"""基准对照数据与接口完整性：H20269 披露口径 json + 权益曲线重建 + 归一化插值。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard import server

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    bm = server._benchmark()
    check("基准json可读", "error" not in bm)
    check("含来源与口径", bool(bm.get("source")) and bool(bm.get("caliber")))
    check("含局限声明", len(bm.get("caveats") or []) >= 2)
    monthly = bm.get("official_monthly_cum") or []
    check("月度序列>=60点", len(monthly) >= 60)
    dates = [d for d, _ in monthly]
    check("日期严格递增", dates == sorted(dates) and len(set(dates)) == len(dates))
    check("累计值有限", all(isinstance(c, (int, float)) and -1 < c < 10 for _, c in monthly))
    check("首点为0", monthly[0][1] == 0.0)
    check("年化与回撤在合理区间", 0 < bm["stats"]["cagr"] < 0.5 and -0.6 < bm["stats"]["max_drawdown"] < 0)

    cur = server._equity_curve()
    pts = cur.get("points") or []
    check("权益曲线含初始资金", cur.get("initial", 0) > 0)
    check("权益点按日排序", [p["d"] for p in pts] == sorted(p["d"] for p in pts))
    check("权益点数值有限", all(isinstance(p["v"], (int, float)) and p["v"] > 0 for p in pts))

    # 归一化插值：与前端同口径（线性插值月度累计→净值）
    from datetime import datetime

    ep = lambda d: datetime.strptime(d, "%Y-%m-%d").timestamp()
    mv = [(ep(d), 1 + c) for d, c in monthly]
    def interp(t):
        if t <= mv[0][0]:
            return mv[0][1]
        for i in range(1, len(mv)):
            if t <= mv[i][0]:
                t0, v0 = mv[i - 1]
                t1, v1 = mv[i]
                return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
        return mv[-1][1]
    mid = (mv[10][0] + mv[11][0]) / 2
    check("插值落在两端之间", min(mv[10][1], mv[11][1]) - 1e-9 <= interp(mid) <= max(mv[10][1], mv[11][1]) + 1e-9)
    check("区间外取端点", interp(mv[0][0] - 1) == mv[0][1] and interp(mv[-1][0] + 1) == mv[-1][1])
    print(f"=== benchmark {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()