#!/usr/bin/env python3
"""
MT5 doubling-cycle trading bot.

The bot opens multiple market orders with a starting lot size, waits until the
bot's open positions reach the current profit target, closes them, doubles the
target, and opens a new cycle. Live trading is disabled unless --live is passed.
"""

from __future__ import annotations

import argparse
import logging
import math
import os, sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

try:
    import MetaTrader5 as mt5  # type: ignore
except ImportError:
    mt5 = None  # type: ignore

try:
    import pandas as pd
    import numpy as np
except ImportError:
    pd = None  # type: ignore
    np = None  # type: ignore


LOGGER = logging.getLogger("mt5-doubler-bot")


@dataclass(frozen=True)
class BotConfig:
    symbol: str
    side: str
    timeframe: str
    history_bars: int
    fast_sma: int
    slow_sma: int
    order_count: int
    starting_lot: float
    lot_multiplier: float
    max_lot: float
    starting_profit_target: float
    account_goal: float
    poll_seconds: float
    reopen_delay_seconds: float
    deviation: int
    magic: int
    comment: str
    live: bool


class Mt5Client:
    """Thin wrapper around the MetaTrader5 Python package."""

    def __init__(self) -> None:
        if mt5 is None:
            raise RuntimeError(
                "MetaTrader5 package is not installed. Run: pip install -r requirements.txt"
            )

        self.mt5 = mt5

    def initialize(self) -> None:
        if not self.mt5.initialize():
            code, message = self.mt5.last_error()
            raise RuntimeError(f"MT5 initialize failed: {code} {message}")

    def shutdown(self) -> None:
        self.mt5.shutdown()

    def ensure_symbol(self, symbol: str) -> None:
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise RuntimeError(f"Symbol {symbol!r} was not found in MT5")
        if not info.visible and not self.mt5.symbol_select(symbol, True):
            raise RuntimeError(f"Could not select symbol {symbol!r}")

    def account_equity(self) -> float:
        account = self.mt5.account_info()
        if account is None:
            raise RuntimeError("Could not read MT5 account info")
        return float(account.equity)

    def positions(self, symbol: str, magic: int) -> list:
        positions = self.mt5.positions_get(symbol=symbol)
        if positions is None:
            code, message = self.mt5.last_error()
            raise RuntimeError(f"Could not read positions: {code} {message}")
        return [position for position in positions if int(position.magic) == magic]

    def rates_frame(self, symbol: str, timeframe: str, bars: int) -> pd.DataFrame:
        if pd is None:
            raise RuntimeError("pandas is not installed. Run: pip install -r requirements.txt")

        timeframe_name = timeframe.upper()
        timeframe_value = getattr(self.mt5, f"TIMEFRAME_{timeframe_name}", None)
        if timeframe_value is None:
            raise RuntimeError(f"Unsupported timeframe {timeframe!r}")

        utc_to = datetime.now(timezone.utc)
        utc_from = utc_to - timedelta(days=max(1, bars))
        LOGGER.debug("Loading rates from %s to %s", utc_from.isoformat(), utc_to.isoformat())

        rates = self.mt5.copy_rates_from(symbol, timeframe_value, utc_to, bars)
        if rates is None:
            code, message = self.mt5.last_error()
            raise RuntimeError(f"Could not read rates: {code} {message}")
        if len(rates) == 0:
            raise RuntimeError(f"No historical rates returned for {symbol}")

        frame = pd.DataFrame(rates)
        frame["time"] = pd.to_datetime(frame["time"], unit="s", utc=True)
        return frame.sort_values("time").reset_index(drop=True)

    def trend_side(self, symbol: str, timeframe: str, bars: int, fast: int, slow: int) -> str:
        if np is None:
            raise RuntimeError("numpy is not installed. Run: pip install -r requirements.txt")

        frame = self.rates_frame(symbol, timeframe, bars)
        if len(frame) < slow:
            raise RuntimeError(f"Need at least {slow} bars for SMA trend filter")

        frame["fast_sma"] = frame["close"].rolling(fast).mean()
        frame["slow_sma"] = frame["close"].rolling(slow).mean()
        latest = frame.dropna().iloc[-1]
        side = np.array(["sell", "buy"])[int(latest["fast_sma"] >= latest["slow_sma"])]
        LOGGER.info(
            "Auto side from %s %s: fast_sma=%.5f slow_sma=%.5f -> %s",
            symbol,
            timeframe.upper(),
            latest["fast_sma"],
            latest["slow_sma"],
            side.upper(),
        )
        return str(side)

    def send_market_order(
        self,
        *,
        symbol: str,
        side: str,
        lot: float,
        deviation: int,
        magic: int,
        comment: str,
    ) -> None:
        tick = self.mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"Could not read tick for {symbol!r}")

        order_type = self.mt5.ORDER_TYPE_BUY if side == "buy" else self.mt5.ORDER_TYPE_SELL
        price = tick.ask if side == "buy" else tick.bid
        request = {
            "action": self.mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": lot,
            "type": order_type,
            "price": price,
            "deviation": deviation,
            "magic": magic,
            "comment": comment,
            "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": self.mt5.ORDER_FILLING_IOC,
        }

        result = self.mt5.order_send(request)
        if result is None:
            code, message = self.mt5.last_error()
            raise RuntimeError(f"Order send failed: {code} {message}")
        if result.retcode != self.mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(
                f"Order rejected: retcode={result.retcode}, comment={result.comment}"
            )

    def close_position(self, position, deviation: int, comment: str) -> None:
        tick = self.mt5.symbol_info_tick(position.symbol)
        if tick is None:
            raise RuntimeError(f"Could not read tick for {position.symbol!r}")

        if position.type == self.mt5.POSITION_TYPE_BUY:
            close_type = self.mt5.ORDER_TYPE_SELL
            price = tick.bid
        else:
            close_type = self.mt5.ORDER_TYPE_BUY
            price = tick.ask

        request = {
            "action": self.mt5.TRADE_ACTION_DEAL,
            "symbol": position.symbol,
            "volume": position.volume,
            "type": close_type,
            "position": position.ticket,
            "price": price,
            "deviation": deviation,
            "magic": int(position.magic),
            "comment": comment,
            "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": self.mt5.ORDER_FILLING_IOC,
        }

        result = self.mt5.order_send(request)
        if result is None:
            code, message = self.mt5.last_error()
            raise RuntimeError(f"Close order failed: {code} {message}")
        if result.retcode != self.mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(
                f"Close rejected for ticket {position.ticket}: "
                f"retcode={result.retcode}, comment={result.comment}"
            )


