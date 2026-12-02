"""Check the latest closed OKX candle for a Donchian breakout."""

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, urlopen


INSTRUMENTS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP")
WINDOW = 20
BAR = timedelta(minutes=30)
SHANGHAI = timezone(timedelta(hours=8))
MARKET_URL = "https://www.okx.com/api/v5/market/candles"


def load_candles(instrument, *, older_than=None):
    params = {"instId": instrument, "bar": "30m", "limit": WINDOW + 2}
    if older_than is not None:
        params["after"] = older_than
    query = urlencode(params)
    request = Request(
        f"{MARKET_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": "OKXSignalCheck/1.0"},
    )
    with urlopen(request, timeout=20) as response:
        payload = json.load(response)
    if payload["code"] != "0":
        raise RuntimeError(f"{instrument}: OKX error {payload['code']}: {payload['msg']}")

    candles = sorted(
        (row for row in payload["data"] if row[8] == "1"),
        key=lambda row: int(row[0]),
    )[-(WINDOW + 1):]
    if len(candles) != WINDOW + 1:
        raise ValueError(f"{instrument}: insufficient confirmed candles")
    for previous, current in zip(candles, candles[1:]):
        if int(current[0]) - int(previous[0]) != BAR.total_seconds() * 1000:
            raise ValueError(f"{instrument}: confirmed candles are not consecutive")
    return candles


def check_signal(candles):
    *history, latest = candles
    upper = max(Decimal(row[2]) for row in history)
    lower = min(Decimal(row[3]) for row in history)
    high, low, close = map(Decimal, latest[2:5])

    # Match the range-crossing conditions used by run.py's Donchian rule.
    signals = []
    if low <= upper < high:
        signals.append("向上突破")
    if low < lower <= high:
        signals.append("向下突破")
    return close, upper, lower, "、".join(signals) or "无突破"


def main():
    lines = [
        "## OKX 公开行情信号",
        "",
        "使用已收盘的 30 分钟 K 线，观察前 20 根 K 线的 Donchian 区间。参数为监测示例，未加载回测选出的策略组合。",
        "",
        "| 合约 | 收盘时间（北京时间） | 收盘价 | 区间上沿 | 区间下沿 | 信号 |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    errors = []
    for instrument in INSTRUMENTS:
        try:
            candles = load_candles(instrument)
            closed_at = datetime.fromtimestamp(int(candles[-1][0]) / 1000, SHANGHAI) + BAR
            if datetime.now(SHANGHAI) - closed_at >= BAR:
                raise ValueError("最新已确认 K 线已过期")
            close, upper, lower, signal = check_signal(candles)
            lines.append(f"| {instrument} | {closed_at:%Y-%m-%d %H:%M} | {close} | {upper} | {lower} | {signal} |")
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, ArithmeticError) as error:
            errors.append(f"{instrument}: {error}")
            lines.append(f"| {instrument} | — | — | — | — | 数据检查失败 |")

    if errors:
        lines.extend(["", *(f"- {error}" for error in errors)])
    summary = "\n".join(lines)
    print(summary, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as output:
            output.write(summary + "\n")
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
