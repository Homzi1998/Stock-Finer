# Stock-Finer

Python MetaTrader 5 doubling-cycle bot.

## What it does

`mt5_doubler_bot.py` connects to MetaTrader 5 and manages positions that use the
configured magic number. It:

1. Opens multiple market orders, starting at `0.01` lots by default.
2. Watches the combined open profit for the bot's positions.
3. Closes all bot positions when the current profit target is reached.
4. Doubles the next profit target from `$2` to `$4`, `$8`, `$16`, and so on.
5. Reopens the next cycle until account equity reaches `$100,000`.

Live trading is off by default. The script logs intended actions unless you pass
`--live`.

## Setup

Install dependencies in the Python environment used by your MetaTrader terminal:

```bash
pip install -r requirements.txt
```

The `MetaTrader5` Python package requires a running MT5 terminal logged into the
account you want to use.

## Dry run

Dry-run mode connects to MT5 and prints what the bot would do without sending
orders:

```bash
python mt5_doubler_bot.py --symbol XAUUSD --orders 2
```

## Live trading

Only run live mode on an account where you understand and accept the risk:

```bash
python mt5_doubler_bot.py --live --symbol XAUUSD --orders 2
```

Useful options:

- `--starting-lot 0.01`: lot size for each order in the first cycle.
- `--orders 2`: number of orders to open in each cycle.
- `--starting-profit-target 2`: first close-and-reopen target.
- `--account-goal 100000`: stop once account equity reaches this value.
- `--lot-multiplier 1`: keep lot size the same after each cycle.
- `--lot-multiplier 2 --max-lot 1`: double lot size after each closed cycle up
  to the configured maximum.
- `--side buy` or `--side sell`: direction for the cycle's market orders.

## Risk note

This strategy is extremely risky. Doubling targets and/or lot sizes can lose the
entire account very quickly during adverse market moves, gaps, spread widening,
or margin calls. Test on a demo account first.