class DoublingBot:
    def __init__(self, config: BotConfig, client: Optional[Mt5Client] = None) -> None:
        self.config = config
        self.client = client or Mt5Client()
        self.current_target = config.starting_profit_target
        self.current_lot = config.starting_lot

    def run(self) -> None:
        cfg = self.config
        self._log_startup()

        self.client.initialize()
        try:
            self.client.ensure_symbol(cfg.symbol)
            if not cfg.live:
                self._run_dry_run_preview()
                return

            cycle_number = 1

            while True:
                equity = self.client.account_equity()
                if equity >= cfg.account_goal:
                    LOGGER.info(
                        "Account equity %.2f reached goal %.2f. Closing bot positions and stopping.",
                        equity,
                        cfg.account_goal,
                    )
                    self._close_all_positions()
                    return

                positions = self.client.positions(cfg.symbol, cfg.magic)
                if not positions:
                    trade_side = self._cycle_side()
                    LOGGER.info(
                        "Opening cycle %s: %s x %.2f lot %s orders, target profit %.2f",
                        cycle_number,
                        cfg.order_count,
                        self.current_lot,
                        trade_side.upper(),
                        self.current_target,
                    )
                    self._open_cycle_orders(trade_side)
                    time.sleep(cfg.poll_seconds)
                    continue

                open_profit = sum(float(position.profit) for position in positions)
                LOGGER.info(
                    "Cycle %s status: open positions=%s, open profit=%.2f, target=%.2f, equity=%.2f",
                    cycle_number,
                    len(positions),
                    open_profit,
                    self.current_target,
                    equity,
                )

                if open_profit >= self.current_target:
                    LOGGER.info(
                        "Cycle %s target hit: %.2f >= %.2f. Closing and doubling next target.",
                        cycle_number,
                        open_profit,
                        self.current_target,
                    )
                    self._close_all_positions()
                    cycle_number += 1
                    self.current_target = min(self.current_target * 2.0, cfg.account_goal)
                    self.current_lot = self._next_lot()
                    if cfg.reopen_delay_seconds > 0:
                        time.sleep(cfg.reopen_delay_seconds)
                    continue

                time.sleep(cfg.poll_seconds)
        finally:
            self.client.shutdown()

    def _run_dry_run_preview(self) -> None:
        cfg = self.config
        equity = self.client.account_equity()
        positions = self.client.positions(cfg.symbol, cfg.magic)
        open_profit = sum(float(position.profit) for position in positions)

        LOGGER.info(
            "DRY RUN preview: equity=%.2f, bot positions=%s, open profit=%.2f, target=%.2f",
            equity,
            len(positions),
            open_profit,
            self.current_target,
        )
        if equity >= cfg.account_goal:
            LOGGER.info("DRY RUN: account goal is already reached; would close bot positions.")
            self._close_all_positions()
        elif positions and open_profit >= self.current_target:
            LOGGER.info("DRY RUN: profit target is reached; would close positions and double target.")
            self._close_all_positions()
        elif positions:
            LOGGER.info("DRY RUN: would keep waiting for profit target.")
        else:
            trade_side = self._cycle_side()
            LOGGER.info("DRY RUN: no bot positions found; would open a new cycle.")
            self._open_cycle_orders(trade_side)

    def _cycle_side(self) -> str:
        cfg = self.config
        if cfg.side != "auto":
            return cfg.side
        return self.client.trend_side(
            cfg.symbol,
            cfg.timeframe,
            cfg.history_bars,
            cfg.fast_sma,
            cfg.slow_sma,
        )

    def _open_cycle_orders(self, trade_side: str) -> None:
        cfg = self.config
        for order_index in range(1, cfg.order_count + 1):
            if cfg.live:
                self.client.send_market_order(
                    symbol=cfg.symbol,
                    side=trade_side,
                    lot=self.current_lot,
                    deviation=cfg.deviation,
                    magic=cfg.magic,
                    comment=cfg.comment,
                )
                LOGGER.info("Opened order %s/%s", order_index, cfg.order_count)
            else:
                LOGGER.info(
                    "DRY RUN: would open order %s/%s: %s %.2f lot %s",
                    order_index,
                    cfg.order_count,
                    trade_side.upper(),
                    self.current_lot,
                    cfg.symbol,
                )

    def _close_all_positions(self) -> None:
        cfg = self.config
        positions = self.client.positions(cfg.symbol, cfg.magic)
        if not positions:
            LOGGER.info("No bot positions to close.")
            return

        for position in positions:
            if cfg.live:
                self.client.close_position(
                    position,
                    deviation=cfg.deviation,
                    comment=f"{cfg.comment} close",
                )
                LOGGER.info("Closed ticket %s", position.ticket)
            else:
                LOGGER.info(
                    "DRY RUN: would close ticket %s, volume %.2f, profit %.2f",
                    position.ticket,
                    position.volume,
                    position.profit,
                )

    def _next_lot(self) -> float:
        cfg = self.config
        next_lot = self.current_lot * cfg.lot_multiplier
        return min(round_lot(next_lot), cfg.max_lot)

    def _log_startup(self) -> None:
        cfg = self.config
        mode = "LIVE TRADING" if cfg.live else "DRY RUN"
        LOGGER.warning("Mode: %s", mode)
        if not cfg.live:
            LOGGER.warning("No orders will be sent unless --live is supplied.")
        LOGGER.info(
            "Config: symbol=%s side=%s timeframe=%s orders=%s starting_lot=%.2f "
            "lot_multiplier=%.2f max_lot=%.2f starting_target=%.2f account_goal=%.2f",
            cfg.symbol,
            cfg.side,
            cfg.timeframe,
            cfg.order_count,
            cfg.starting_lot,
            cfg.lot_multiplier,
            cfg.max_lot,
            cfg.starting_profit_target,
            cfg.account_goal,
        )


