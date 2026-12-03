import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from adaptive_okx_orders import (
    Book,
    Contract,
    EntryLevels,
    OrderManager,
    Position,
    State,
    choose_quote,
    entry_levels,
)
from periodic_okx_strategy import BAR_SECONDS, Candle, Performance, Rule, TREND_WINDOW
from run_adaptive_okx import OkxOrders


D = Decimal
NOW = BAR_SECONDS * 20 + 10
CONTRACT = Contract(D("0.1"), D("0.01"), D("0.01"), D("0.01"))
LEVELS = EntryLevels(BAR_SECONDS * 19, D("59000"), D("60100"))


class QuotesTest(unittest.TestCase):
    def test_entry_uses_tick_lot_and_notional_caps(self):
        book = Book(D("60000"), D("60010"), NOW)
        quote = choose_quote(State(), book, LEVELS, CONTRACT, D("100"), None, NOW)
        self.assertEqual(quote.price, D("60009.9"))
        self.assertEqual(quote.size, D("0.16"))
        self.assertLessEqual(quote.price * quote.size * CONTRACT.btc_per_contract, D("100"))
        capped = choose_quote(State(), book, LEVELS, CONTRACT, D("100"), D("0.095"), NOW)
        self.assertEqual(capped.size, D("0.09"))
        self.assertIsNone(choose_quote(State(), book, LEVELS, CONTRACT, D("5"), None, NOW))

    def test_stale_wide_and_downtrend_books_do_not_enter(self):
        for book in (
            Book(D("60000"), D("60001"), NOW - 9),
            Book(D("60000"), D("60100"), NOW),
            Book(D("58700"), D("58701"), NOW),
        ):
            with self.subTest(book=book):
                self.assertIsNone(choose_quote(State(), book, LEVELS, CONTRACT, D("100"), None, NOW))
        later = NOW + BAR_SECONDS
        fresh = Book(D("60000"), D("60001"), later)
        self.assertIsNone(choose_quote(State(), fresh, LEVELS, CONTRACT, D("100"), None, later))

    def test_history_requires_sample_outside_of_training_to_pass(self):
        prices = [59000] * (TREND_WINDOW - 24) + [60200] * 24
        history = [Candle(i * BAR_SECONDS, close, close) for i, close in enumerate(prices)]
        rule = Rule(24, 0.005)
        levels = entry_levels(history, rule, Performance(0.02, 0.03, 2))
        self.assertLess(levels.trend_floor, levels.buy_ceiling)
        self.assertEqual(levels.last_bar, history[-1].timestamp)
        self.assertIsNone(entry_levels(history, rule, Performance(-0.02, 0.03, 2)))


class OrderLifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.now = NOW
        self.gateway = Mock()
        self.gateway.submit.return_value = "accepted"
        self.gateway.details.return_value = None
        self.manager = self.make_manager()

    def make_manager(self, account="test-account"):
        return OrderManager(self.gateway, CONTRACT, self.path, account, D("100"), None, clock=lambda: self.now)

    def cycle(self, seconds, bid="60000", ask="60010", levels=LEVELS):
        self.now = NOW + seconds
        self.manager.advance(Book(D(bid), D(ask), self.now), levels)

    def exchange(self, order, status, filled="0", price="60000"):
        self.gateway.details.return_value = {
            "state": status,
            "side": order.side,
            "posSide": "long",
            "ordType": "market" if order.price is None else "post_only",
            "px": "" if order.price is None else str(order.price),
            "sz": str(order.size),
            "accFillSz": filled,
            "avgPx": price,
            "fillTime": str(int(self.now * 1000)),
        }

    def test_reprice_waits_for_confirmed_cancel_and_handles_timeout(self):
        self.cycle(0)
        old = self.manager.state.order
        self.exchange(old, "live")
        self.cycle(5, bid="59940", ask="59950")
        self.gateway.cancel.assert_not_called()
        self.gateway.cancel.side_effect = TimeoutError("cancel reply lost")
        with self.assertRaises(TimeoutError):
            self.cycle(12, bid="59940", ask="59950")
        self.gateway.cancel.assert_called_once_with(old.client_id)
        self.assertEqual(self.manager.state.order.cancel_sent_at, NOW + 12)
        self.cycle(15, bid="59950", ask="59960")
        self.assertEqual(self.gateway.submit.call_count, 1)
        self.exchange(old, "canceled")
        self.cycle(18, bid="59940", ask="59950")
        new = self.manager.state.order
        self.assertNotEqual(new.client_id, old.client_id)
        self.assertEqual(new.price, D("59949.9"))
        self.assertEqual(self.gateway.submit.call_count, 2)

    def test_partial_buy_cancels_remainder_and_posts_only_filled_size(self):
        self.cycle(0)
        old = self.manager.state.order
        self.exchange(old, "partially_filled", "0.04", "60003")
        self.cycle(3)
        self.assertEqual(self.manager.state.position.size, D("0.04"))
        self.gateway.cancel.assert_called_once_with(old.client_id)
        self.assertEqual(self.gateway.submit.call_count, 1)
        self.exchange(old, "canceled", "0.06", "60002")
        self.cycle(9)
        sell = self.manager.state.order
        self.assertEqual(self.manager.state.position.size, D("0.06"))
        self.assertEqual(sell.side, "sell")
        self.assertEqual(sell.size, D("0.06"))
        self.assertGreaterEqual(sell.price, D("60002") * D("1.015"))
        self.gateway.check_account.assert_called_with(D("0.06"), "sell")

    def test_stale_data_cancels_working_entry(self):
        self.cycle(0)
        old = self.manager.state.order
        self.exchange(old, "live")
        self.now += 9
        self.manager.advance(Book(D("60000"), D("60010"), NOW), LEVELS)
        self.gateway.cancel.assert_called_once_with(old.client_id)
        self.assertEqual(self.gateway.submit.call_count, 1)

    def test_stop_cancels_take_profit_and_closes_remaining_position(self):
        self.manager.save(State(position=Position(D("0.10"), D("60000"), NOW - 3600)))
        self.cycle(0)
        sell = self.manager.state.order
        self.exchange(sell, "partially_filled", "0.03")
        self.cycle(3, bid="58790", ask="58791")
        self.gateway.cancel.assert_called_once_with(sell.client_id)
        self.assertEqual(self.manager.state.position.size, D("0.07"))
        self.assertEqual(self.manager.state.forced_exit, "触发止损")
        self.exchange(sell, "canceled", "0.04")
        self.cycle(6)  # Recovering price must not unlatch the exit.
        close = self.manager.state.order
        self.assertIsNone(close.price)
        self.assertEqual(close.size, D("0.06"))
        self.exchange(close, "filled", "0.06")
        self.cycle(9)
        self.assertIsNone(self.manager.state.position)
        self.assertIsNone(self.manager.state.order)
        self.assertIsNone(self.manager.state.forced_exit)
        self.assertEqual(self.gateway.submit.call_count, 2)

    def test_restart_reconciles_an_ambiguous_submission_and_cancels_only_own_order(self):
        self.gateway.submit.side_effect = TimeoutError("submit reply lost")
        with self.assertRaises(TimeoutError):
            self.cycle(0)
        persisted = self.manager.state.order
        self.manager = self.make_manager()
        self.assertEqual(self.manager.state.order, persisted)
        self.cycle(12, levels=None)
        self.assertEqual(self.gateway.submit.call_count, 1)
        self.gateway.cancel.assert_not_called()
        self.exchange(persisted, "live")
        self.cycle(15, levels=None)
        self.gateway.cancel.assert_called_once_with(persisted.client_id)
        with self.assertRaisesRegex(ValueError, "其他欧易账户"):
            self.make_manager(account="different-account")

    def test_account_check_and_expired_quote_prevent_submission(self):
        self.gateway.check_account.side_effect = ValueError("现有挂单")
        with self.assertRaisesRegex(ValueError, "现有挂单"):
            self.cycle(0)
        self.gateway.submit.assert_not_called()
        self.assertIsNone(self.manager.state.order)
        self.gateway.check_account.side_effect = lambda *_: setattr(self, "now", NOW + 9)
        self.cycle(0)
        self.gateway.submit.assert_not_called()

    def test_rejected_order_is_not_a_position(self):
        self.gateway.submit.return_value = "rejected"
        self.cycle(0)
        self.assertIsNone(self.manager.state.order)
        self.assertIsNone(self.manager.state.position)
        self.cycle(3)
        self.gateway.submit.assert_called_once()


class AccountGuardTest(unittest.TestCase):
    def test_refuses_to_submit_while_an_unowned_order_exists(self):
        sdk = Mock()
        sdk.tradeAPI.get_order_list.return_value = {"code": "0", "data": [{"clOrdId": "other"}]}
        gateway = OkxOrders(sdk, Path("unused.jsonl"))
        with self.assertRaisesRegex(ValueError, "非当前程序管理"):
            gateway.check_account(D(0), "buy")
        sdk.tradeAPI.cancel_order.assert_not_called()
        sdk.accountAPI.get_positions.assert_not_called()


if __name__ == "__main__":
    unittest.main()
