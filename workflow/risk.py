"""风控与账户工具，供工作流下单环节和本地实时循环共用。"""
from __future__ import annotations

import json
import math

from .broker import Instrument, PaperBroker
from .settings import (
    CASH_RESERVE_PCT,
    DAILY_RISK_PCT,
    INITIAL_CASH,
    MAX_LOTS,
    MAX_MARGIN_PER_LOT,
    MAX_NOTIONAL_LEVERAGE,
    MIN_LOT_RISK_PCT,
    PER_TRADE_RISK_CAP_PCT,
    NO_LEV_BELOW_EQUITY,
    PAPER_ACCOUNT_PATH,
    PER_TRADE_LOSS_CAP_PCT,
    PHASE_B_EQUITY,
    SIM_FLOOR_PCT,
    PHASE_B_LEVERAGE,
    PHASE_B_RISK_PCT,
    PRINCIPAL,
    PRINCIPAL_FLOOR,
    PRINCIPAL_PATH,
    STOP_DISTANCE_PCT,
    UNIVERSE,
)

BY_CODE = {v.code: v for v in UNIVERSE}


def _principal_state() -> dict:
    try:
        return json.loads(PRINCIPAL_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def phase() -> str:
    """A：起步阶段；B：权益曾达到 2 万后永久切换。"""
    return _principal_state().get("phase", "A")


def leverage_cap() -> float:
    return PHASE_B_LEVERAGE if phase() == "B" else MAX_NOTIONAL_LEVERAGE


def risk_pct() -> float:
    return PHASE_B_RISK_PCT if phase() == "B" else DAILY_RISK_PCT


def floor_equity() -> float:
    """保本线：开关关闭=无保本线(0)；开启时随滚存本金成正比上移，只升不降，永不低于 PRINCIPAL_FLOOR。"""
    from .settings import SIM_FLOOR_ENABLED

    if not SIM_FLOOR_ENABLED:
        return 0.0
    st = _principal_state()
    principal = float(st.get("principal", PRINCIPAL))
    ratchet = float(st.get("floor_ratchet", PRINCIPAL_FLOOR))
    return max(PRINCIPAL_FLOOR, ratchet, principal * (1 - SIM_FLOOR_PCT))


def daily_principal() -> float:
    """当日本金：上一交易日收盘权益，利润滚入本金。"""
    try:
        return float(_principal_state()["principal"])
    except (KeyError, TypeError, ValueError):
        return PRINCIPAL


def risk_budget(equity: float, floor: float | None = None, principal: float | None = None) -> float:
    """当日可用风险预算：既受底线约束，也受当日本金比例约束。floor/principal 可覆盖（实盘独立）。"""
    return max(0.0, min(equity - (floor_equity() if floor is None else floor),
                        (daily_principal() if principal is None else principal) * risk_pct()))


def roll_principal(date: str, equity: float) -> dict:
    """每个交易日第一次运行时，把当日本金设为上一交易日收盘权益，并更新高水位与阶段。"""
    stored = _principal_state()
    if stored.get("date") != date:
        previous = float(stored.get("principal", PRINCIPAL))
        high_water = max(float(stored.get("high_water", previous)), equity)
        prop = round(equity, 2) * (1 - SIM_FLOOR_PCT)
        stored = {
            "date": date,
            "principal": round(equity, 2),
            "previous": previous,
            "high_water": round(high_water, 2),
            "floor_ratchet": round(max(float(stored.get("floor_ratchet", PRINCIPAL_FLOOR)), prop), 2),
            "phase": "B" if high_water >= PHASE_B_EQUITY else stored.get("phase", "A"),
        }
        PRINCIPAL_PATH.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    return stored


def notional_value(broker: PaperBroker, prices: dict, exclude: str | None = None) -> float:
    total = 0.0
    for pos in broker.positions:
        if pos.symbol == exclude:
            continue
        price = prices.get(pos.symbol, pos.open_price)
        total += price * broker.instruments[pos.symbol].multiplier * pos.volume
    return total


def open_risk(broker: PaperBroker, prices: dict, exclude: str | None = None) -> float:
    """已有持仓按止损价计算的最大亏损。"""
    total = 0.0
    for pos in broker.positions:
        if pos.symbol == exclude or pos.stop_loss is None:
            continue
        price = prices.get(pos.symbol, pos.open_price)
        total += abs(price - pos.stop_loss) * broker.instruments[pos.symbol].multiplier * pos.volume
    return total


def choose_leverage(source, rollout_rec, requested, equity: float, margin_room: float,
                    price: float, multiplier: float, margin_rate: float, bonus: int = 0) -> float:
    """杠杆确定性梯子（2026-12-18 与LLM置信度解耦）：默认无杠杆；
    仅当 信号源有离线证据(tail/reentry) + 记分卡奖励 + 本金≥无杠杆线 + 现金余量够 才到2倍；
    记分卡惩罚/rollout放弃/经理请求 只可往下调。LLM置信度不再参与。"""
    cap = leverage_cap()
    tier = 1.0
    # 激进档(人工要求2026-12-22, 5000本金也要用期货杠杆): 证据源且未被记分卡惩罚→给满名义杠杆上限(10x)，
    # 实际手数仍由风险预算(20%)/保证金(储备10%)/名义墙取min；惩罚/放弃/经理请求只可下调。
    if source in ("tail", "reentry", "baseline", "factor") and bonus >= 0:
        tier = cap
    if bonus < 0:
        tier = 1.0
    if rollout_rec == "放弃":
        tier = min(tier, 1.0)
    if requested:
        try:
            tier = min(tier, max(1.0, float(requested)))
        except (TypeError, ValueError):
            pass
    per_lot_margin = price * multiplier * margin_rate
    if per_lot_margin > 0 and margin_room < 2 * per_lot_margin:
        tier = min(tier, 1.0)
    return max(1.0, tier)


def position_limits(broker: PaperBroker, code: str, price: float, stop, equity: float, prices: dict | None = None,
                    floor: float | None = None, principal: float | None = None,
                    leverage: float | None = None, cap_pct: float | None = None) -> dict:
    """按风险预算、总杠杆和可用资金算出最多能开几手。"""
    prices = prices or {}
    inst = broker.instruments[code]
    stop_distance = abs(price - stop) if isinstance(stop, (int, float)) and stop else price * STOP_DISTANCE_PCT
    per_lot_risk = stop_distance * inst.multiplier
    per_lot_notional = price * inst.multiplier
    per_lot_margin = price * inst.margin_rate * inst.multiplier + inst.fee_per_lot

    # 单笔风险帽：模拟盘默认12%墙；实盘镜像传 cap_pct=2% 生存优先
    eff_cap = min(MIN_LOT_RISK_PCT, PER_TRADE_RISK_CAP_PCT if cap_pct is None else cap_pct)
    wall = equity * eff_cap
    risk_room = max(0.0, min(risk_budget(equity, floor, principal) - open_risk(broker, prices, exclude=code), wall))
    risk_lots = int(risk_room // per_lot_risk) if per_lot_risk > 0 else 0
    # 最小一手：单手续损≤有效风险帽 时至少允许1手
    if risk_lots == 0 and per_lot_risk > 0 and per_lot_risk <= wall:
        risk_lots = 1
    lev = leverage_cap() if leverage is None else leverage
    leverage_room = max(0.0, equity * lev - notional_value(broker, prices, exclude=code))
    leverage_lots = int(leverage_room // per_lot_notional) if per_lot_notional > 0 else 0
    # 20% 现金储备不可动用
    margin_room = max(0.0, broker.cash - CASH_RESERVE_PCT * equity)
    margin_lots = int(margin_room // per_lot_margin) if per_lot_margin > 0 else 0
    # 缺口感知：全跌停缺口最坏损失超过当日风险预算的品种=缺口不安全，只做日内（14:50强制平隔夜），见 gap_unsafe
    from .contracts import limit_pct

    per_lot_gap = per_lot_notional * limit_pct(code)
    max_lots = max(0, min(risk_lots, leverage_lots, margin_lots, MAX_LOTS))
    # 风险墙优先于名义墙：单手续损≤有效风险帽 且保证金够时，至少允许1手（仅限1手）；
    # 仅当无其他持仓时豁免——否则新开会计入总名义后被强平旧仓（2026-12-21 玉米开仓挤掉淀粉事故）
    others_notional = notional_value(broker, prices, exclude=code)
    rescued = max_lots == 0 and per_lot_risk > 0 and margin_lots >= 1 and per_lot_risk <= wall and others_notional <= 0
    if rescued:
        max_lots = 1

    if rescued:
        reasons = [f"风险墙放行1手：单手续损 {per_lot_risk:.0f} 元 ≤ 有效帽 {wall:.0f} 元且保证金够；名义/预算额度不足一手，故仅限1手"]
    else:
        reasons = []
        if risk_lots <= 0:
            reasons.append(f"风险预算/单笔帽不足：可亏额度 {risk_room:.0f} 元、单笔帽 {wall:.0f} 元，一手止损需 {per_lot_risk:.0f} 元（需权益≥{per_lot_risk / eff_cap:.0f}）")
        if leverage_lots <= 0:
            reasons.append(f"总杠杆 {lev:g} 倍不足一手：一手名义 {per_lot_notional:.0f} 元，可用额度 {leverage_room:.0f} 元")
        if margin_lots <= 0:
            reasons.append(f"现金储备 {CASH_RESERVE_PCT:.0%} 不可动用：可用保证金额度 {margin_room:.0f} 元，一手需 {per_lot_margin:.0f} 元")
    return {
        "max_lots": max_lots,
        "risk_lots": risk_lots,
        "leverage_lots": leverage_lots,
        "margin_lots": margin_lots,
        "per_lot_risk": per_lot_risk,
        "per_lot_notional": per_lot_notional,
        "per_lot_gap": per_lot_gap,
        "gap_unsafe": per_lot_gap > risk_budget(equity),
        "reason": "；".join(reasons),
    }


def gap_unsafe(code: str, price: float, equity: float, floor: float | None = None, principal: float | None = None) -> bool:
    """一手全跌停缺口最坏损失 > 当日风险预算 → 缺口不安全，只做日内不隔夜。"""
    from .contracts import limit_pct

    inst = instruments()[code]
    return price * inst.multiplier * limit_pct(code) > risk_budget(equity, floor, principal)


def gap_overnight_allowed(code: str, price: float, equity: float, lots: int = 1,
                          floor: float | None = None) -> bool:
    """动态缺口闸：缓冲(权益-保本线) >= 该持仓最坏跌停缺口损失 才允许留隔夜。
    实盘10%容忍度下缓冲小，会自动保持仅日内；开关关闭则回到一刀切仅日内。"""
    from .contracts import limit_pct
    from .settings import GAP_DYNAMIC_GUARD

    if not GAP_DYNAMIC_GUARD:
        return False
    inst = instruments()[code]
    worst = price * inst.multiplier * limit_pct(code) * max(1, lots)
    buffer = equity - (floor_equity() if floor is None else floor)
    return buffer >= worst


def enforce_caps(broker: PaperBroker, prices: dict, floor: float | None = None, leverage: float | None = None) -> list[dict]:
    """触及保本线清仓停手；超出总杠杆上限则减掉名义市值最大的持仓。floor/leverage 可覆盖（实盘独立底线）。"""
    events = []
    equity = broker.equity(prices)
    if equity <= (floor_equity() if floor is None else floor):
        for pos in list(broker.positions):
            price = prices.get(pos.symbol, pos.open_price)
            result = broker.order(pos.symbol, 0, price, reason="触及保本线，清仓停手")
            events.append({"品种": BY_CODE[pos.symbol].name, "原因": "保本线清仓", "成交": result["fills"]})
        return events
    cap = equity * (leverage_cap() if leverage is None else leverage)
    if len(broker.positions) == 1:
        # 单手最小豁免：单独一笔持仓被豁免放行时不因名义略超而被自己强平（多仓时仍严格按总名义墙）
        p0 = broker.positions[0]
        cap = max(cap, prices.get(p0.symbol, p0.open_price) * broker.instruments[p0.symbol].multiplier * p0.volume)
    while broker.positions and notional_value(broker, prices) > cap:
        pos = max(
            broker.positions,
            key=lambda p: prices.get(p.symbol, p.open_price) * broker.instruments[p.symbol].multiplier * p.volume,
        )
        price = prices.get(pos.symbol, pos.open_price)
        result = broker.order(pos.symbol, 0, price, reason=f"超出总杠杆上限 {leverage_cap():g} 倍")
        events.append({"品种": BY_CODE[pos.symbol].name, "原因": "超杠杆平仓", "成交": result["fills"]})
    # 现金储备跌破 20%：减掉名义市值最大的持仓直到恢复
    reserve = CASH_RESERVE_PCT * broker.equity(prices)
    while broker.positions and broker.cash < reserve:
        pos = max(
            broker.positions,
            key=lambda p: prices.get(p.symbol, p.open_price) * broker.instruments[p.symbol].multiplier * p.volume,
        )
        price = prices.get(pos.symbol, pos.open_price)
        result = broker.order(pos.symbol, 0, price, reason=f"恢复 {CASH_RESERVE_PCT:.0%} 现金储备")
        events.append({"品种": BY_CODE[pos.symbol].name, "原因": "恢复现金储备", "成交": result["fills"]})
    return events


def instruments() -> dict[str, Instrument]:
    return {v.code: Instrument(v.multiplier, v.margin_rate, v.fee_per_lot, v.price_tick) for v in UNIVERSE}


def make_broker(path=None, initial=None, max_lots=None) -> PaperBroker:
    return PaperBroker(path or PAPER_ACCOUNT_PATH, instruments(), INITIAL_CASH if initial is None else initial,
                       slippage_ticks=1, max_lots=MAX_LOTS if max_lots is None else max_lots)


def signed_lots(broker: PaperBroker, code: str) -> int:
    pos = broker.position(code)
    if pos is None:
        return 0
    return pos.volume if pos.direction == "long" else -pos.volume


def stop_and_target(code: str, sign: int, price: float, stop, target) -> tuple[float | None, float | None]:
    """止损距离最多为价格的设定比例：没给或不合理时按该比例设定，过远的收紧。"""
    variety = BY_CODE[code]
    limit = price * STOP_DISTANCE_PCT
    if isinstance(stop, (int, float)) and 0 < sign * (price - stop) <= limit:
        stop = float(stop)
    else:
        stop = price - sign * limit
        steps = 1 / variety.price_tick
        # 按最小变动价位取整，宁可略紧
        stop = (math.floor(stop * steps) if sign > 0 else math.ceil(stop * steps)) / steps
    target = float(target) if isinstance(target, (int, float)) and sign * (target - price) > 0 else None
    return round(stop, 4), target


def rejection_reason(broker: PaperBroker, code: str, price: float, stop: float, equity: float, loss_limited: bool) -> str | None:
    if loss_limited:
        return "今日亏损已达上限，不再新增风险"
    if broker.required_margin(code, price, 1) > MAX_MARGIN_PER_LOT:
        return "每手保证金超过上限"
    amount = abs(price - stop) * broker.instruments[code].multiplier
    if amount > equity * PER_TRADE_LOSS_CAP_PCT:
        return f"按止损价平仓将亏损约 {amount:.0f} 元，超过权益的 {PER_TRADE_LOSS_CAP_PCT:.0%}"
    return None


def action_label(target: int, current: int) -> str:
    if target == 0:
        return "平仓"
    if current == 0:
        return "开多" if target > 0 else "开空"
    if target * current > 0:
        return "加仓" if abs(target) > abs(current) else "减仓"
    return "反手"
