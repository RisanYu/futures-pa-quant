"""vnpy CTP 实盘后端：断连 watchdog、重连对账、事件驱动委托台账。

注意：实盘下单必须用真实合约代码（如 TA701），不能用主连代码。
contracts 参数提供 品种代码 -> 合约代码 映射，未配置时拒绝下单。
"""
from __future__ import annotations

import threading
import time

from . import market_data as md
from .executor import ExecParams, OrderIntent
from .risk import BY_CODE

EXCHANGE_OF = {
    "c": "DCE", "cs": "DCE", "m": "DCE", "v": "DCE",
    "rm": "CZCE", "ma": "CZCE", "ta": "CZCE", "fg": "CZCE",
    "sa": "CZCE", "ur": "CZCE", "sr": "CZCE",
    "rb": "SHFE",
}


class LiveBackend:
    def __init__(self, setting: dict, contracts: dict[str, str], params: ExecParams | None = None):
        from vnpy.event import EventEngine
        from vnpy.trader.engine import MainEngine
        from vnpy.trader.event import EVENT_LOG, EVENT_ORDER, EVENT_TRADE
        from vnpy_ctp import CtpGateway

        self.params = params or ExecParams()
        self.contracts = contracts
        self.setting = setting
        self._orders: dict[str, dict] = {}
        self._positions: dict[str, int] = {}
        self._connected = False
        self._halted = False
        self._last_disconnect: float | None = None
        self._last_error = ""
        self._reconciled_at: float | None = None
        self._lock = threading.Lock()
        self._stop = False

        self._main = MainEngine(EventEngine())
        self._main.add_gateway(CtpGateway)
        self._gateway = self._main.get_gateway("CTP")
        self._main.event_engine.register(EVENT_ORDER, self._on_order)
        self._main.event_engine.register(EVENT_TRADE, self._on_trade)
        self._main.event_engine.register(EVENT_LOG, self._on_log)

    def connect(self, timeout: float = 30) -> bool:
        self._main.connect(self.setting, "CTP")
        deadline = time.time() + timeout
        while time.time() < deadline and not self._connected:
            time.sleep(0.5)
        if self._connected:
            threading.Thread(target=self._watchdog, daemon=True).start()
            threading.Thread(target=self._reconcile_loop, daemon=True).start()
        return self._connected

    def close(self) -> None:
        self._stop = True
        self._main.close()

    def _on_log(self, event) -> None:
        msg = event.data.msg
        with self._lock:
            if "连接断开" in msg:
                self._connected = False
                self._last_disconnect = time.time()
            elif "交易服务器登录成功" in msg:
                self._connected = True
                self._reconcile()
            elif "委托失败" in msg:
                self._last_error = msg

    def _on_order(self, event) -> None:
        order = event.data
        with self._lock:
            rec = self._orders.setdefault(order.orderid, {"status": "pending", "filled_volume": 0, "avg_price": None, "error": ""})
            rec["status"] = order.status.value
            rec["symbol"] = order.symbol
            rec["direction"] = order.direction.value
            rec["offset"] = order.offset.value
            rec["price"] = order.price
            rec["volume"] = order.volume
            if rec["status"] == "rejected":
                rec["error"] = self._last_error

    def _on_trade(self, event) -> None:
        trade = event.data
        with self._lock:
            rec = self._orders.setdefault(trade.orderid, {"status": "partial", "filled_volume": 0, "avg_price": None, "error": ""})
            total = rec["filled_volume"] + trade.volume
            base = rec["avg_price"] or trade.price
            rec["avg_price"] = (base * rec["filled_volume"] + trade.price * trade.volume) / total
            rec["filled_volume"] = total
            rec["status"] = "filled" if total >= rec.get("volume", total) else "partial"
            sign = 1 if trade.direction.value == "多" else -1
            offset_sign = -1 if trade.offset.value in ("平", "平今") else 1
            self._positions[trade.symbol] = self._positions.get(trade.symbol, 0) + sign * offset_sign * trade.volume

    def _watchdog(self) -> None:
        while not self._stop:
            with self._lock:
                if not self._connected and self._last_disconnect and time.time() - self._last_disconnect > self.params.disconnect_grace:
                    self._halted = True
                elif self._connected:
                    self._halted = False
            time.sleep(1)

    def _reconcile(self) -> None:
        """重连后主动查持仓、委托、成交，避免台账与柜台不一致。"""
        td = self._gateway.td_api
        td.reqid += 1
        td.reqQryInvestorPosition({"BrokerID": td.brokerid, "InvestorID": td.userid}, td.reqid)
        td.reqid += 1
        td.reqQryOrder({}, td.reqid)
        td.reqid += 1
        td.reqQryTrade({}, td.reqid)
        self._reconciled_at = time.time()

    def reconcile(self) -> None:
        """供执行层在"无回执"时强制对账，拿柜台权威状态。"""
        if self.connected():
            with self._lock:
                self._reconcile()

    def _reconcile_loop(self) -> None:
        """定时对账：每 reconcile_interval 秒查持仓+报单+成交，强行对齐本地状态。"""
        while not self._stop:
            if self.connected():
                with self._lock:
                    self._reconcile()
            time.sleep(self.params.reconcile_interval)

    def reconcile_report(self) -> list[str]:
        """本地成交台账与柜台持仓的差异。"""
        diffs = []
        counter = {p.symbol: (p.volume if p.direction.value == "多" else -p.volume) for p in self._main.get_all_positions()}
        for symbol, volume in {**self._positions, **counter}.items():
            local = self._positions.get(symbol, 0)
            remote = counter.get(symbol, 0)
            if local != remote:
                diffs.append(f"{symbol}: 本地台账 {local} 手 vs 柜台 {remote} 手")
        return diffs

    def counter_positions(self) -> dict:
        """柜台真实持仓（品种代码→净手数），一切以柜台为准。"""
        rev = {v: k for k, v in self.contracts.items()}
        out: dict[str, int] = {}
        for p in self._main.get_all_positions():
            variety = rev.get(p.symbol, p.symbol)
            sign = 1 if p.direction.value == "多" else -1
            out[variety] = out.get(variety, 0) + sign * p.volume
        return out

    def sync_to_local(self, broker) -> list[str]:
        """用柜台持仓强制覆盖本地镜像（paper_account.json），返回差异供告警。"""
        from .broker import Position

        counter = self.counter_positions()
        local = {p.symbol: (p.volume if p.direction == "long" else -p.volume) for p in broker.positions}
        diffs = [f"{s}: 本地{local.get(s, 0)}手 → 柜台{counter.get(s, 0)}手" for s in set(local) | set(counter) if local.get(s, 0) != counter.get(s, 0)]
        prices = {}
        for p in self._main.get_all_positions():
            rev = {v: k for k, v in self.contracts.items()}
            prices[rev.get(p.symbol, p.symbol)] = p.price
        for sym in list(broker._positions):
            if not counter.get(sym):
                del broker._positions[sym]
        for sym, vol in counter.items():
            if not vol:
                continue
            prev = broker.position(sym)
            price = prices.get(sym) or (prev.open_price if prev else 0.0) or (self.market_price(sym) or 0.0)
            direction = "long" if vol > 0 else "short"
            margin = broker.required_margin(sym, price, abs(vol))
            broker._positions[sym] = Position(sym, direction, abs(vol), price, margin)
        broker.save()
        return diffs

    def connected(self) -> bool:
        with self._lock:
            return self._connected and not self._halted

    def market_price(self, symbol: str) -> float | None:
        return md.live_prices([symbol]).get(symbol)

    def send_limit(self, intent: OrderIntent, price: float) -> str:
        from vnpy.trader.constant import Direction, Exchange, Offset, OrderType
        from vnpy.trader.object import OrderRequest

        env = str(self.setting.get("柜台环境", ""))
        if env in ("实盘", "live") and not self.setting.get("程序化已报备"):
            raise RuntimeError("实盘下单被拒：须先完成期货公司程序化交易报备（setting.程序化已报备=true）；请先用 SimNow 仿真")
        instrument = self.contracts.get(intent.symbol)
        if not instrument:
            raise RuntimeError(f"未配置 {intent.symbol} 的实盘合约映射，拒绝下单")
        offset = {"open": Offset.OPEN, "close": Offset.CLOSE, "close_today": Offset.CLOSETODAY}[intent.offset]
        req = OrderRequest(
            symbol=instrument,
            exchange=Exchange(EXCHANGE_OF[intent.symbol]),
            direction=Direction.LONG if intent.direction == "long" else Direction.SHORT,
            offset=offset,
            type=OrderType.LIMIT,
            price=price,
            volume=intent.volume,
        )
        return self._main.send_order(req, "CTP")

    def order_state(self, orderid: str) -> dict:
        with self._lock:
            return dict(self._orders.get(orderid, {"status": "submitting"}))

    def cancel(self, orderid: str) -> bool:
        from vnpy.trader.object import CancelRequest

        with self._lock:
            rec = self._orders.get(orderid)
        if not rec:
            return False
        from vnpy.trader.constant import Exchange

        req = CancelRequest(orderid=orderid, symbol=rec["symbol"], exchange=Exchange(EXCHANGE_OF.get(rec["symbol"], "SHFE")))
        self._main.cancel_order(req, "CTP")
        return True

    def affordable_volume(self, intent: OrderIntent, price: float) -> int:
        account = self._main.get_account("CTP")
        if account is None:
            return 0
        variety = BY_CODE[intent.symbol]
        per_lot = price * variety.multiplier * variety.margin_rate + variety.fee_per_lot
        return int(account.available // per_lot) if per_lot > 0 else 0
