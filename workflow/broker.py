from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from filelock import FileLock


def account_lock(state_path) -> FileLock:
    """守护进程和工作流会同时读写账户文件，用文件锁串行化。"""
    return FileLock(str(state_path) + ".lock", timeout=120)


@dataclass
class Instrument:
    multiplier: float
    margin_rate: float
    fee_per_lot: float
    price_tick: float


@dataclass
class Position:
    symbol: str
    direction: str
    volume: int
    open_price: float
    margin: float
    stop_loss: float | None = None
    take_profit: float | None = None
    opened_at: str = ""


@dataclass
class Fill:
    time: str
    symbol: str
    action: str
    volume: int
    price: float
    pnl: float
    fee: float
    reason: str = ""
    equity_after: float = 0.0
    slippage_cost: float = 0.0


class PaperBroker:
    """本地期货模拟账户：市价单按给定价格成交，支持止损/止盈在后续 K 线触发。"""

    def __init__(
        self,
        state_path: str | Path,
        instruments: dict[str, Instrument],
        initial_cash: float = 20000.0,
        slippage_ticks: int = 1,
        max_lots: int = 2,
    ):
        self.state_path = Path(state_path)
        self.instruments = instruments
        self.initial_cash = initial_cash
        self.slippage_ticks = slippage_ticks
        self.max_lots = max_lots
        self.cash = initial_cash
        self._positions: dict[str, Position] = {}
        self.fills: list[dict] = []
        self.processed: dict[str, str] = {}
        self.day_start_equity: float = initial_cash
        self.day_start_date: str = ""
        self._load()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        for attempt in range(5):
            try:
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                break
            except json.JSONDecodeError:
                # 可能正好读到写入一半的文件
                if attempt == 4:
                    raise
                time.sleep(0.2)
        self.cash = state["cash"]
        self.initial_cash = state.get("initial_cash", self.initial_cash)
        self._positions = {k: Position(**v) for k, v in state["positions"].items()}
        self.fills = state.get("fills", [])
        self.processed = state.get("processed", {})
        self.day_start_equity = state.get("day_start_equity", self.cash)
        self.day_start_date = state.get("day_start_date", "")

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "initial_cash": self.initial_cash,
            "cash": self.cash,
            "positions": {k: asdict(v) for k, v in self._positions.items()},
            "fills": self.fills,
            "processed": self.processed,
            "day_start_equity": self.day_start_equity,
            "day_start_date": self.day_start_date,
        }
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def begin_day(self, date: str, prices: dict[str, float]) -> None:
        if self.day_start_date != date:
            self.day_start_date = date
            self.day_start_equity = self.equity(prices)

    @property
    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    def required_margin(self, symbol: str, price: float, lots: int) -> float:
        inst = self.instruments[symbol]
        return price * inst.multiplier * inst.margin_rate * lots

    def unrealized(self, pos: Position, price: float) -> float:
        sign = 1 if pos.direction == "long" else -1
        return (price - pos.open_price) * self.instruments[pos.symbol].multiplier * pos.volume * sign

    def equity(self, prices: dict[str, float]) -> float:
        total = self.cash + sum(p.margin for p in self._positions.values())
        for pos in self._positions.values():
            if pos.symbol in prices:
                total += self.unrealized(pos, prices[pos.symbol])
        return total

    def _slippage_cost(self, symbol: str, lots: int) -> float:
        inst = self.instruments[symbol]
        return inst.price_tick * self.slippage_ticks * inst.multiplier * lots

    def _close(self, pos: Position, lots: int, price: float, now: str, reason: str) -> Fill:
        inst = self.instruments[pos.symbol]
        sign = 1 if pos.direction == "long" else -1
        pnl = (price - pos.open_price) * inst.multiplier * lots * sign
        margin = pos.margin * lots / pos.volume
        fee = inst.fee_per_lot * lots
        self.cash += margin + pnl - fee
        pos.volume -= lots
        pos.margin -= margin
        if pos.volume == 0:
            del self._positions[pos.symbol]
        fill = Fill(now, pos.symbol, f"close_{pos.direction}", lots, price, pnl, fee, reason, slippage_cost=self._slippage_cost(pos.symbol, lots))
        self.fills.append(asdict(fill))
        return fill

    def _open(self, symbol: str, direction: str, lots: int, price: float, now: str, reason: str) -> Fill:
        inst = self.instruments[symbol]
        margin = self.required_margin(symbol, price, lots)
        fee = inst.fee_per_lot * lots
        self.cash -= margin + fee
        pos = self._positions.get(symbol)
        if pos and pos.direction == direction:
            total_volume = pos.volume + lots
            pos.open_price = (pos.open_price * pos.volume + price * lots) / total_volume
            pos.volume = total_volume
            pos.margin += margin
        else:
            self._positions[symbol] = Position(symbol, direction, lots, price, margin, opened_at=now)
        fill = Fill(now, symbol, f"open_{direction}", lots, price, 0.0, fee, reason, slippage_cost=self._slippage_cost(symbol, lots))
        self.fills.append(asdict(fill))
        return fill

    def round_trip_cost(self, symbol: str, price: float) -> dict:
        """开仓加平仓的摩擦成本：两边手续费加两边滑点。"""
        inst = self.instruments[symbol]
        fee = inst.fee_per_lot * 2
        slippage = self._slippage_cost(symbol, 1) * 2
        amount = fee + slippage
        return {
            "fee": fee,
            "slippage": slippage,
            "amount": amount,
            "pct_of_price": round(amount / (price * inst.multiplier) * 100, 4) if price else None,
        }

    def friction_summary(self) -> dict:
        """到目前为止付出的全部摩擦成本。"""
        fee = sum(fill.get("fee", 0.0) for fill in self.fills)
        slippage = sum(fill.get("slippage_cost", 0.0) for fill in self.fills)
        return {"fee": fee, "slippage": slippage, "total": fee + slippage}

    def order(
        self,
        symbol: str,
        target: int,
        price: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        reason: str = "",
    ) -> dict:
        """按净目标持仓下单：正数多头、负数空头、0 清仓。"""
        if symbol not in self.instruments:
            return {"status": "rejected", "message": f"未知品种 {symbol}", "fills": []}
        now = datetime.now().isoformat(timespec="seconds")
        inst = self.instruments[symbol]
        pos = self._positions.get(symbol)
        current = 0 if pos is None else (pos.volume if pos.direction == "long" else -pos.volume)
        target = max(-self.max_lots, min(self.max_lots, target))
        delta = target - current
        if delta == 0:
            if pos is not None:
                pos.stop_loss, pos.take_profit = stop_loss, take_profit
                self.save()
            return {"status": "unchanged", "message": "持仓不变", "fills": []}

        others = sum(abs(p.volume) for s, p in self._positions.items() if s != symbol)
        room = self.max_lots - others
        clipped = False
        if abs(target) > room:
            target = room if target > 0 else -room
            clipped = True
            delta = target - current
            if delta == 0:
                return {"status": "rejected", "message": "总手数已达上限", "fills": []}

        fills: list[Fill] = []
        slip = inst.price_tick * self.slippage_ticks
        if pos is not None and ((delta < 0) == (current > 0)):
            close_lots = min(abs(delta), abs(current))
            fills.append(self._close(pos, close_lots, price - slip * (1 if current > 0 else -1), now, reason))
            delta += close_lots if current > 0 else -close_lots
            pos = self._positions.get(symbol)

        if delta != 0:
            direction = "long" if delta > 0 else "short"
            need = self.required_margin(symbol, price, abs(delta))
            if need > self.cash:
                affordable = int(self.cash // (price * inst.multiplier * inst.margin_rate + inst.fee_per_lot))
                if affordable <= 0:
                    self.save()
                    return {"status": "rejected", "message": "可用资金不足，未开新仓", "fills": [asdict(f) for f in fills]}
                if affordable < abs(delta):
                    clipped = True
                delta = affordable if delta > 0 else -affordable
            fills.append(self._open(symbol, direction, abs(delta), price + slip * (1 if delta > 0 else -1), now, reason))

        pos = self._positions.get(symbol)
        if pos is not None:
            pos.stop_loss, pos.take_profit = stop_loss, take_profit
        for f in fills:
            f.equity_after = self.equity({symbol: price})
        # 台账里先前写入的是 asdict 快照，需要同步 equity_after
        if fills:
            self.fills[-len(fills):] = [asdict(f) for f in fills]
        self.save()
        return {"status": "partial" if clipped else "ok", "message": "成交", "fills": [asdict(f) for f in fills]}

    def replay_stops(self, symbol: str, bars: list[dict]) -> list[dict]:
        """用已走完的 K 线检查持仓的止损/止盈，每个品种每根 K 线只处理一次。

        bars 按时间升序，每项含 date/open/high/low/close。
        """
        fills: list[dict] = []
        for bar in bars:
            pos = self._positions.get(symbol)
            if pos is None:
                break
            opened_day = pos.opened_at[:10]
            if bar["date"] <= self.processed.get(symbol, "") or bar["date"] <= opened_day:
                continue
            fills += self.on_bar(symbol, bar["open"], bar["high"], bar["low"], bar["close"], bar["date"])
            self.processed[symbol] = bar["date"]
        self.save()
        return fills

    def _first_touch_kind(self, symbol: str, date: str, sign: int, stop, tp) -> str | None:
        """同根K线同时触止损/止盈时，用1m内顺序判谁先到（借鉴Self-Evolving_Trader的tick判先后）。
        1m缺失或单根1m同时触两者→保守算止损先。"""
        try:
            ts = float(date)
            day_start = datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        except (TypeError, ValueError):
            try:
                day_start = datetime.strptime(date[:10], "%Y-%m-%d").timestamp()
            except (TypeError, ValueError):
                return None
        from . import store

        df = store.load_candles(symbol, "1")
        if df is None or df.empty:
            return None
        seg = df[(df["time"] >= day_start) & (df["time"] < day_start + 86400)]
        for r in seg.itertuples():
            hit_sl = stop is not None and ((r.low <= stop) if sign > 0 else (r.high >= stop))
            hit_tp = tp is not None and ((r.high >= tp) if sign > 0 else (r.low <= tp))
            if hit_sl and hit_tp:
                return "stop_loss"
            if hit_sl:
                return "stop_loss"
            if hit_tp:
                return "take_profit"
        return None

    def on_bar(self, symbol: str, open: float, high: float, low: float, close: float, date: str = "") -> list[dict]:
        """用一根已走完的 K 线检查止损/止盈是否触发；同根双触用1m顺序解析。"""
        pos = self._positions.get(symbol)
        if pos is None or (pos.stop_loss is None and pos.take_profit is None):
            return []
        sign = 1 if pos.direction == "long" else -1
        inst = self.instruments[symbol]
        hit_sl = pos.stop_loss is not None and ((low <= pos.stop_loss) if sign > 0 else (high >= pos.stop_loss))
        hit_tp = pos.take_profit is not None and ((high >= pos.take_profit) if sign > 0 else (low <= pos.take_profit))
        if hit_sl and hit_tp:
            first = self._first_touch_kind(symbol, date, sign, pos.stop_loss, pos.take_profit) or "stop_loss"
            levels = [(pos.stop_loss, "stop_loss"), (pos.take_profit, "take_profit")]
            if first == "take_profit":
                levels.reverse()
        elif hit_sl:
            levels = [(pos.stop_loss, "stop_loss")]
        elif hit_tp:
            levels = [(pos.take_profit, "take_profit")]
        else:
            return []
        for level, kind in levels:
            if level is None:
                continue
            hit = (low <= level) if sign > 0 else (high >= level)
            if not hit:
                continue
            # 跳空开盘越过该价位时，按开盘价成交
            fill_price = open if (open < level if sign > 0 else open > level) else level
            fill_price -= inst.price_tick * self.slippage_ticks * sign
            fill = self._close(pos, pos.volume, fill_price, date or datetime.now().isoformat(timespec="seconds"), kind)
            fill.equity_after = self.equity({symbol: fill_price})
            self.fills[-1] = asdict(fill)
            self.save()
            return [asdict(fill)]
        return []
