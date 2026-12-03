"""Evaluate and optionally execute a periodic, long-only OKX strategy."""

import argparse
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import product
from pathlib import Path
from statistics import fmean
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from okx_signal_check import SHANGHAI, load_candles


INSTRUMENT = "BTC-USDT-SWAP"
BAR_SECONDS = 30 * 60
TREND_WINDOW = 96
TRAIN_BARS = 480
VALIDATION_BARS = 240
HISTORY_BARS = TREND_WINDOW + TRAIN_BARS + VALIDATION_BARS
MAX_HOLD_BARS = 48
STOP_LOSS = 0.02
TAKE_PROFIT = 0.015
COST_PER_SIDE = 0.0015
MAX_DRAWDOWN = 0.08
STRATEGY_ID = "periodic_mean_reversion_long"
EXIT_SIGNAL = "periodic_mean_reversion_exit"
OKX_URL = "https://www.okx.com/api/v5/market/history-candles"


@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    close: float


@dataclass(frozen=True)
class Rule:
    window: int
    discount: float


@dataclass(frozen=True)
class Performance:
    net_return: float
    drawdown: float
    trades: int


def request_history_page(cursor):
    params = {"instId": INSTRUMENT, "bar": "30m", "limit": "100"}
    if cursor is not None:
        params["after"] = cursor
    request = Request(
        f"{OKX_URL}?{urlencode(params)}",
        headers={"Accept": "application/json", "User-Agent": "OKXPeriodicStrategy/1.0"},
    )
    for attempt in range(2):
        try:
            with urlopen(request, timeout=12) as response:
                return json.load(response)
        except (URLError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code < 500 and error.code != 429:
                raise
            if attempt == 1:
                raise
            time.sleep(2)


def current_candles():
    current_bar = int(time.time()) // BAR_SECONDS * BAR_SECONDS
    rows = load_candles(INSTRUMENT, older_than=current_bar * 1000)
    candles = [Candle(int(row[0]) // 1000, float(row[1]), float(row[4])) for row in rows]
    if candles[-1].timestamp != current_bar - BAR_SECONDS:
        raise ValueError("欧易尚未返回最新已收盘 K 线")
    return candles


def load_history():
    recent = current_candles()
    candles = {candle.timestamp: candle for candle in recent}
    cursor = recent[0].timestamp * 1000
    while len(candles) < HISTORY_BARS:
        payload = request_history_page(cursor)
        rows = payload["data"]
        if payload["code"] != "0" or not rows:
            raise RuntimeError(f"欧易历史行情请求失败: {payload.get('msg') or payload['code']}")
        next_cursor = min(int(row[0]) for row in rows)
        if next_cursor >= cursor:
            raise ValueError("欧易历史行情分页未返回更早的数据")
        cursor = next_cursor
        for row in rows:
            if row[8] == "1":
                timestamp = int(row[0]) // 1000
                candle = Candle(timestamp, float(row[1]), float(row[4]))
                if not 0 < candle.open < float("inf") or not 0 < candle.close < float("inf"):
                    raise ValueError("欧易返回无效价格")
                candles[timestamp] = candle

    history = sorted(candles.values(), key=lambda candle: candle.timestamp)[-HISTORY_BARS:]
    if any(b.timestamp - a.timestamp != BAR_SECONDS for a, b in zip(history, history[1:])):
        raise ValueError("历史 K 线存在时间缺口")
    return history


def should_buy(close, prices, rule):
    previous_average = fmean(prices[-rule.window:])
    trend_average = fmean(prices[-TREND_WINDOW:])
    return close <= previous_average * (1 - rule.discount) and close >= trend_average


def exit_reason(close, entry, held_bars):
    if close <= entry * (1 - STOP_LOSS):
        return "止损"
    if close >= entry * (1 + TAKE_PROFIT):
        return "止盈"
    if held_bars >= MAX_HOLD_BARS:
        return "持仓时间到期"
    return None


def backtest(history, start, end, rule):
    """Evaluate [start, end) with next-open executions and no future inputs."""
    balance = peak = 1.0
    drawdown = 0.0
    trades = 0
    entry = None
    entry_index = None
    pending_action = None
    prices = [candle.close for candle in history]
    for index in range(start, end):
        candle = history[index]
        if pending_action == "buy":
            entry, entry_index = candle.open, index
        elif pending_action == "sell":
            balance *= candle.open / entry * (1 - COST_PER_SIDE) ** 2
            entry = None
            trades += 1

        pending_action = None
        equity = balance
        if entry is not None:
            equity *= candle.close / entry * (1 - COST_PER_SIDE) ** 2
            if exit_reason(candle.close, entry, index - entry_index + 1):
                pending_action = "sell"
        elif index < end - 1 and should_buy(candle.close, prices[index - TREND_WINDOW:index], rule):
            pending_action = "buy"
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)

    return Performance(equity - 1, drawdown, trades)


def select_rule(history):
    train_end = TREND_WINDOW + TRAIN_BARS
    candidates = (Rule(window, discount) for window, discount in product(
        (12, 24, 48), (0.003, 0.005, 0.008, 0.012),
    ))
    eligible = []
    for rule in candidates:
        training = backtest(history, TREND_WINDOW, train_end, rule)
        if training.trades >= 3 and training.drawdown <= MAX_DRAWDOWN and training.net_return > 0:
            eligible.append((rule, training))
    if not eligible:
        return None, None, None
    rule, training = max(eligible, key=lambda item: (item[1].net_return, -item[1].drawdown))
    # Keep the latest completed candle for the next decision, outside validation.
    validation = backtest(history, train_end, len(history) - 1, rule)
    return rule, training, validation


def passes_validation(validation):
    return (
        validation is not None
        and validation.trades >= 2
        and validation.net_return > 0
        and validation.drawdown <= MAX_DRAWDOWN
    )


def can_enter(history, rule, validation):
    if rule is None or not passes_validation(validation):
        return False
    return should_buy(history[-1].close, [candle.close for candle in history[-TREND_WINDOW - 1:-1]], rule)


def report(history, selection=None):
    rule, training, validation = select_rule(history) if selection is None else selection
    latest = history[-1]
    close_time = datetime.fromtimestamp(latest.timestamp + BAR_SECONDS, SHANGHAI)
    lines = [
        "## OKX 定时策略评估",
        "",
        f"{INSTRUMENT} · 30 分钟线 · {close_time:%Y-%m-%d %H:%M}（北京时间）· 收盘价 {latest.close:g} USDT",
        "",
        "先用历史训练段选参数，然后用后续独立数据检验。模拟在信号后一根 K 线的开盘价成交，"
        "每边扣除 0.15% 费用和滑点估算。结果未计资金费或强平。",
        "",
    ]
    if rule:
        lines.extend([
            f"入场参数为 {rule.window} 根均价窗口、相对均价回落 {rule.discount:.1%}。",
            "",
            "| 区间 | 扣费后收益 | 最大回撤 | 完成交易 |",
            "| --- | ---: | ---: | ---: |",
        ])
        for label, result in (("训练段", training), ("样本外检验", validation)):
            lines.append(f"| {label} | {result.net_return:.2%} | {result.drawdown:.2%} | {result.trades} |")
        if not passes_validation(validation):
            lines.extend(["", "样本外结果未通过开仓门槛。"])
    else:
        lines.append("训练段没有候选参数同时通过收益、回撤和交易次数门槛。")
    decision = "满足开多条件" if can_enter(history, rule, validation) else "继续等待"
    lines.extend(["", f"空仓时本轮信号：**{decision}**。本次任务仅评估行情。"])
    output = "\n".join(lines)
    print(output, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(output + "\n")


def evaluate_order(trader, history, verify_position, mark_checked):
    latest = history[-1]
    position = trader.order_detail_map.get(STRATEGY_ID)
    if position:
        opened = datetime.fromisoformat(position["open_time"]).timestamp()
        held_bars = max(0, int((latest.timestamp + BAR_SECONDS - opened) // BAR_SECONDS))
        if reason := exit_reason(latest.close, float(position["price"]), held_bars):
            verify_position(Decimal(str(position["size"])))
            mark_checked(latest.timestamp)
            print(f"{INSTRUMENT} {reason}，提交平仓委托", flush=True)
            trader.close_order(EXIT_SIGNAL)
        return
    rule, _, validation = select_rule(history)
    if can_enter(history, rule, validation) and time.time() - latest.timestamp - BAR_SECONDS <= 10 * 60:
        verify_position(Decimal(0))
        mark_checked(latest.timestamp)
        trader.open_order(STRATEGY_ID)


def verify_exchange_position(account_api, expected):
    response = account_api.get_positions(instId=INSTRUMENT)
    if response.get("code") != "0" or not isinstance(response.get("data"), list):
        raise ValueError(f"欧易持仓查询失败: {response.get('msg')}")
    actual = Decimal(0)
    for item in response["data"]:
        size = Decimal(item["pos"] or "0")
        if not size:
            continue
        if size < 0 or item.get("posSide") != "long" or item.get("mgnMode") != "cross":
            raise ValueError("欧易账户已有本策略不能管理的 BTC 仓位")
        actual += size
    if actual != expected:
        raise ValueError(f"欧易持仓 {actual} 张与本地记录 {expected} 张不一致，本轮暂停下单")


def run_trader(mode, contracts):
    os.environ["OKX_TRADING_MODE"] = mode
    from filelock import FileLock
    from run import InstrumentTrader
    from trade_common import accountAPI

    state_directory = Path("temp") / f"periodic-{mode}"
    state_directory.mkdir(parents=True, exist_ok=True)
    lock_path = Path("temp") / f"order_detail_map_{INSTRUMENT}.lock"
    with FileLock(str(lock_path), timeout=0):
        trader = InstrumentTrader(INSTRUMENT, state_directory)
        trader.min_count = contracts
        trader.kai_pin_map[STRATEGY_ID] = EXIT_SIGNAL
        trader.load_order_detail_map()
        last_run = state_directory / "last-evaluated-bar"
        last_checked = int(last_run.read_text()) if last_run.exists() else 0

        def mark_checked(timestamp):
            nonlocal last_checked
            # Persist before any submission so a restart cannot trade the same bar twice.
            temporary = last_run.with_suffix(".tmp")
            temporary.write_text(str(timestamp))
            temporary.replace(last_run)
            last_checked = timestamp

        print(f"{INSTRUMENT} 定时交易已启动，模式 {mode}，每笔 {contracts} 张", flush=True)
        while True:
            try:
                if trader.pending_order:
                    trader.reconcile_pending_order()
                expected = (int(time.time()) // BAR_SECONDS - 1) * BAR_SECONDS
                if not trader.pending_order and expected > last_checked:
                    if STRATEGY_ID in trader.order_detail_map:
                        history = current_candles()
                    else:
                        history = load_history()
                    timestamp = history[-1].timestamp
                    if timestamp >= expected and timestamp > last_checked:
                        evaluate_order(
                            trader, history, lambda size: verify_exchange_position(accountAPI, size), mark_checked,
                        )
                        if timestamp > last_checked:
                            mark_checked(timestamp)
            except Exception as error:
                print(f"{INSTRUMENT} 本轮执行失败：{error}", flush=True)
            time.sleep(15)


def positive_contracts(value):
    try:
        quantity = Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("合约张数必须为正数") from error
    if not quantity.is_finite() or quantity <= 0:
        raise argparse.ArgumentTypeError("合约张数必须为正数")
    return quantity


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo-contracts", type=positive_contracts, help="连续运行欧易模拟盘及每笔张数")
    mode.add_argument("--live-contracts", type=positive_contracts, help="连续运行欧易实盘及每笔张数")
    args = parser.parse_args()
    if args.demo_contracts:
        run_trader("demo", args.demo_contracts)
    elif args.live_contracts:
        run_trader("live", args.live_contracts)
    else:
        report(load_history())
