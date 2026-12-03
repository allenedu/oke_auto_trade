"""Run the adaptive OKX order manager or preview it using public market data."""

import argparse
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from adaptive_okx_orders import Book, Contract, OrderManager, State, choose_quote, entry_levels, number
from periodic_okx_strategy import (
    BAR_SECONDS,
    INSTRUMENT,
    load_history,
    positive_contracts,
    report,
    select_rule,
    verify_exchange_position,
)


LOG = logging.getLogger(__name__)
POLL_INTERVAL = 3
HISTORY_RETRY_INTERVAL = 15
DEFAULT_NOTIONAL_CAP = Decimal("100")
API_ORIGIN = "https://www.okx.com"


def okx_data(response, label):
    if response.get("code") != "0" or not isinstance(response.get("data"), list):
        raise RuntimeError(f"{label}失败，欧易代码 {response.get('code', 'unknown')}")
    return response["data"]


def public_data(path, *, attempts=1, **params):
    request = Request(
        f"{API_ORIGIN}/api/v5/{path}?{urlencode(params)}",
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": "OKXAdaptiveOrders/1.0",
        },
    )
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=5) as response:
                return okx_data(json.load(response), path)
        except (URLError, TimeoutError) as error:
            permanent_http_error = isinstance(error, HTTPError) and error.code < 500 and error.code != 429
            if permanent_http_error or attempt + 1 == attempts:
                raise
            time.sleep(1)


def get_contract():
    item = public_data("public/instruments", attempts=2, instType="SWAP", instId=INSTRUMENT)[0]
    if (
        item["instId"] != INSTRUMENT or item["state"] != "live"
        or item["ctType"] != "linear" or item["ctValCcy"] != "BTC" or item["settleCcy"] != "USDT"
    ):
        raise ValueError(f"欧易当前不提供本策略支持的 {INSTRUMENT} 合约")
    tick, lot, minimum = (number(item[key]) for key in ("tickSz", "lotSz", "minSz"))
    value = number(item["ctVal"]) * number(item.get("ctMult") or "1")
    if min(tick, lot, minimum, value) <= 0:
        raise ValueError(f"{INSTRUMENT} 的合约规格无效")
    return Contract(tick, lot, minimum, value)


def get_book(*, attempts=1):
    item = public_data("market/books", attempts=attempts, instId=INSTRUMENT, sz="1")[0]
    return Book(number(item["bids"][0][0]), number(item["asks"][0][0]), int(item["ts"]) / 1000)


class OkxOrders:
    def __init__(self, sdk, journal):
        self.sdk = sdk
        self.journal = journal

    def account_id(self):
        config = okx_data(self.sdk.accountAPI.get_account_config(), "账户配置查询")[0]
        if config["posMode"] != "long_short_mode":
            raise ValueError("此策略需要欧易双向持仓模式")
        if config.get("perm") and "trade" not in config["perm"].split(","):
            raise ValueError("所用 API Key 缺少 Trade 权限")
        if not config.get("uid"):
            raise ValueError("欧易未返回账户标识")
        return str(config["uid"])

    def check_account(self, expected, side):
        orders = self.sdk.tradeAPI.get_order_list(instType="SWAP", instId=INSTRUMENT, limit="1")
        if okx_data(orders, "未完成委托查询"):
            raise ValueError(f"{INSTRUMENT} 存在非当前程序管理的挂单，暂停{side}委托")
        verify_exchange_position(self.sdk.accountAPI, expected)

    def audit(self, entry):
        with self.journal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def details(self, client_id):
        return self.sdk.get_order_details(INSTRUMENT, client_id)

    def submit(self, order):
        return self.sdk.place_order(
            INSTRUMENT,
            order.side,
            format(order.size, "f"),
            client_order_id=order.client_id,
            trade_action="open" if order.side == "buy" else "close",
            limit_price=None if order.price is None else format(order.price, "f"),
            logger=self.audit,
        )

    def cancel(self, client_id):
        response = self.sdk.tradeAPI.cancel_order(instId=INSTRUMENT, clOrdId=client_id)
        # This is an acknowledgement. Only get_order_details can settle the old order.
        self.audit({"action": "cancel", "client_order_id": client_id, "response": response})


def calibrate():
    history = load_history()
    rule, _, validation = select_rule(history)
    return history[-1].timestamp, entry_levels(history, rule, validation)


