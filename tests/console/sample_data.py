"""Synthetic query results for populated console tests; no database connection."""

from __future__ import annotations

import numpy as np
import pandas as pd
from librae.console import queries

# Each run's latest equity on its main account; the signal-only run has none.
FINAL_EQUITY = {
    "run-trend": 113200.0,
    "run-carry": 105400.0,
    "run-breakout": 98750.0,
    "run-backtest": 124800.0,
    "run-trend-backtest": 120000.0,
}
PARAMS = {
    "run-trend": {"lookback": 20, "bands": {"upper": 2.0, "lower": -2.0}},
    "run-trend-backtest": {"lookback": 20, "bands": {"upper": 2.0, "lower": -2.0}},
    "run-carry": {"funding_threshold": 0.0001, "settlements": 3, "basis_stop": 0.01},
    "run-breakout": {"atr_window": 14, "breakout_atr": 2.5},
    "run-backtest": {"zscore_window": 48, "entry_z": 2.0, "exit_z": 0.5},
}

# More strategies, so the strip of strategy cards scrolls and folds its backtests.
EXTRA_RUNS = [
    (f"run-{name.lower().replace(' ', '-')}", name, mode, days, poll, 10 if poll else 0)
    for name, mode, days, poll in [
        ("Opening Range", "sim", 4, 30),
        ("Basis Spread", "sim", 6, 30),
        ("Night Session", "sim", 7, 60),
        ("Pairs Rotation", "backtest", 13, None),
        ("Gap Fade", "backtest", 14, None),
        ("RSI Reversion", "backtest", 15, None),
        ("Donchian Breakout", "backtest", 16, None),
        ("Vol Target", "backtest", 17, None),
        ("Calendar Spread", "backtest", 18, None),
        ("Momentum Decay", "backtest", 19, None),
    ]
]
FINAL_EQUITY |= {key: 100000.0 + 1500.0 * (i - 4) for i, (key, *_) in enumerate(EXTRA_RUNS)}

# Earlier runs of strategies above, so a card has more than one run of its mode to count.
EARLIER_RUNS = [
    ("run-backtest-2", "Mean Reversion", "backtest", 20, None, 0),
    ("run-backtest-3", "Mean Reversion", "backtest", 30, None, 0),
    ("run-trend-2", "Momentum Trend", "sim", 9, 30, 10),
]
FINAL_EQUITY |= {"run-backtest-2": 117300.0, "run-backtest-3": 109800.0, "run-trend-2": 102600.0}

# Descriptions as runs store them (backtest_runs.description); runs not listed have none.
DESCRIPTIONS = {
    "run-trend": """Entry: long when the close breaks above the 20-bar upper band (2 sigma) \
while the 50-bar trend is rising.
Exit: close when the close falls back below the 20-bar mean.
Stop loss: 1.5 x ATR(14) below the entry price, placed with the entry.
Take profit: none; the trend exit takes profit.
Size: risk 0.5% of equity per trade, at most 50% of equity in one position.""",
    "run-carry": """Entry: short the perpetual and buy spot when the 8-hour funding rate is \
above 0.01% for three settlements.
Exit: unwind both legs when funding turns negative or the basis inverts.
Stop loss: unwind if the basis moves 1% against the position.
Size: equal notional legs, 40% of equity.""",
}


