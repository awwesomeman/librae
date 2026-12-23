#!/usr/bin/env python3
"""Notification rehearsal: what every event kind looks like, and that delivery works.

By default it renders one message per event kind in ``librae/live/alerts.py``,
plus a grouped burst, a resolution and the weekly summary, as Telegram would
show them (the HTML it is sent as), each marked as ringing or silent. It needs no credentials;
``--send`` also pushes them through the configured Telegram chats.

``--scenario`` instead drives a real ``LiveTrader`` (mode=sim, no broker or
DB) or ``librae.orchestration.live``'s DB-write wrapper through one injected
failure, with a real ``TelegramAdapter``, so the alert is an actual message
in the configured chat, not a mocked assertion:

- stale-data:  fetcher returns a bar older than the staleness threshold.
- poll-error:  fetcher raises on every call for 3 consecutive cycles.
- db-write:    the orchestration DB-write wrapper with a failing sink, 3 times.

Usage:
    uv run python scripts/rehearse_alerts.py                  # print every kind
    uv run python scripts/rehearse_alerts.py --send           # and push them
    uv run python scripts/rehearse_alerts.py --scenario all   # end-to-end delivery
    uv run python scripts/rehearse_alerts.py --scenario stale-data

Sending needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (and TELEGRAM_OPS_CHAT_ID
for a separate ops chat) in the environment; NOTIFY_TZ applies as it does in a run. Keep the dated result (message received? event name and
reason correct?) with the strategy release's readiness evidence
(docs/guides/strategy-readiness.md).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from librae.core.run_config import AccountConfig, ExecutionPolicy, RunConfig, RuntimePolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.live.alerts import EVENTS, Alerts, Level, SummarySnapshot, _Out
from librae.live.engine import LiveTrader
from librae.live.state import MemoryLiveStateStore

SYMBOL = "BTCUSDT"
TIMEFRAME = "M1"
SAMPLE_NOW = datetime(2026, 1, 6, 0, 0, tzinfo=UTC)

# One sample per event kind ``fire`` reports, worded as the engine words it:
# its reason and symbol. Trades and summaries have calls of their own.
SAMPLES: dict[str, tuple[str, str | None]] = {
    "trading_stopped": ("TXFR1 +1 kept", None),
    "trading_resumed": ("halt reset by an operator; the next decision trades as usual.", None),
    "halted": (
        "Order Timeout Unresolved: TXFR1 order_id=7f3a did not end after its cancel; "
        "trading halted; awaiting cancel confirmation for TXFR1 order_id=7f3a (submitted).",
        None,
    ),
    "broker_session_lost": (
        "shioaji session gone: token expired. Exiting so the process supervisor restarts the run.",
        None,
    ),
    "order_stuck": (
        "order_id=7f3a (submitted): still working; past a M1 bar with no "
        "live_order_timeout_seconds to cancel it; no strategy decision runs while it is tracked",
        "TXFR1",
    ),
    "order_report_not_applied": (
        "order_id=7f3a: fill of 2 exceeds the remaining 1; the order stays tracked",
        "TXFR1",
    ),
    "reconciliation_drift": (
        "ledger cash 1,000,000.00 vs broker balance 985,000.00 TWD (1.50%); "
        "not adjusted, trading continues.",
        None,
    ),
    "flatten_waiting": (
        "desk asked to close — no exit goes out until the venue confirms these orders "
        "ended: TXFR1 order_id=7f3a (cancelling)",
        None,
    ),
    "flatten_failed": (
        "Max Drawdown Breach: equity drawdown -21.00% <= -20.00% — exit submission failed "
        "(ConnectionError: venue unreachable) once the working orders ended; still halted",
        None,
    ),
    "flatten_refused": (
        "desk asked to close — the account is halted, so its book may not be safe to "
        "trade from; nothing was submitted.",
        None,
    ),
    "poll_failing": (
        "3 cycles in a row failed, the last TimeoutError: order status read timed out",
        None,
    ),
    "exit_skipped": (
        "Close Without Mark: exit of 1 skipped: no current valuation mark to price the "
        "exit; 1 stays open in the ledger, other orders remain eligible.",
        "TXFR1",
    ),
    "contract_overdue": (
        "contract month 202601 holds 1 long with no bar for a whole period after "
        "2026-01-21 13:45; it may have stopped trading, and a simulation neither "
        "settles nor rolls it. Not halted.",
        "TXFR1",
    ),
    "roll_skipped": (
        "holds 1 long of TX202611, but its schedule holds TX202612 from this session, and "
        "a halted account does not roll; TX202611 is settled at its final settlement "
        "price after 2026-11-18 13:30, outside the ledger.",
        "TXFR1",
    ),
    "run_crashed": ("KeyError: 'close'; positions kept: TXFR1 +1.", None),
    "startup_failed": (
        "run metadata for run-1 not stored (OperationalError: connection refused); "
        "trading did not start.",
        None,
    ),
    "stale_data": (
        "latest M1 bar 2026-01-06 07:58, the next was due 2026-01-06 08:01; "
        "the feed may have stopped. Its frames are skipped.",
        "TXFR1",
    ),
    "fetch_failed": (
        "3 failed fetches since an answer not judged stale; the strategy skips its "
        "frames: ConnectionError: <HTTP 503> from upstream & gateway",
        "TXFR1",
    ),
    "fetch_degraded": (
        "12/48 recent polls failed (25%); each failed poll skips strategy evaluation.",
        "TXFR1",
    ),
    "market_data_not_ready": (
        "no usable observation for required TXFR1; strategy evaluation is held until "
        "the feed recovers.",
        None,
    ),
    "warmup_incomplete": (
        "missing=40 periods (usable=60/100, requested up to 200); strategy evaluation "
        "is held; exhausted sources are re-probed at growing intervals, while a replay "
        "overflow needs a restart",
        "TXFR1",
    ),
    "reconciliation_skipped": (
        "4/48 recent rounds got no broker answer (timeout); trading continues, halts "
        "after 6 in a row.",
        None,
    ),
    "entries_paused": (
        "operator paused entries; orders that open or add are dropped, exits keep working.",
        None,
    ),
    "store_write_failing": (
        "write_equity_curve_point: 3 failures in a row (OperationalError: connection "
        "refused); trading continues.",
        None,
    ),
    "funding_uncharged": (
        "no funding settlement read for 2000 bars; until one is, any in the bars from "
        "2026-01-05 09:00 on is given up, so cash and P&L leave it out",
        "BTCUSDT",
    ),
    "group_failed": (
        "Order Rejected: TXFR1 order_id=9c1 filled=0/1; venue: insufficient margin; "
        "group 'spread-12' cancelled, other groups unaffected.",
        None,
    ),
    "entry_unfunded": (
        "Insufficient Free Balance: long 1 to open needs 184,000.00 TWD but the broker "
        "free balance is 120,000.00 TWD; not submitted, other orders went out.",
        "TXFR1",
    ),
    "halt_reset_refused": ("unresolved_broker_orders; nothing was reset.", None),
    "decision_skipped": (
        "the 13:44 decision for TXFR1 found no tradable bar before its session closed at "
        "13:45; cancelled, not carried into the next session.",
        None,
    ),
    "decision_bar_missing": (
        "the 13:43 bar the 13:44 decision reads had not arrived by its staleness grace; "
        "decided on the data at hand.",
        None,
    ),
    "run_started": ("run run-1 on TXFR1 M1", None),
    "run_stopped": ("run run-1: normal", None),
    "state_recovered": ("restored the checkpoint of run run-1", None),
    "catch_up_bars": (
        "skipped older uncommitted bars (TXFR1=3); only the latest are tradable.",
        None,
    ),
    "bar_rejected": (
        "1 of 1 timestamps are not M1 bar starts. Those bars were not stored; trading continues.",
        "TXFR1",
    ),
    "halt_progress": ("Halt Persisted: the halt is now recorded; a restart resumes halted.", None),
}
# The key result each sample's headline carries, as its fire site words it; a
# kind without one shows its symbol.
KEYS: dict[str, str] = {
    "trading_stopped": "order timeout unresolved",
    "halted": "order timeout unresolved",
    "broker_session_lost": "restarting the run",
    "order_stuck": "TXFR1 order unfilled",
    "reconciliation_drift": "cash off 1.50%",
    "flatten_waiting": "orders still open",
    "flatten_failed": "max drawdown breach, not closed",
    "flatten_refused": "account halted",
    "poll_failing": "3 cycles in a row",
    "exit_skipped": "TXFR1 close without mark",
    "contract_overdue": "TXFR1 no new bars",
    "roll_skipped": "TXFR1 TX202611 not rolled",
    "run_crashed": "KeyError 'close'",
    "startup_failed": "run metadata not stored",
    "stale_data": "TXFR1 M1 no new bar",
    "fetch_failed": "TXFR1 3 in a row",
    "fetch_degraded": "TXFR1 12/48 recent polls",
    "market_data_not_ready": "TXFR1",
    "reconciliation_skipped": "4/48 checks unanswered",
    "entries_paused": "operator paused entries",
    "store_write_failing": "equity curve point",
    "funding_uncharged": "BTCUSDT funding given up",
    "group_failed": "TXFR1 order rejected",
    "entry_unfunded": "TXFR1 insufficient free balance",
    "halt_reset_refused": "unresolved broker orders",
    "decision_skipped": "no bar before the session closed",
    "decision_bar_missing": "decided without its bar",
}
# Kinds with calls of their own rather than ``fire``.
OWN_CALLS = frozenset({"strategy_summary"})


class _PrintNotifier:
    """Prints each message as Telegram would show it, then forwards it when sending.

    A heading the script queued between messages prints as itself, so the
    output keeps the order the sender thread delivers in.
    """

    enabled = True

    def __init__(self, forward=None, gate: threading.Event | None = None) -> None:
        self._forward = forward
        # With a gate, each send waits for it: a slow Telegram, behind which
        # later pushes queue up.
        self.gate = gate
        self.sending = threading.Event()

    def send_message(self, text: str, *, audience: str, silent: bool) -> None:
        if self.gate is not None:
            self.sending.set()
            self.gate.wait(10)
        if text.startswith(HEADING):
            print(text[len(HEADING) :] + "\n")
            return
        print(f"--- {audience} channel, {'silent' if silent else 'RINGS'} ---")
        print(text)
        print()
        if self._forward is not None:
            self._forward.send_message(text, audience=audience, silent=silent)


HEADING = "\x00"


def _heading(alerts: Alerts, text: str) -> None:
    alerts._post(_Out("ops", text=HEADING + f"=== {text} ==="))


def _taken(alerts: Alerts) -> None:
    """Wait until the sender has taken every queued push, as it would between real events."""
    while alerts._outbox:
        time.sleep(0.01)


def _sample_alerts(strategy, account, live, notifier, now) -> Alerts:
    alerts = Alerts(
        notifier,
        timezone=ZoneInfo(os.environ.get("NOTIFY_TZ") or "Asia/Taipei"),
    )
    alerts.bind(
        strategy=strategy,
        account=account,
        live=live,
        currency="TWD",
        clock=lambda: now[0],
        inhibited=lambda: False,
    )
    return alerts


def print_samples(*, strategy: str, account: str, live: bool, forward=None) -> None:
    """Render one message per event kind, a resolution, the weekly summary and a grouped burst."""
    missing = set(EVENTS) - set(SAMPLES) - OWN_CALLS
    if missing:
        raise SystemExit(f"no sample for {sorted(missing)}")
    now = [SAMPLE_NOW]
    # Each sample waits until the sender has taken the last, so each is a
    # message of its own, as events far apart are.
    alerts = _sample_alerts(strategy, account, live, _PrintNotifier(forward), now)

    _heading(alerts, "Strategy channel")
    alerts.summary_due()  # opens the summary window
    alerts.entry(symbol="MXFR1", side="LONG", price=38_625.0, quantity=1.0, notional=1_931_250.0)
    _taken(alerts)
    alerts.entry(symbol="MXFR1", side="SHORT", price=38_625.5, quantity=1.0, notional=None)
    _taken(alerts)
    alerts.exit(
        symbol="MXFR1",
        side="long",
        entry_price=38_625.0,
        exit_price=38_700.0,
        net_pnl=3_750.0,
        net_return=0.19,
        entry_at=SAMPLE_NOW - timedelta(hours=3, minutes=12),
        exit_at=SAMPLE_NOW,
        quantity=1.0,
    )
    _taken(alerts)
    alerts.fills(
        [
            {
                "type": "exit",
                "symbol": "TXFR1",
                "side": "long",
                "entry_price": 23_450.0,
                "exit_price": 23_400.0,
                "net_pnl": -10_400.0,
                "net_return": -0.22,
                "entry_at": SAMPLE_NOW - timedelta(minutes=42),
                "exit_at": SAMPLE_NOW,
                "quantity": 1.0,
            },
            {
                "type": "entry",
                "symbol": "TXFR1",
                "side": "SHORT",
                "price": 23_400.0,
                "quantity": 1.0,
            },
            {
                "type": "entry",
                "symbol": "MXFR1",
                "side": "SHORT",
                "price": 23_400.0,
                "quantity": 1.0,
            },
        ]
    )
    _taken(alerts)
    for audience in ("strategy", "ops"):
        if audience == "ops":
            _heading(alerts, "Ops channel")
        for kind, (reason, symbol) in SAMPLES.items():
            spec = EVENTS[kind]
            if spec.audience != audience:
                continue
            if spec.level is Level.RECORD:
                _heading(alerts, f"not pushed (record): {spec.name} — {reason}")
                continue
            alerts.fire(kind, reason, symbol=symbol, key=KEYS.get(kind))
            _taken(alerts)

    stuck_reason, stuck_symbol = SAMPLES["order_stuck"]
    _heading(alerts, "A repeat: the order is still stuck an hour later")
    now[0] += timedelta(hours=1)
    alerts.fire("order_stuck", stuck_reason, symbol=stuck_symbol, key=KEYS["order_stuck"])
    _taken(alerts)

    _heading(alerts, "A resolution: the stuck order ended 12m after that")
    now[0] += timedelta(minutes=12)
    alerts.resolve("order_stuck", symbol=stuck_symbol)

    _heading(alerts, "The weekly summary")
    now[0] = SAMPLE_NOW + timedelta(days=1)
    alerts.summary_due()
    alerts.send_summary(
        SummarySnapshot(
            positions={"TXFR1": -1.0},
            equity=1_003_200.0,
        )
    )
    _taken(alerts)
    alerts.close()

    # The first goes out at once; the rest queue up behind its slow send
    # and go out together.
    gate = threading.Event()
    slow = _PrintNotifier(forward, gate)
    burst = _sample_alerts(strategy, account, live, slow, now)
    print("=== A burst: the first goes out, the rest queued behind it as one message ===\n")
    burst.fire(
        "order_stuck",
        "order_id=9c1 (submitted): still working",
        symbol="MXFR1",
        key="MXFR1 order unfilled",
    )
    slow.sending.wait(5)
    burst.fire("halted", SAMPLES["halted"][0], key=KEYS["halted"])
    burst.fire("fetch_failed", SAMPLES["fetch_failed"][0], symbol="MXFR1", key="MXFR1 3 in a row")
    burst.fire(
        "exit_skipped",
        SAMPLES["exit_skipped"][0],
        symbol="MXFR1",
        key="MXFR1 close without mark",
    )
    gate.set()
    burst.close()


# --- End-to-end delivery scenarios ---


class _HoldStrategy(Strategy):
    """Never trades — alert plumbing is the point, not order flow."""

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return []


def _feature_fn(h1_base: pd.DataFrame) -> pd.DataFrame:
    df = h1_base.copy()
    df["entry_signal"] = False
    df["exit_signal"] = False
    return df


def _make_ohlcv(end_ts: datetime, n: int = 5) -> pd.DataFrame:
    ts = pd.date_range(end=end_ts, periods=n, freq="1min")
    close = np.full(n, 65_000.0)
    return pd.DataFrame(
        {
            "ts": ts,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": np.full(n, 1.0),
        }
    )


def _build_config() -> RunConfig:
    return RunConfig(
        strategy_name="ops_rehearsal",
        symbols=[SYMBOL],
        timeframe=TIMEFRAME,
        market="crypto",
        data_source="binance_spot",
        account=AccountConfig(currency="USDT", initial_cash=100_000.0),
        mode="sim",
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=1),
        runtime=RuntimePolicy(poll_seconds=1),
    )


def _build_notifier():
    from librae.notifications.config import TelegramConfig
    from librae.notifications.telegram import TelegramAdapter, TelegramCredentials

    adapter = TelegramAdapter(
        config=TelegramConfig(enabled=True),
        credentials=TelegramCredentials.from_env("TELEGRAM"),
    )
    if not adapter.enabled:
        sys.exit(
            "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set — cannot rehearse alert delivery. "
            "Set them in .env first."
        )
    return adapter


def _run_alerts(notifier) -> Alerts:
    from librae.orchestration.live import _build_alerts

    return _build_alerts(notifier)


def _trader(fetcher, notifier) -> LiveTrader:
    return LiveTrader(
        _HoldStrategy(),
        _feature_fn,
        config=_build_config(),
        adapter=fetcher,
        alerts=_run_alerts(notifier),
        state_store=MemoryLiveStateStore(),
    )


def rehearse_stale_data(notifier) -> None:
    """A feed that stops updating: every fetch returns the same old bar."""
    print(f"[stale-data] expect 'Stale Data' for {SYMBOL} in the ops chat...")
    stale_end = datetime.now(UTC) - timedelta(minutes=10)
    _trader(lambda *a, **kw: _make_ohlcv(stale_end), notifier).run(max_iterations=1)
    print("[stale-data] done — check the chat.")


def rehearse_poll_error(notifier) -> None:
    """A feed/broker that raises on every call — 3 consecutive failures alert."""
    print("[poll-error] expect 'Poll Failing' in the ops chat after 3 cycles...")

    def fetcher(*_a, **_kw):
        raise ConnectionError("synthetic feed outage (rehearsal)")

    _trader(fetcher, notifier).run(max_iterations=LiveTrader.CONSECUTIVE_ERROR_THRESHOLD)
    print("[poll-error] done — check the chat.")


def rehearse_db_write(notifier) -> None:
    """A failing analytics sink — 3 consecutive DB-write failures alert.

    The DB-write retry/alert threshold lives in
    ``librae.orchestration.live._TimescaleCallbacks`` (the engine itself does
    not own analytics persistence), so this drives that wrapper directly
    instead of standing up a real broken DB connection.
    """
    from librae.orchestration.live import _DB_FAILURE_ALERT_THRESHOLD, _TimescaleCallbacks

    print("[db-write] expect 'Store Write Failing' in the ops chat...")
    config = _build_config()
    alerts = _run_alerts(notifier)
    alerts.bind(
        strategy=config.strategy_name,
        account=config.account_id,
        live=False,
        currency=config.account.currency,
        clock=lambda: datetime.now(UTC),
        inhibited=lambda: False,
    )
    callbacks = _TimescaleCallbacks(config, instruments={}, alerts=alerts)

    def failing_sink(*_a, **_kw):
        raise ConnectionError("synthetic DB outage (rehearsal)")

    for _ in range(_DB_FAILURE_ALERT_THRESHOLD):
        callbacks._write(failing_sink)
    alerts.close()
    print("[db-write] done — check the chat.")


SCENARIOS = {
    "stale-data": rehearse_stale_data,
    "poll-error": rehearse_poll_error,
    "db-write": rehearse_db_write,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="also push the samples")
    parser.add_argument("--scenario", choices=[*SCENARIOS, "all"])
    parser.add_argument("--strategy", default="demo_strategy")
    parser.add_argument("--account", default="demo-account")
    parser.add_argument("--live", action="store_true", help="render as a live run")
    args = parser.parse_args()

    if args.scenario is None:
        # The samples are the output; their log lines would only repeat them.
        logging.disable(logging.CRITICAL)
        print_samples(
            strategy=args.strategy,
            account=args.account,
            live=args.live,
            forward=_build_notifier() if args.send else None,
        )
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    notifier = _build_notifier()
    scenarios = SCENARIOS if args.scenario == "all" else {args.scenario: SCENARIOS[args.scenario]}
    for fn in scenarios.values():
        fn(notifier)
    print(
        f"\nSent {len(scenarios)} rehearsal alert(s). Confirm each arrived with the expected "
        "event name and reason, then keep the dated result with the strategy release evidence."
    )


if __name__ == "__main__":
    main()
