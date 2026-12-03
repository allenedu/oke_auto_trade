"""Price and reconcile one managed BTC perpetual order at a time."""

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from statistics import fmean
from uuid import uuid4

from periodic_okx_strategy import (
    BAR_SECONDS,
    MAX_HOLD_BARS,
    STOP_LOSS,
    TAKE_PROFIT,
    TREND_WINDOW,
    passes_validation,
)


LOG = logging.getLogger(__name__)
ZERO = Decimal(0)
MAX_BOOK_AGE = 8
MAX_ENTRY_SPREAD = Decimal("0.001")
MAX_ENTRY_DISTANCE = Decimal("0.002")
REPRICE_FRACTION = Decimal("0.0005")
RESIZE_FRACTION = Decimal("0.10")
REPRICE_INTERVAL = 12
RETRY_INTERVAL = 9
REENTRY_INTERVAL = BAR_SECONDS
EXIT_ABOVE = Decimal(1) + Decimal(str(TAKE_PROFIT))
EXIT_BELOW = Decimal(1) - Decimal(str(STOP_LOSS))
ACTIVE_STATES = ("live", "partially_filled")
TERMINAL_STATES = ("filled", "canceled")


def number(value):
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("收到无效的数值")
    return result


def round_step(value, step, rounding=ROUND_DOWN):
    return (value / step).to_integral_value(rounding=rounding) * step


@dataclass(frozen=True)
class Contract:
    tick: Decimal
    lot: Decimal
    minimum: Decimal
    btc_per_contract: Decimal


@dataclass(frozen=True)
class Book:
    bid: Decimal
    ask: Decimal
    timestamp: float

    def fresh(self, now):
        return (
            self.bid.is_finite() and self.ask.is_finite()
            and ZERO < self.bid < self.ask
            and -2 <= now - self.timestamp <= MAX_BOOK_AGE
        )


@dataclass(frozen=True)
class EntryLevels:
    last_bar: int
    trend_floor: Decimal
    buy_ceiling: Decimal


@dataclass(frozen=True)
class Position:
    size: Decimal
    price: Decimal
    opened_at: float


@dataclass(frozen=True)
class Order:
    client_id: str
    side: str
    size: Decimal
    price: Decimal | None
    placed_at: float
    filled: Decimal = ZERO
    cancel_sent_at: float | None = None


@dataclass(frozen=True)
class State:
    position: Position | None = None
    order: Order | None = None
    forced_exit: str | None = None
    next_submit_at: float = 0


@dataclass(frozen=True)
class Quote:
    side: str
    size: Decimal
    price: Decimal | None
    reason: str


def entry_levels(history, rule, validation):
    if rule is None or not passes_validation(validation):
        return None
    closes = [candle.close for candle in history[-TREND_WINDOW:]]
    floor = Decimal(str(fmean(closes)))
    ceiling = Decimal(str(fmean(closes[-rule.window:]))) * (1 - Decimal(str(rule.discount)))
    return EntryLevels(history[-1].timestamp, floor, ceiling)


