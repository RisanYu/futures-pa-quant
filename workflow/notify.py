"""消息通知接口：供 QQ 机器人等外部程序对接。

两种对接方式：
  推：在 state/notify_config.json 里启用并填写 webhook_url，本模块 POST JSON。
  拉：读取 state/notify_outbox.jsonl，或调用监控服务的 /api/message 接口。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import requests

from . import market_data as md
from .risk import floor_equity, make_broker, notional_value
from .settings import DATA_DIR, PAPER_ACCOUNT_PATH, STATE_DIR, UNIVERSE

NAMES = {v.code: v.name for v in UNIVERSE}
CONFIG_PATH = STATE_DIR / "notify_config.json"
OUTBOX_PATH = STATE_DIR / "notify_outbox.jsonl"
# Harness 的 QQ 智能体工作目录：把推送内容放这里，它就能读到并一起分析
HARNESS_DIR = Path.home() / ".dsh-qqbot" / "workspace" / "quant_workflow"
HARNESS_OPINION = HARNESS_DIR / "harness_opinion.md"
DIRECTION = {"long": "多", "short": "空"}


def publish_to_harness(record: dict) -> None:
    """把消息同步到 Harness 智能体的工作目录，供它读取和评论。"""
    try:
        HARNESS_DIR.mkdir(parents=True, exist_ok=True)
        (HARNESS_DIR / "latest.md").write_text(record["message"], encoding="utf-8")
        (HARNESS_DIR / "latest.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        with open(HARNESS_DIR / "history.jsonl", "a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def harness_opinion(max_chars: int = 2000) -> str:
    """读取 Harness 智能体留下的意见，供下一轮决策参考。"""
    try:
        text = HARNESS_OPINION.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text[:max_chars]


def _config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _pnl() -> dict:
    broker = make_broker()
    prices = md.live_prices(list(NAMES))
    equity = broker.equity(prices)
    today = datetime.now().strftime("%Y-%m-%d")
    todays = [f for f in broker.fills if f.get("time", "")[:10] == today]
    return {
        "date": today,
        "equity": round(equity, 2),
        "day_pnl": round(equity - broker.day_start_equity, 2),
        "day_start_equity": round(broker.day_start_equity, 2),
        "total_pnl": round(equity - broker.initial_cash, 2),
        "today_realized": round(sum(f.get("pnl", 0) for f in todays), 2),
        "today_fees": round(sum(f.get("fee", 0) for f in todays), 2),
        "today_slippage": round(sum(f.get("slippage_cost", 0) for f in todays), 2),
        "floor": round(floor_equity(), 2),
        "room_to_floor": round(equity - floor_equity(), 2),
        "leverage": round(notional_value(broker, prices) / equity, 2) if equity else 0,
        "positions": [
            {
                "name": NAMES[p.symbol],
                "direction": DIRECTION[p.direction],
                "volume": p.volume,
                "open_price": p.open_price,
                "price": prices.get(p.symbol),
                "pnl": round(broker.unrealized(p, prices[p.symbol]), 2) if p.symbol in prices else None,
                "stop_loss": p.stop_loss,
                "take_profit": p.take_profit,
            }
            for p in broker.positions
        ],
    }


def _positions_text(pnl: dict) -> str:
    if not pnl["positions"]:
        return "持仓：空仓"
    lines = []
    for p in pnl["positions"]:
        lines.append(
            f"  {p['name']} {p['direction']}{p['volume']}手 开仓{p['open_price']} 现价{p['price']} "
            f"浮盈{p['pnl']}元 止损{p['stop_loss']} 止盈{p['take_profit']}"
        )
    return "持仓：\n" + "\n".join(lines)


def format_pnl() -> str:
    pnl = _pnl()
    pct = pnl["day_pnl"] / pnl["day_start_equity"] * 100 if pnl["day_start_equity"] else 0
    return (
        f"【期货模拟盘·当日盈亏】{pnl['date']}\n"
        f"权益 {pnl['equity']} 元｜当日 {pnl['day_pnl']:+.2f} 元（{pct:+.2f}%）｜累计 {pnl['total_pnl']:+.2f} 元\n"
        f"今日已实现 {pnl['today_realized']:+.2f} 元｜手续费 {pnl['today_fees']:.2f} 元｜滑点 {pnl['today_slippage']:.2f} 元\n"
        f"{_positions_text(pnl)}\n"
        f"保本线 {pnl['floor']} 元｜距保本线 {pnl['room_to_floor']:+.2f} 元｜杠杆 {pnl['leverage']} 倍"
    )


def _usage_line(result: dict) -> str:
    prompt = completion = cached = 0
    for decision in (result.get("pa_decisions") or {}).values():
        usage = decision.get("usage") or {}
        prompt += usage.get("prompt_tokens", 0)
        completion += usage.get("completion_tokens", 0)
        cached += usage.get("cached_prompt_tokens", 0)
    manager = (result.get("plan") or {}).get("usage") or {}
    prompt += manager.get("input_tokens", 0)
    completion += manager.get("output_tokens", 0)
    if not prompt and not completion:
        return ""
    now = datetime.now()
    peak = now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18)
    miss, hit, out = (2.0, 0.04, 8.0) if peak else (1.0, 0.02, 4.0)
    cost = ((prompt - cached) * miss + cached * hit + completion * out) / 1_000_000
    modes = {}
    for decision in (result.get("pa_decisions") or {}).values():
        modes[decision.get("mode", "full")] = modes.get(decision.get("mode", "full"), 0) + 1
    mode_text = "、".join(f"{k}{v}个" for k, v in modes.items())
    return f"本轮：{mode_text}｜token {prompt + completion:,}｜约 ¥{cost:.2f}"


def _latest_bar_text(codes) -> str:
    import pandas as pd

    parts = []
    for code in list(codes)[:3]:
        try:
            df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet").tail(2)
            last, prev = df.iloc[-1], df.iloc[-2]
            chg = (last["close"] / prev["close"] - 1) * 100 if prev["close"] else 0
            parts.append(f"{NAMES.get(code, code)} 收{last['close']:.1f} 高{last['high']:.1f} 低{last['low']:.1f}（{chg:+.2f}%）")
        except (OSError, IndexError, KeyError):
            continue
    return "最新K线：" + "；".join(parts) if parts else ""


def _recent_fills_text(n: int = 2) -> str:
    try:
        account = json.loads(PAPER_ACCOUNT_PATH.read_text(encoding="utf-8"))
        all_fills = account.get("fills") or []
    except (OSError, json.JSONDecodeError):
        return ""
    if not all_fills:
        return ""
    equity = float(account.get("initial_cash") or 5000)
    enriched = []
    for f in all_fills:
        equity += (f.get("pnl") or 0) - (f.get("fee") or 0)
        stored = f.get("equity_after") or 0
        enriched.append((f, stored if stored > 0 else equity))
    labels = {"open_long": "开多", "open_short": "开空", "close_long": "平多", "close_short": "平空"}
    inst_map = {v.code: v.multiplier for v in UNIVERSE}
    parts = []
    for f, base_equity in enriched[-n:]:
        text = f"{NAMES.get(f.get('symbol'), f.get('symbol'))} {labels.get(f.get('action'), f.get('action'))}@{f.get('price')}"
        notional = (f.get("price") or 0) * inst_map.get(f.get("symbol"), 1) * (f.get("volume") or 0)
        if notional and base_equity:
            lev = notional / base_equity
            text += f"（{'无杠杆' if lev <= 1 else f'{lev:.1f}倍'}）"
        if f.get("pnl"):
            text += f"（{f['pnl']:+.0f}元）"
        parts.append(text)
    return "最近成交：" + "；".join(parts)


def format_analysis(result: dict) -> str:
    signals = [
        f"{NAMES.get(code, code)} {s.get('direction')} {s.get('strength')}"
        for code, s in (result.get("signals") or {}).items()
        if s.get("state") == "ok"
    ]
    decisions = []
    for decision in (result.get("pa_decisions") or {}).values():
        if decision.get("error"):
            decisions.append(f"{decision['name']} 分析失败")
        elif decision.get("direction"):
            decisions.append(
                f"{decision['name']} {decision.get('order_type')}{DIRECTION[decision['direction']]} "
                f"信心{decision.get('trade_confidence')} 止损{decision.get('stop_loss')} 止盈{decision.get('take_profit')}"
            )
    orders = []
    for order in result.get("orders") or []:
        orders.append(f"  {order['品种']} {order['动作']} {order.get('目标手数')}手 {order.get('原因') or ''}")
    account = result.get("account") or {}
    plan = result.get("plan") or {}
    pending = plan.get("pending") or []
    lines = [
        f"【期货智能体·分析】{datetime.now():%Y-%m-%d %H:%M}",
        f"模式：{result.get('pa_mode', '收盘日线')}｜价格来源：{result.get('price_source', '日线收盘价')}",
        _usage_line(result),
    ]
    watch_codes = [t.get("code") for t in (result.get("plan", {}).get("targets") or [])]
    watch_codes += [p.get("code") for p in (result.get("plan", {}).get("pending") or [])]
    bar_text = _latest_bar_text([c for c in watch_codes if c])
    if bar_text:
        lines.append(bar_text)
    fills_text = _recent_fills_text()
    if fills_text:
        lines.append(fills_text)
    lines += [
        "因子参考（仅确认用）：" + ("｜".join(signals) if signals else "无"),
        "智能体：" + ("；".join(decisions) if decisions else "全部不下单"),
        f"交易经理：{plan.get('summary', '')}",
    ]
    if orders:
        lines.append("本轮下单：\n" + "\n".join(orders))
    else:
        lines.append("本轮下单：无调整")
    if pending:
        lines.append(
            "条件单：" + "；".join(
                f"{NAMES.get(p['code'], p['code'])} {p['order_type']}{DIRECTION[p['direction']]}{p['lots']}手 @{p['entry_price']}"
                for p in pending
            )
        )
    lines.append(format_pnl())
    return "\n".join(lines)


def format_risk(event: dict) -> str:
    fills = "、".join(f"{f['volume']}手 @{f['price']} 盈亏{f['pnl']:.0f}元" for f in event.get("成交") or [])
    return (
        f"【期货模拟盘·风控触发】{datetime.now():%Y-%m-%d %H:%M}\n"
        f"{event.get('原因')}：{event.get('品种')} {event.get('说明') or ''} {fills}\n"
        f"{format_pnl()}"
    )


def format_blackbox(fill: dict, stop_loss=None, take_profit=None, reason: str = "") -> str:
    """黑匣子：每笔开/平仓的实际成交价、止损止盈、理由实时推手机。"""
    label = {"open_long": "开多", "open_short": "开空", "close_long": "平多", "close_short": "平空"}.get(fill.get("action"), fill.get("action"))
    name = NAMES.get(fill.get("symbol"), fill.get("symbol"))
    return "\n".join([
        f"【期货模拟盘·黑匣子成交】{fill.get('time', '')}",
        f"{name} {label} {fill.get('volume')}手 实际成交价 {fill.get('price')}",
        f"止损 {stop_loss} 止盈 {take_profit}",
        f"盈亏 {fill.get('pnl', 0):.0f}元 手续费 {fill.get('fee', 0):.2f} 滑点 {fill.get('slippage_cost', 0):.2f}",
        f"理由：{reason or fill.get('reason', '')}",
    ])


def emit(kind: str, text: str, data: dict | None = None) -> None:
    """写入发件箱；若启用推送则 POST 到配置的 webhook。失败不影响交易。"""
    record = {"ts": datetime.now().isoformat(timespec="seconds"), "type": kind, "message": text, "data": data or {}}
    publish_to_harness(record)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(OUTBOX_PATH, "a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    config = _config()
    if not config.get("enabled") or not config.get("webhook_url") or kind not in (config.get("events") or []):
        return
    try:
        requests.post(
            config["webhook_url"],
            json=record,
            timeout=float(config.get("timeout_seconds", 5)),
        )
    except requests.RequestException:
        pass