def round_lot(value: float) -> float:
    return math.floor(value * 100.0 + 0.5) / 100.0


def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Open multiple MT5 orders, close them when a profit target is reached, "
            "then double the target and repeat."
        )
    )
    parser.add_argument(
        "--symbol",
        default=os.getenv("MT5_SYMBOL", "XAUUSD"),
        help="MT5 symbol to trade",
    )
    parser.add_argument(
        "--side",
        choices=("buy", "sell", "auto"),
        default=os.getenv("MT5_SIDE", "buy"),
        help="Order direction for each cycle, or auto to use SMA trend direction",
    )
    parser.add_argument(
        "--timeframe",
        default=os.getenv("MT5_TIMEFRAME", "M5"),
        help="MT5 timeframe used when --side auto is enabled",
    )
    parser.add_argument(
        "--history-bars",
        type=positive_int,
        default=positive_int(os.getenv("MT5_HISTORY_BARS", "100")),
        help="Historical bars used when --side auto is enabled",
    )
    parser.add_argument(
        "--fast-sma",
        type=positive_int,
        default=positive_int(os.getenv("MT5_FAST_SMA", "10")),
        help="Fast SMA period used when --side auto is enabled",
    )
    parser.add_argument(
        "--slow-sma",
        type=positive_int,
        default=positive_int(os.getenv("MT5_SLOW_SMA", "30")),
        help="Slow SMA period used when --side auto is enabled",
    )
    parser.add_argument(
        "--orders",
        type=positive_int,
        default=positive_int(os.getenv("MT5_ORDERS", "2")),
        help="Number of market orders to open per cycle",
    )
    parser.add_argument(
        "--starting-lot",
        type=positive_float,
        default=positive_float(os.getenv("MT5_STARTING_LOT", "0.01")),
        help="Starting lot size for each order",
    )
    parser.add_argument(
        "--lot-multiplier",
        type=positive_float,
        default=positive_float(os.getenv("MT5_LOT_MULTIPLIER", "1.0")),
        help="Lot multiplier after a winning cycle. Use 2 to double lot size too.",
    )
    parser.add_argument(
        "--max-lot",
        type=positive_float,
        default=positive_float(os.getenv("MT5_MAX_LOT", "0.01")),
        help="Maximum lot size allowed by this bot",
    )
    parser.add_argument(
        "--starting-profit-target",
        type=positive_float,
        default=positive_float(os.getenv("MT5_STARTING_PROFIT_TARGET", "2.0")),
        help="First cycle profit target in account currency",
    )
    parser.add_argument(
        "--account-goal",
        type=positive_float,
        default=positive_float(os.getenv("MT5_ACCOUNT_GOAL", "100000.0")),
        help="Stop once account equity reaches this value",
    )
    parser.add_argument(
        "--poll-seconds",
        type=positive_float,
        default=positive_float(os.getenv("MT5_POLL_SECONDS", "3.0")),
        help="Seconds between account/position checks",
    )
    parser.add_argument(
        "--reopen-delay-seconds",
        type=float,
        default=float(os.getenv("MT5_REOPEN_DELAY_SECONDS", "1.0")),
        help="Seconds to wait after closing a cycle before reopening",
    )
    parser.add_argument(
        "--deviation",
        type=positive_int,
        default=positive_int(os.getenv("MT5_DEVIATION", "20")),
        help="Maximum price deviation in points for MT5 orders",
    )
    parser.add_argument(
        "--magic",
        type=int,
        default=int(os.getenv("MT5_MAGIC", "20260520")),
        help="Magic number used to identify this bot's positions",
    )
    parser.add_argument(
        "--comment",
        default=os.getenv("MT5_COMMENT", "mt5-doubler-bot"),
        help="Comment attached to MT5 orders",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=env_flag("MT5_LIVE"),
        help="Send real MT5 orders. Without this flag the bot only logs intended actions.",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Logging level",
    )
    return parser


