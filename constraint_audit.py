"""约束链审计：逐层量化"限制赚钱的门槛"，区分证据支撑/安全锁/结构性限制。

只读：信号源→摩擦门槛→风控墙→记分卡→缺口保护→执行节奏→出场规则→凯利尺度。
用法：python constraint_audit.py
"""
from __future__ import annotations

import json
import re
from datetime import datetime

from workflow import ablation, store
from workflow.risk import BY_CODE, make_broker, position_limits, risk_budget, gap_unsafe, floor_equity
from workflow.settings import (
    CASH_RESERVE_PCT, MAX_LOTS, MAX_NOTIONAL_LEVERAGE, MIN_REWARD_RISK,
    MIN_TARGET_FRICTION_MULT, PER_TRADE_RISK_CAP_PCT, STATE_DIR, VOL_BAND_HIGH, VOL_BAND_LOW,
)
from workflow import market_data as md


def main() -> None:
    b = make_broker()
    prices = md.live_prices(list(BY_CODE))
    eq = b.equity(prices)
    print(f"=== 约束链审计 {datetime.now():%Y-%m-%d %H:%M} 权益{eq:.0f} 保本线{floor_equity():.0f} 风险预算{risk_budget(eq):.0f} ===")

    print("\n[1] 信号层（波动率带+MA20趋势）：离线证据支撑，不是该拆的门槛")
    tail = json.loads((STATE_DIR / "study_tail.json").read_text(encoding="utf-8"))
    t1, t2 = tail.get("T1", {}), tail.get("T2", {})
    print(f"    不带波动率带 每笔均{t1.get('base_mean')}元 vs 带内 每笔均{t2.get('base_mean')}元 → 带外是负期望来源，拆带=放负期望进来")

    print("\n[2] 逐品种当前拦截 cascade（信号→摩擦→风控墙→记分卡→缺口）")
    from workflow import scorecard
    for code in BY_CODE:
        px = prices.get(code)
        if not px:
            continue
        sig = ablation.baseline_tail(code, store.load_candles(code, "D1"))
        if not sig.get("direction"):
            print(f"    {code:3} 信号层拒: {sig.get('reason')}")
            continue
        sign = 1 if sig["direction"] == "long" else -1
        stop = sig.get("stop")
        risk = abs(px - stop) * b.instruments[code].multiplier
        friction = b.round_trip_cost(code, px)["amount"]
        gate = risk >= MIN_TARGET_FRICTION_MULT * friction
        lim = position_limits(b, code, px, stop, eq, prices)
        susp = scorecard.suspended(code)
        gap = gap_unsafe(code, px, eq)
        blocks = []
        if not gate:
            blocks.append(f"摩擦门槛(风险{risk:.0f}<{MIN_TARGET_FRICTION_MULT}×摩擦{friction:.0f})")
        if lim["max_lots"] < 1:
            blocks.append("风控墙0手:" + (lim.get("reason") or "")[:40])
        if susp:
            blocks.append("记分卡暂停")
        if gap:
            blocks.append("缺口不安全仅日内")
        print(f"    {code:3} {sig['direction']:5} 风险{risk:5.0f} 摩擦{friction:4.0f} 可开{lim['max_lots']}手 " + ("；".join(blocks) if blocks else "→ 可入场"))

    print("\n[3] 资金墙常量（当前权益下谁绑定）")
    print(f"    单笔帽{PER_TRADE_RISK_CAP_PCT:.0%}={eq * PER_TRADE_RISK_CAP_PCT:.0f}元 名义上限{MAX_NOTIONAL_LEVERAGE:g}倍={eq * MAX_NOTIONAL_LEVERAGE:.0f}元 现金储备{CASH_RESERVE_PCT:.0%}={eq * CASH_RESERVE_PCT:.0f}元 总手数帽{MAX_LOTS}")
    print(f"    可用保证金额度={b.cash - CASH_RESERVE_PCT * eq:.0f}元")

    print("\n[4] 执行节奏：节流跳过次数（近7天session日志）")
    log = (STATE_DIR / "session.log").read_text(encoding="utf-8", errors="replace")
    skips = len(re.findall(r"节流：跳过本轮", log))
    fast = len(re.findall(r"开盘快速通道", log))
    print(f"    节流跳过 {skips} 次；开盘快速通道 {fast} 次")

    print("\n[5] 出场规则：移动止损被证伪(B8增益为负)、尾巴单无目标+40天时间止损=赢家最多拿40天")
    print(f"    摩擦门槛常量 R/R>={MIN_REWARD_RISK} 目标>={MIN_TARGET_FRICTION_MULT}×摩擦（非尾巴单）")

    print("\n[6] 凯利尺度（结构性，最硬的限制）")
    sd = t2.get("base_sd") or 0
    mean = t2.get("base_mean") or 0
    if sd:
        for cap in (5000, 10000, 20000, 50000):
            f_star = mean * cap / (sd * sd)
            m = mean / cap
            s = sd / cap
            g1 = m - s * s / 2  # 1手时的每笔几何增长
            print(f"    权益{cap:6}: 凯利最优{f_star:.2f}手 → 最小1手{'超凯利%.1f倍' % (1 / f_star) if f_star < 1 else '不足凯利'}；1手几何{g1:+.2%}/笔 → 月化{g1 * 0.324 * 20:+.1%}")
        g_star = (mean / sd) ** 2 / 2
        print(f"    凯利上限几何≈{g_star:.2%}/笔 ×0.324笔/天 ×20天 ≈ 月化{g_star * 0.324 * 20:.1%}（与本金无关，提高只能靠夏普）")

    print("\n[7] 约束层 EV 贡献（双背景 Shapley，离线 study_gates.py）")
    gp = STATE_DIR / "study_gates.json"
    if gp.exists():
        g = json.loads(gp.read_text(encoding="utf-8"))
        print(f"    全关{g['base_ev']}元/采样 → 全开{g['full_ev']}元/采样（{g['n']}采样）")
        for k, v in g["shapley"].items():
            print(f"    {k:8} {v:+8.2f} 元/采样")
        print(f"    可加性残差{g['additivity_gap']}；5000可开品种 {','.join(g['affordable_codes'])}")
    else:
        print("    未跑 study_gates.py，先运行生成 state/study_gates.json")

    print("\n[8] 实盘锁：证据未全满限1手；程序化报备guard；独立保本线10%棘轮")
    ev = json.loads((STATE_DIR / "profit_evidence.json").read_text(encoding="utf-8"))
    print(f"    判定={ev['判定']} 组合门槛={ev.get('组合门槛')}")


if __name__ == "__main__":
    main()