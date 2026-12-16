"""周度资金曲线报告：检验模拟盘（我们的"测试网"）一整周经不经得起震荡。

从成交流水重建权益曲线，算最大回撤、净盈亏、胜率、止损次数、连亏、距保本线最近距离，
写入 state/weekly_report.md 并推 QQ。周五收盘后由看门狗触发，每周一次。
不接币安/Exness——国内期货模拟盘即测试网，将来接 CTP SimNow。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from workflow import notify
from workflow.risk import floor_equity, make_broker
from workflow.settings import STATE_DIR


def build() -> dict:
    broker = make_broker()
    cutoff = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")
    fills = [f for f in broker.fills if f.get("time", "") >= cutoff]
    equity = broker.initial_cash
    curve = [equity]
    daily = {}
    peak = equity
    max_dd = 0.0
    wins = losses = stops = 0
    consec = max_consec = 0
    for f in fills:
        equity += (f.get("pnl") or 0) - (f.get("fee") or 0)
        curve.append(equity)
        daily[(f.get("time") or "")[:10]] = equity
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak else 0)
        if (f.get("action") or "").startswith("close_"):
            if (f.get("pnl") or 0) > 0:
                wins += 1
                consec = 0
            else:
                losses += 1
                consec += 1
                max_consec = max(max_consec, consec)
            if f.get("reason") in ("stop_loss", "实时止损"):
                stops += 1
    closed = wins + losses
    from workflow import review

    rt7 = [t for t in review.real_trades() if (t["close_time"] or "") >= cutoff]
    win7 = [t["pnl"] for t in rt7 if t["pnl"] > 0]
    loss7 = [t["pnl"] for t in rt7 if t["pnl"] <= 0]
    avg_win = sum(win7) / len(win7) if win7 else 0.0
    avg_loss = sum(loss7) / len(loss7) if loss7 else 0.0
    volume = sum(f.get("volume") or 0 for f in fills)
    slippage = sum(f.get("slippage_cost") or 0 for f in fills)
    from workflow import market_data as md

    qs_metrics, report = {}, None
    from workflow import token_cost

    tc = token_cost.summary()
    if daily:
        import pandas as pd

        eq = pd.Series(daily).sort_index()
        eq.index = pd.to_datetime(eq.index)
        eq = eq.reindex(pd.date_range(eq.index[0], pd.Timestamp.now().normalize(), freq="B")).ffill()
        rets = eq.pct_change().dropna()
        try:
            import matplotlib

            matplotlib.use("Agg")
            import quantstats as qs

            qs_metrics = {
                "sharpe": round(float(qs.stats.sharpe(rets)), 3),
                "sortino": round(float(qs.stats.sortino(rets)), 3),
                "max_drawdown": round(float(qs.stats.max_drawdown(rets)), 4),
                "calmar": round(float(qs.stats.calmar(rets)), 3),
                "日胜率": round(float(qs.stats.win_rate(rets)), 3),
                "profit_factor": round(float(qs.stats.profit_factor(rets)), 3),
            }
            qs_metrics = {k: (None if isinstance(v, float) and v != v else v) for k, v in qs_metrics.items()}
            qs_metrics["样本交易日"] = int(len(rets))
            report = STATE_DIR / "quantstats_report.html"
            qs.reports.html(rets, output=str(report), benchmark=None, title="期货模拟盘 · 策略评估 tear sheet")
        except Exception as exc:  # noqa: BLE001
            qs_metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "window_days": 7,
        "fills": len(fills),
        "closed": closed,
        "win_rate": round(wins / closed * 100, 1) if closed else None,
        "avg_win": round(avg_win, 1),
        "avg_loss": round(avg_loss, 1),
        "payoff_ratio": round(avg_win / abs(avg_loss), 2) if avg_loss else None,
        "expectancy_per_trade": round(sum(t["pnl"] for t in rt7) / len(rt7), 1) if rt7 else None,
        "net_pnl": round(equity - broker.initial_cash, 1),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "stop_outs": stops,
        "max_consecutive_losses": max_consec,
        "min_equity": round(min(curve), 1),
        "floor": floor_equity(),
        "floor_breached": min(curve) <= floor_equity(),
        "end_equity": round(equity, 1),
        "slippage_total": round(slippage, 2),
        "slippage_per_lot": round(slippage / volume, 2) if volume else 0.0,
        "quote_latency_ms": round(md.quote_latency_ms(), 1),
        "quantstats": qs_metrics,
        "tear_sheet": str(report) if report and report.exists() else None,
        "token_total": tc["token_total"],
        "net_after_token": round(equity - broker.initial_cash - tc["token_total"], 1),
    }


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    marker = STATE_DIR / f"weekly_{datetime.now():%G%V}.done"
    if marker.exists():
        print("本周报告已生成，退出")
        return
    r = build()
    lines = [
        f"【期货模拟盘·周度资金曲线】{datetime.now():%Y-%m-%d}",
        f"近7天成交 {r['fills']} 笔（平仓 {r['closed']}），胜率 {r['win_rate'] if r['win_rate'] is not None else '—'}%",
        f"平均盈 {r['avg_win']:+.1f} / 平均亏 {r['avg_loss']:+.1f} 元，盈亏比 {r['payoff_ratio'] if r['payoff_ratio'] is not None else '—'}，单笔期望 {r['expectancy_per_trade'] if r['expectancy_per_trade'] is not None else '—'} 元",
        f"净盈亏 {r['net_pnl']:+.0f} 元，期末权益 {r['end_equity']:.0f} 元",
        f"最大回撤 {r['max_drawdown_pct']:.2f}%，止损 {r['stop_outs']} 次，最大连亏 {r['max_consecutive_losses']} 笔",
        f"期间最低权益 {r['min_equity']:.0f} 元，保本线 {r['floor']:.0f} 元，{'曾触及保本线' if r['floor_breached'] else '未触及保本线'}",
        f"滑点合计 {r['slippage_total']:.2f} 元（每手 {r['slippage_per_lot']:.2f}），最近报价接口延迟 {r['quote_latency_ms']:.0f}ms",
        f"token 成本累计 {r['token_total']:.2f} 元；扣除 token 后净盈亏 {r['net_after_token']:+.0f} 元",
        "结论：" + ("曲线经受住震荡，未破保本线" if not r["floor_breached"] and r["max_drawdown_pct"] < 10 else "曲线波动偏大或曾触保本线，需复盘风控参数"),
    ]
    text = "\n".join(lines)
    (STATE_DIR / "weekly_report.md").write_text(text + "\n", encoding="utf-8")
    (STATE_DIR / "weekly_report.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    notify.emit("weekly", text, r)
    marker.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()