"""运行期货智能体工作流：python run_workflow.py [--train-steps N]"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import warnings
from datetime import datetime

warnings.filterwarnings("ignore", category=SyntaxWarning)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "httpcore", "openai", "urllib3", "akshare"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

from workflow.graph import build_graph
from workflow.settings import STATE_DIR

NODE_LABELS = {
    "load_data": "加载行情数据",
    "sr_scan": "扫描支撑阻力位",
    "alpha_signal": "计算因子信号",
    "pa_analysis": "智能体逐品种分析",
    "long_screen": "做多工作流：筛选做多候选",
    "short_screen": "做空工作流：筛选做空候选",
    "portfolio": "交易经理决策",
    "execute": "风控与模拟下单",
}

FILL_LABELS = {"open_long": "开多", "open_short": "开空", "close_long": "平多", "close_short": "平空"}


def _names(candidates: list) -> str:
    return "、".join(f"{item['品种']}（{'，'.join(item['依据'])}）" for item in candidates) or "无"


def _usage_totals(result: dict) -> tuple[int, int, int]:
    prompt = completion = cached = 0
    for decision in (result.get("pa_decisions") or {}).values():
        usage = decision.get("usage") or {}
        prompt += usage.get("prompt_tokens", 0)
        completion += usage.get("completion_tokens", 0)
        cached += usage.get("cached_prompt_tokens", 0)
    manager = (result.get("plan") or {}).get("usage") or {}
    return prompt + manager.get("input_tokens", 0), completion + manager.get("output_tokens", 0), cached


def _cost_estimate(prompt: int, completion: int, cached: int) -> tuple[float, bool]:
    """按 deepseek-flash 官方分时单价估算，单位元。"""
    now = datetime.now()
    peak = now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18)
    miss, hit, out = (2.0, 0.04, 8.0) if peak else (1.0, 0.02, 4.0)
    return ((prompt - cached) * miss + cached * hit + completion * out) / 1_000_000, peak


def print_report(result: dict) -> None:
    print()
    print("=" * 64)
    print(f"运行日期：{result.get('date', '?')}（{result.get('pa_mode', '收盘日线')}，价格来源：{result.get('price_source', '日线收盘价')}）")

    print("\n【因子信号】")
    for code, signal in (result.get("signals") or {}).items():
        if signal.get("state") == "ok":
            print(f"  {code}: {signal.get('direction')} 强度 {signal.get('strength')} 模型得分 {signal.get('best_score'):.3f}")
        else:
            print(f"  {code}: {signal.get('state')} {signal.get('message') or ''}")

    print("\n【智能体分析】")
    for code, decision in (result.get("pa_decisions") or {}).items():
        if decision.get("error"):
            print(f"  {decision['name']}: 分析失败 {decision['error']}")
        elif decision.get("direction"):
            print(
                f"  {decision['name']}: {decision['order_type']} "
                f"{'做多' if decision['direction'] == 'long' else '做空'} "
                f"信心 {decision['trade_confidence']} 止损 {decision['stop_loss']} 止盈 {decision['take_profit']}"
            )
        else:
            print(f"  {decision['name']}: {decision['order_type']}（信心 {decision['trade_confidence']}）")

    print(f"\n【做多候选】{_names(result.get('long_candidates') or [])}")
    print(f"【做空候选】{_names(result.get('short_candidates') or [])}")

    plan = result.get("plan") or {}
    print(f"\n【交易经理】{plan.get('summary', '')}")

    print("\n【模拟盘下单】")
    orders = result.get("orders") or []
    if not orders:
        print("  本轮没有调整持仓")
    for order in orders:
        fills = "、".join(f"{FILL_LABELS.get(f['action'], f['action'])} {f['volume']} 手 @ {f['price']}" for f in order.get("成交") or []) or "无成交"
        levels = f"止损 {order['止损价']} 止盈 {order['止盈价']}" if order.get("止损价") else ""
        print(
            f"  {order['品种']}: {order['动作']} 目标 {order.get('目标手数')} 手 | "
            f"{order.get('原因') or ''} {order.get('说明', '')} | {levels} | {fills}"
        )

    account = result.get("account") or {}
    print("\n【模拟账户】")
    print(f"  权益 {account.get('权益')} 元，可用资金 {account.get('可用资金')} 元，累计盈亏 {account.get('累计盈亏')} 元")
    if account.get("保本线") is not None:
        print(f"  保本线 {account['保本线']} 元，距保本线 {account['距保本线']} 元；名义市值 {account.get('名义市值')} 元，杠杆 {account.get('杠杆倍数')} 倍")
    positions = account.get("持仓") or []
    if positions:
        for pos in positions:
            print(f"  持仓：{pos['品种']} {pos['方向']} {pos['手数']} 手，开仓价 {pos['开仓价']}，止损 {pos['止损价']}，止盈 {pos['止盈价']}")
    else:
        print("  当前空仓")
    for fill in account.get("止损止盈触发") or []:
        print(f"  触发{fill['reason']}：{fill['symbol']} {fill['volume']} 手 @ {fill['price']}，盈亏 {fill['pnl']:.0f} 元")
    friction = account.get("摩擦成本") or {}
    if friction:
        print(f"  已付出的摩擦成本：手续费 {friction['fee']:.2f} 元，滑点 {friction['slippage']:.2f} 元，token {friction.get('token', 0):.2f} 元，合计 {friction['total']:.2f} 元（已从盈亏中扣除）")
    prompt, completion, cached = _usage_totals(result)
    if prompt or completion:
        cost, peak = _cost_estimate(prompt, completion, cached)
        print(f"  本轮 token：输入 {prompt:,}（缓存命中 {cached:,}），输出 {completion:,}；按官方分时单价估算约 {cost:.2f} 元（{'高峰' if peak else '空闲'}时段）")
    print("=" * 64)


def main() -> None:
    parser = argparse.ArgumentParser(description="期货智能体工作流：识别支撑阻力位、挖掘因子信号、智能体分析，并在模拟盘下单")
    parser.add_argument("--train-steps", type=int, help="用指定步数重新训练全部品种的因子模型（耗时较长）")
    parser.add_argument("--intraday", action="store_true", help="盘中模式：只分析少数品种，使用 15 分钟 K 线")
    parser.add_argument("--pa-max", type=int, help="盘中模式每次最多分析几个品种")
    parser.add_argument("--open-fast", action="store_true", help="开盘快速通道：本轮跳过PA/经理LLM，用规则信号+规则经理，闸门不变")
    args = parser.parse_args()

    result: dict = {}
    graph = build_graph(args.train_steps, intraday=args.intraday, pa_max=args.pa_max)
    initial = {"open_fast": True} if args.open_fast else {}
    for update in graph.stream(initial, config={"run_name": "期货智能体工作流（盘中）" if args.intraday else "期货智能体工作流"}, stream_mode="updates"):
        for node, value in update.items():
            print(f"[完成] {NODE_LABELS.get(node, node)}")
            result.update(value or {})

    print_report(result)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "last_run.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n完整结果已保存到 {STATE_DIR / 'last_run.json'}")

    from workflow import token_cost

    prompt, completion, cached = _usage_totals(result)
    token_cost.record_cycle(prompt, completion, cached, "workflow")

    from workflow import notify

    notify.emit("analysis", notify.format_analysis(result), {"date": result.get("date"), "orders": result.get("orders")})
    if not args.intraday:
        notify.emit("daily", notify.format_pnl())


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    main()