def parse_args(argv: Optional[Iterable[str]] = None) -> BotConfig:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.side = args.side.lower()
    args.timeframe = args.timeframe.upper()

    if args.side not in {"buy", "sell", "auto"}:
        parser.error("--side must be buy, sell, or auto")
    if args.reopen_delay_seconds < 0:
        parser.error("--reopen-delay-seconds cannot be negative")
    if args.max_lot < args.starting_lot:
        parser.error("--max-lot must be greater than or equal to --starting-lot")
    if args.account_goal <= args.starting_profit_target:
        parser.error("--account-goal must be greater than --starting-profit-target")
    if args.fast_sma >= args.slow_sma:
        parser.error("--fast-sma must be smaller than --slow-sma")
    if args.history_bars < args.slow_sma:
        parser.error("--history-bars must be greater than or equal to --slow-sma")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    return BotConfig(
        symbol=args.symbol,
        side=args.side,
        timeframe=args.timeframe,
        history_bars=args.history_bars,
        fast_sma=args.fast_sma,
        slow_sma=args.slow_sma,
        order_count=args.orders,
        starting_lot=round_lot(args.starting_lot),
        lot_multiplier=args.lot_multiplier,
        max_lot=round_lot(args.max_lot),
        starting_profit_target=args.starting_profit_target,
        account_goal=args.account_goal,
        poll_seconds=args.poll_seconds,
        reopen_delay_seconds=args.reopen_delay_seconds,
        deviation=args.deviation,
        magic=args.magic,
        comment=args.comment,
        live=args.live,
    )


def main(argv: Optional[Iterable[str]] = None) -> int:
    config = parse_args(argv)
    try:
        DoublingBot(config).run()
    except KeyboardInterrupt:
        LOGGER.warning("Stopped by user.")
        return 130
    except Exception as exc:
        LOGGER.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