def run_loop(manager):
    levels = None
    refreshed_bar = None
    last_attempt = float("-inf")
    future = None
    workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="okx-history")
    try:
        while True:
            started = time.monotonic()
            if future is not None and future.done():
                try:
                    refreshed_bar, levels = future.result()
                    LOG.info("30 分钟参数更新完成，开仓筛选%s", "通过" if levels else "未通过")
                except Exception as error:
                    LOG.warning("历史参数刷新失败，继续核对现有订单：%s", error)
                future = None

            expected_bar = (int(time.time()) // BAR_SECONDS - 1) * BAR_SECONDS
            if refreshed_bar != expected_bar and future is None and started - last_attempt >= HISTORY_RETRY_INTERVAL:
                future = workers.submit(calibrate)
                last_attempt = started

            try:
                book = get_book()
            except (OSError, ValueError, RuntimeError, ArithmeticError, KeyError, IndexError) as error:
                LOG.warning("盘口读取失败：%s", error)
                book = None
            try:
                manager.advance(book, levels)
            except Exception as error:
                LOG.warning("本轮订单处理暂停：%s", error)
            time.sleep(max(0, POLL_INTERVAL - (time.monotonic() - started)))
    finally:
        workers.shutdown(wait=False, cancel_futures=True)


def run_trader(mode, contracts, notional_cap):
    os.environ["OKX_TRADING_MODE"] = mode
    from filelock import FileLock
    import trade_common

    directory = Path("temp") / f"adaptive-{mode}"
    directory.mkdir(parents=True, exist_ok=True)
    lock = Path("temp") / f"order_detail_map_{INSTRUMENT}.lock"
    with FileLock(str(lock), timeout=0):
        gateway = OkxOrders(trade_common, directory / "order-events.jsonl")
        manager = OrderManager(
            gateway, get_contract(), directory / "state.json", gateway.account_id(), notional_cap, contracts,
        )
        LOG.info("%s %s：订单上限 %s 张、开仓名义金额上限 %s USDT；每 %s 秒检查盘口",
                 mode, INSTRUMENT, contracts, notional_cap, POLL_INTERVAL)
        try:
            run_loop(manager)
        except KeyboardInterrupt:
            order = manager.state.order
            if order and order.side == "buy":
                try:
                    manager.cancel(order, time.time())
                except Exception as error:
                    LOG.warning("停止时未能确认买单撤销：%s", error)
            LOG.info("订单管理已停止，重新启动后会继续核对未结委托")


def preview(notional_cap):
    history = load_history()
    selection = select_rule(history)
    rule, _, validation = selection
    report(history, selection=selection)
    levels = entry_levels(history, rule, validation)
    lines = ["", "## 实时挂单预览", ""]
    try:
        contract = get_contract()
        book = get_book(attempts=2)
        now = time.time()
        if not book.fresh(now):
            lines.append("盘口快照已过期，本轮跳过挂单预览。")
        else:
            quote = choose_quote(State(), book, levels, contract, notional_cap, None, now)
            lines.append(f"盘口买一 {book.bid:f}，卖一 {book.ask:f} USDT。")
            if quote:
                lines.append(f"空仓时计划挂买单 {quote.size:f} 张，限价 {quote.price:f} USDT。")
            elif levels is None:
                lines.append("样本外检验未通过，空仓时不挂单。")
            else:
                lines.append("当前盘口没有满足入场条件的报价。")
    except (OSError, ValueError, RuntimeError, ArithmeticError, KeyError, IndexError) as error:
        lines.append(f"本轮无法生成盘口挂单预览：{error}")
    output = "\n".join(lines)
    print(output, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(output + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--demo-contracts", type=positive_contracts, help="连接欧易模拟盘，本参数为每笔最大张数")
    modes.add_argument("--live-contracts", type=positive_contracts, help="连接欧易实盘，本参数为每笔最大张数")
    parser.add_argument("--max-notional", type=positive_contracts, default=DEFAULT_NOTIONAL_CAP,
                        help="每笔最大开仓名义金额，单位 USDT，默认 100")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.demo_contracts:
        run_trader("demo", args.demo_contracts, args.max_notional)
    elif args.live_contracts:
        run_trader("live", args.live_contracts, args.max_notional)
    else:
        preview(args.max_notional)


if __name__ == "__main__":
    main()