def query(sql: str, params: tuple = ()) -> pd.DataFrame:
    current = pd.Timestamp.now(tz="UTC").floor("min")
    times = pd.date_range(end=current.floor("h") - pd.Timedelta(hours=1), periods=240, freq="h")
    x = np.arange(len(times))
    close = 60000 + x * 12 + np.sin(x / 8) * 500
    bars = pd.DataFrame(
        {
            "ts": times,
            "open": np.r_[close[0] - 60, close[:-1]],
            "high": close + 150,
            "low": close - 150,
            "close": close,
            "volume": 100 + x,
        }
    )
    runs = pd.DataFrame(
        [
            {
                "run_id": key,
                "strategy_name": name,
                "mode": mode,
                "timeframe": "H1",
                "run_at": current.floor("D") - pd.Timedelta(days=days),
                "started_at": current.floor("D") - pd.Timedelta(days=days),
                "poll_seconds": poll,
                "last_heartbeat_at": current - pd.Timedelta(seconds=age) if poll else pd.NaT,
            }
            for key, name, mode, days, poll, age in [
                ("run-trend", "Momentum Trend", "sim", 1, 30, 10),
                ("run-signals", "Signal Lab", "backtest", 2, None, 0),
                ("run-carry", "Funding Carry", "live", 3, 30, 10),
                ("run-breakout", "Volatility Breakout", "live", 5, 60, 480),
                ("run-backtest", "Mean Reversion", "backtest", 10, None, 0),
                ("run-trend-backtest", "Momentum Trend", "backtest", 12, None, 0),
                *EXTRA_RUNS,
                *EARLIER_RUNS,
            ]
        ]
    )
    base = 100000 + x * 55 + np.sin(x / 10) * 800

    def curve(run_id: str, account_id: str) -> pd.DataFrame:
        """One account's equity, scaled so its last point is the run's latest equity."""
        final = FINAL_EQUITY[run_id] if account_id == "USD-main" else 25000.0
        return pd.DataFrame(
            {
                "ts": times,
                "equity": base * final / base[-1],
                "gross_exposure": 0.6 + np.sin(x / 12) * 0.1,
                "net_exposure": 0.2 + np.sin(x / 14) * 0.1,
                "concentration": 0.35,
            }
        )

    # Hourly bars for 1,300 hours ending with ``times``: the fills before the latest
    # window (``queries.DEFAULT_WINDOW_BARS``) have bars to sit on.
    long_times = pd.date_range(end=times[-1], periods=1300, freq="h")
    lx = np.arange(1300) - 1060
    long_close = 60000 + lx * 12 + np.sin(lx / 8) * 500
    long_bars = pd.DataFrame(
        {
            "ts": long_times,
            "open": np.r_[long_close[0] - 60, long_close[:-1]],
            "high": long_close + 150,
            "low": long_close - 150,
            "close": long_close,
        }
    )

    def round_trip(i: int, side: str) -> list[dict]:
        """An open at bar ``i - 10`` and its close at bar ``i`` of the long series."""
        sign = 1.0 if side == "long" else -1.0
        entry, exit_ = long_close[i - 10], long_close[i]
        row = {
            "symbol": "BTCUSDT",
            "side": side,
            "fill_quantity": 0.2,
            "margin_mode": "dynamic",
            "entry_price": entry,
            "entry_at": long_times[i - 10],
            "commission": 2.0,
            "slippage": 1.0,
            "tax": 0.0,
            "group_id": None,
        }
        opened = row | {
            "ts": long_times[i - 10],
            "event_type": "open",
            "price": entry,
            "notional": entry * 0.2,
            "cash_flow": -entry * 0.2 * sign,
            "realized_pnl": 0.0,
            "net_return": np.nan,
            "margin_roi": np.nan,
            "remaining_quantity": 0.2,
            "entry_commission": 0.0,
            "entry_slippage": 0.0,
            "entry_tax": 0.0,
            "periods_held": 0,
            "reason": "Signal entry",
        }
        closed = row | {
            "ts": long_times[i],
            "event_type": "close",
            "price": exit_,
            "notional": exit_ * 0.2,
            "cash_flow": exit_ * 0.2 * sign,
            "realized_pnl": (exit_ - entry) * 0.2 * sign,
            "net_return": (exit_ / entry - 1) * 100 * sign,
            "margin_roi": 2.0,
            "remaining_quantity": 0.0,
            "entry_commission": 2.0,
            "entry_slippage": 1.0,
            "entry_tax": 0.0,
            "periods_held": 10,
            "reason": "Signal exit" if side == "long" else "Stop loss",
        }
        return [opened, closed]

    # Trades inside the sample's 240 bars alternate long and short; the older ones
    # are long trades before the latest window.
    recent_trades = [
        (1060 + i, "short" if n % 3 == 2 else "long") for n, i in enumerate(range(20, 240, 15))
    ]
    older_trades = [(i, "long") for i in range(100, 1000, 150)]
    events = pd.DataFrame(
        [row for i, side in (*older_trades, *recent_trades) for row in round_trip(i, side)]
    )
    financing = pd.DataFrame(
        [
            {
                "ts": times[i - 5],
                "symbol": "BTCUSDT",
                "kind": "funding",
                "side": "long",
                "quantity": 0.2,
                "mark_price": close[i - 5],
                "multiplier": 1.0,
                "rate": 0.0001,
                "cash_flow": -close[i - 5] * 0.2 * 0.0001,
                "group_id": None,
                "entry_at": times[i - 10],
            }
            for i in range(20, 240, 15)
        ]
    )
    if sql == queries.RUNS:
        return runs
    if sql == queries.SIGNAL_RUNS:
        return runs.loc[runs["run_id"] != "run-breakout"].reset_index(drop=True)
    if sql == queries.RUN_STATE:
        row = runs.loc[runs.run_id == params[0]].iloc[0].to_dict()
        row.update(halted=params[0] == "run-carry", last_decision_bar=times[-1])
        return pd.DataFrame([row])
    if sql == queries.RUN_INFO:
        mode = runs.loc[runs["run_id"] == params[0], "mode"].iloc[0]
        live = mode != "backtest"
        return pd.DataFrame(
            [
                {
                    "run_id": params[0],
                    "mode": mode,
                    "symbols": ["BTCUSDT", "ETHUSDT"],
                    "timeframe": "H1",
                    "session_mode": "extended",
                    "data_source": "exchange",
                    "data_source_by_symbol": {"ETHUSDT": "other"} if live else {},
                    "primary_subscriptions": [],
                    "poll_seconds": 30 if live else None,
                    "started_at": current - pd.Timedelta(days=3),
                    "ended_at": pd.NaT if live else current,
                    "params": PARAMS.get(params[0], PARAMS["run-trend"]),
                    "execution_policy": {"order_type": "market"} if live else None,
                    "risk_policy": {"max_position_weight": 0.5, "max_drawdown_rate": 0.2}
                    if live
                    else {},
                    "description": DESCRIPTIONS.get(params[0]),
                }
            ]
        )
    if sql == queries.RUN_ACCOUNTS:
        if params[0] == "run-signals":
            return pd.DataFrame(columns=["account_id", "currency"])
        return pd.DataFrame(
            {"account_id": ["USD-main", "USD-secondary"], "currency": ["USD", "USD"]}
        )
    if sql == queries.ACCOUNT_OVERVIEW:
        overview = runs.assign(
            account_id="USD-main",
            currency="USD",
            last_equity_at=times[-1],
            equity=runs["run_id"].map(FINAL_EQUITY),
            first_equity=runs["run_id"].map(
                lambda run_id: (
                    curve(run_id, "USD-main")["equity"].iloc[0]
                    if run_id in FINAL_EQUITY
                    else np.nan
                )
            ),
            gross_exposure=0.65,
            net_exposure=0.2,
            concentration=0.35,
            open_positions=runs["run_id"]
            .map(
                {
                    "run-trend": 2,
                    "run-carry": 2,
                    "run-breakout": 1,
                    "run-backtest": 0,
                    "run-trend-backtest": 0,
                    "run-opening-range": 0,
                }
            )
            .fillna(1),
            halted=runs["run_id"] == "run-carry",
        )
        overview.loc[overview["run_id"] == "run-signals", ["account_id", "currency"]] = None
        overview.loc[overview["run_id"] == "run-signals", "last_equity_at"] = pd.NaT
        overview.loc[
            overview["run_id"] == "run-signals",
            [
                "equity",
                "first_equity",
                "gross_exposure",
                "net_exposure",
                "concentration",
                "open_positions",
            ],
        ] = np.nan
        return overview
    if sql == queries.FIRST_EQUITY:
        return curve(params[0], params[1]).iloc[[0]][["equity"]].reset_index(drop=True)
    if sql == queries.LATEST_EQUITY:
        return curve(params[0], params[1]).iloc[[-1]][["ts", "equity"]].reset_index(drop=True)
    if sql == queries.EQUITY:
        return curve(params[0], params[1]).iloc[::-1].reset_index(drop=True)
    if sql == queries.PERFORMANCE:
        return pd.DataFrame(
            [
                {
                    "currency": "USD",
                    "net_pnl": 11250.0,
                    "total_return": 0.1125,
                    "max_drawdown": -0.034,
                    "period_sharpe": 1.84,
                    "period_sortino": 2.31,
                    "win_rate": 0.586,
                    "profit_factor": 1.72,
                    "trades": 128,
                }
            ]
        )
    if sql == queries.OPEN_POSITIONS:
        return pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "side": side,
                    "remaining_quantity": quantity,
                    "entry_price": price,
                    "entry_at": times[-12],
                    "price": price,
                    "fill_quantity": quantity,
                    "notional": price * quantity,
                    "margin_locked": price * quantity / 2,
                    "leverage": 2.0,
                    "liquidation_price": price * (0.55 if side == "long" else 1.45),
                    "margin_mode": "dynamic" if symbol == "BTCUSDT" else "fixed",
                }
                for symbol, side, quantity, price in [
                    ("BTCUSDT", "long", 0.4, 62000.0),
                    ("ETHUSDT", "short", 4.0, 3200.0),
                ]
            ]
        )
    if sql == queries.LATEST_MARKS:
        return pd.DataFrame(
            {"symbol": ["BTCUSDT", "ETHUSDT"], "ts": [times[-1]] * 2, "close": [close[-1], 3150.0]}
        )
    if sql == queries.POSITION_EVENTS:
        return events.iloc[::-1].reset_index(drop=True)
    if sql == queries.FINANCING_CASH_FLOWS:
        return financing.iloc[::-1].reset_index(drop=True)
    if sql == queries.SIGNAL_SYMBOLS:
        return pd.DataFrame({"symbol": ["BTCUSDT"]})
    if sql == queries.RUN_BARS_BETWEEN:
        start, end = pd.Timestamp(params[2]), pd.Timestamp(params[3])
        window = long_bars[(long_bars["ts"] >= start) & (long_bars["ts"] <= end)]
        return window.iloc[::-1].reset_index(drop=True)
    if sql == queries.RUN_BARS:
        return bars.iloc[::-1].reset_index(drop=True)
    if sql == queries.SIGNALS:
        return (
            pd.DataFrame({"ts": times[10::3], "signal_value": 1.0})
            .iloc[::-1]
            .reset_index(drop=True)
        )
    if sql == queries.SIGNAL_SUMMARY:
        return pd.DataFrame(
            {
                "signal_count": [len(times[10::3])],
                "last_ts": [times[10::3][-1]],
                "last_value": [1.0],
            }
        )
    if sql == queries.SIGNAL_REFERENCE:
        return bars.loc[bars["ts"] > params[2]].head(1)
    if sql == queries.RUNTIME_EVENTS:
        return pd.DataFrame(
            [
                {
                    "ts": current - pd.Timedelta(minutes=i * 9),
                    "event_type": kind,
                    "symbol": symbol,
                    "reason": reason,
                    "detail": '{"source": "synthetic preview"}',
                }
                for i, (kind, symbol, reason) in enumerate(
                    [
                        ("runtime_started", "", "Runtime checkpoint restored"),
                        ("decision_skipped", "BTCUSDT", "No newly completed bar"),
                        ("halted", "ETHUSDT", "Reconciliation requires operator review"),
                    ]
                )
            ]
        )
    raise AssertionError("Unexpected console query")