def choose_quote(state, book, levels, contract, notional_cap, contract_cap, now):
    """Use the current book and precomputed candle levels to make a constant-time decision."""
    fresh_book = book is not None and book.fresh(now)
    position = state.position
    if position:
        if state.forced_exit:
            return Quote("sell", position.size, None, state.forced_exit)
        if fresh_book and book.bid <= position.price * EXIT_BELOW:
            return Quote("sell", position.size, None, "触发止损")
        if now - position.opened_at >= MAX_HOLD_BARS * BAR_SECONDS:
            return Quote("sell", position.size, None, "达到持仓时限")
        if fresh_book:
            price = round_step(max(position.price * EXIT_ABOVE, book.bid + contract.tick), contract.tick, ROUND_UP)
            return Quote("sell", position.size, price, "止盈挂单")
        return None

    last_closed_bar = (int(now) // BAR_SECONDS - 1) * BAR_SECONDS
    if not fresh_book or levels is None or levels.last_bar != last_closed_bar:
        return None
    if (book.ask - book.bid) / book.bid > MAX_ENTRY_SPREAD:
        return None
    if book.bid > levels.buy_ceiling * (1 + MAX_ENTRY_DISTANCE) or book.bid < levels.trend_floor:
        return None
    price = round_step(min(levels.buy_ceiling, book.ask - contract.tick), contract.tick)
    if price < levels.trend_floor or price <= ZERO:
        return None
    size = notional_cap / (price * contract.btc_per_contract)
    if contract_cap is not None:
        size = min(size, contract_cap)
    size = round_step(size, contract.lot)
    if size < contract.minimum:
        return None
    return Quote("buy", size, price, "上升趋势中的回踩")


def read_state(path, account):
    try:
        with path.open(encoding="utf-8") as stream:
            saved = json.load(stream)
    except FileNotFoundError:
        return State()
    if saved.get("account") != account:
        raise ValueError("订单状态文件属于其他欧易账户")
    position = saved["state"]["position"]
    order = saved["state"]["order"]
    if position is not None:
        position = Position(number(position["size"]), number(position["price"]), position["opened_at"])
        if position.size <= ZERO or position.price <= ZERO or not math.isfinite(position.opened_at):
            raise ValueError("本地持仓记录无效")
    if order is not None:
        order["size"] = number(order["size"])
        order["filled"] = number(order["filled"])
        if order["price"] is not None:
            order["price"] = number(order["price"])
        order = Order(**order)
        if (
            not order.client_id.startswith("ar") or len(order.client_id) != 32 or not order.client_id.isalnum()
            or order.side not in ("buy", "sell")
            or order.size <= ZERO or (order.price is not None and order.price <= ZERO)
            or not ZERO <= order.filled <= order.size
            or not math.isfinite(order.placed_at)
        ):
            raise ValueError("本地委托记录无效")
    return State(position, order, saved["state"]["forced_exit"], saved["state"]["next_submit_at"])


class OrderManager:
    def __init__(self, gateway, contract, state_path, account, notional_cap, contract_cap, clock=time.time):
        self.gateway = gateway
        self.contract = contract
        self.path = Path(state_path)
        self.account = account
        self.notional_cap = notional_cap
        self.contract_cap = contract_cap
        self.clock = clock
        self.state = read_state(self.path, account)
        self.unknown_reported_at = None

    def save(self, state):
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump({"account": self.account, "state": asdict(state)}, stream, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)
        self.state = state

    def reconcile(self, now):
        order = self.state.order
        if order is None:
            return True
        details = self.gateway.details(order.client_id)
        if details is None:
            if self.unknown_reported_at is None or now - self.unknown_reported_at >= 30:
                LOG.warning("订单 %s 尚未查到，暂停提交新单", order.client_id)
                self.unknown_reported_at = now
            return False
        self.unknown_reported_at = None
        exchange_state = details["state"]
        expected_type = "market" if order.price is None else "post_only"
        if (
            exchange_state not in ACTIVE_STATES + TERMINAL_STATES
            or details["side"] != order.side
            or details["posSide"] != "long"
            or details["ordType"] != expected_type
            or number(details["sz"]) != order.size
            or (order.price is not None and number(details["px"]) != order.price)
        ):
            raise ValueError(f"订单 {order.client_id} 的状态或方向与本地记录不符")
        # The exchange can return a stale snapshot during reconciliation.
        total = number(details["accFillSz"])
        if not ZERO <= total <= order.size or (exchange_state == "filled" and total != order.size):
            raise ValueError(f"订单 {order.client_id} 返回无效的成交量")
        if total < order.filled:
            return False
        if total == order.filled and exchange_state in ACTIVE_STATES:
            return True

        position = self.state.position
        forced_exit = self.state.forced_exit
        next_submit = self.state.next_submit_at
        delta = total - order.filled
        if delta and order.side == "buy":
            price = number(details["avgPx"])
            if price <= ZERO or (position is not None and position.size != order.filled):
                raise ValueError("买入成交与本地持仓不符")
            fill_time = int(details.get("fillTime") or order.placed_at * 1000) / 1000
            opened_at = position.opened_at if position else max(order.placed_at, fill_time)
            position = Position(total, price, opened_at)
        elif delta:
            if position is None or delta > position.size:
                raise ValueError("平仓成交量大于本地持仓")
            remainder = position.size - delta
            if remainder:
                position = replace(position, size=remainder)
            else:
                position = None
                forced_exit = None
                next_submit = max(next_submit, now + REENTRY_INTERVAL)

        working = replace(order, filled=total) if exchange_state in ACTIVE_STATES else None
        if working is None and order.price is not None and forced_exit:
            next_submit = min(next_submit, now)
        self.save(State(position, working, forced_exit, next_submit))
        if delta:
            LOG.info("%s 成交 %s 张，订单 %s，累计均价 %s", order.side, delta, order.client_id, details.get("avgPx"))
        if working is None:
            LOG.info("订单 %s 已终结，状态 %s", order.client_id, exchange_state)
        return True

    def cancel(self, order, now):
        if order.cancel_sent_at is not None and now - order.cancel_sent_at < RETRY_INTERVAL:
            return
        self.save(replace(self.state, order=replace(order, cancel_sent_at=now)))
        self.gateway.cancel(order.client_id)
        LOG.info("已发送撤单请求 %s，等待欧易确认", order.client_id)

    def submit(self, quote, book, levels):
        expected = self.state.position.size if self.state.position else ZERO
        self.gateway.check_account(expected, quote.side)
        now = self.clock()
        if self.quote_for(book, levels, now) != quote:
            return
        order = Order("ar" + uuid4().hex[:30], quote.side, quote.size, quote.price, now)
        self.save(replace(self.state, order=order, next_submit_at=now + RETRY_INTERVAL))
        outcome = self.gateway.submit(order)
        LOG.info("%s %s 张，价格 %s，%s，订单 %s，提交结果 %s",
                 quote.side, quote.size, quote.price, quote.reason, order.client_id, outcome)
        if outcome == "rejected":
            self.save(replace(self.state, order=None))

    def quote_for(self, book, levels, now):
        return choose_quote(self.state, book, levels, self.contract, self.notional_cap, self.contract_cap, now)

    def advance(self, book, levels):
        if not self.reconcile(self.clock()):
            return
        now = self.clock()
        quote = self.quote_for(book, levels, now)
        if quote is not None and quote.price is None and not self.state.forced_exit:
            self.save(replace(self.state, forced_exit=quote.reason))
        order = self.state.order
        if order is None:
            if quote is not None and now >= self.state.next_submit_at:
                self.submit(quote, book, levels)
            return
        if order.price is None or order.filled == order.size:
            return
        if order.cancel_sent_at is not None:
            self.cancel(order, now)
            return
        if quote is None:
            if order.side == "buy":
                self.cancel(order, now)
            return
        if quote.side != order.side or quote.price is None:
            self.cancel(order, now)
            return
        if order.side == "buy" and (
            order.price > levels.buy_ceiling
            or order.size * order.price * self.contract.btc_per_contract > self.notional_cap
            or (self.contract_cap is not None and order.size > self.contract_cap)
        ):
            self.cancel(order, now)
            return
        if now - order.placed_at < REPRICE_INTERVAL:
            return
        price_gap = max(self.contract.tick, order.price * REPRICE_FRACTION)
        remaining_size = order.size - order.filled
        quantity_gap = max(self.contract.lot, remaining_size * RESIZE_FRACTION)
        if abs(quote.price - order.price) >= price_gap or abs(quote.size - remaining_size) >= quantity_gap:
            self.cancel(order, now)
