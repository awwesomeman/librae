"""What a run pushes to people: which events, to whom, how loud, in what words.

Every notification names an event kind in ``EVENTS``, which fixes its level,
audience and name, so the same thing always reads the same. Shaped like
common alerting practice: ring only for what needs a person, a severity and a
dedup key per alert, and Alertmanager's grouping, inhibition and resolved
notice (``PersistentAlerts`` cites its documentation).

- ``ACTION`` (🔴) needs a person and rings in live; a repeat follows every
  ``REPEAT_INTERVAL`` while it lasts, and ✅ once when it clears.
- ``NOTICE`` (🟡) is pushed once per problem, silently; its end is not pushed.
- ``RECORD`` is never pushed: it is only logged.

Those three marks are the only ones: trades and summaries carry none, so 🔴
never reads as a loss (P&L is a signed number). On the strategy channel,
Stopped Trading is an action and Resumed Trading its ✅; neither repeats.

A simulation never rings. One sender thread delivers: a lone push goes out
at once, and pushes for one audience that queue up meanwhile, in a burst or
behind a slow send, go out as one message. Data-class notices are held back
while the account is halted or its broker session is lost, and a daily
summary goes to both audiences at ``SUMMARY_HOUR`` in the configured time zone.
Nothing here reads the engine: ``LiveTrader`` binds its identity, clock and
halt state.

Messages are Telegram HTML: a bold title with its key result and, in one
expandable quote, a ``Label: value`` line per fact, the strategy and mode
first. Every value is clipped as plain text first and escaped after, so a
venue's error text can neither break the markup nor be cut inside an entity.
"""

from __future__ import annotations

import functools
import html
import logging
import re
import threading
from collections import deque
from collections.abc import Callable, Container, Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from enum import StrEnum

from librae.live.interfaces import Audience, Notifier
from librae.live.persistent_alerts import Firing, PersistentAlerts, times

logger = logging.getLogger(__name__)


class Level(StrEnum):
    ACTION = "action"
    NOTICE = "notice"
    RECORD = "record"


GLYPHS = {Level.ACTION: "🔴", Level.NOTICE: "🟡", Level.RECORD: ""}
RESOLVED_GLYPH = "✅"


@dataclass(frozen=True)
class EventKind:
    """How one kind of event is pushed.

    ``condition`` kinds hold until resolved and are deduplicated by key;
    the rest are one-off happenings pushed each time they fire. ``data``
    kinds are held back while the account is halted or its session lost,
    when a feed problem says nothing a person can act on.
    """

    name: str
    level: Level
    audience: Audience = "ops"
    condition: bool = False
    data: bool = False
    action: str | None = None
    # The title's mark when not the level's: empty for none.
    glyph: str | None = None
    # The ops chat shows the broker account, for events that are about it.
    broker: bool = False
    # What the reason and the action are called in the message, and which
    # comes first; an empty reason label leaves the reason to the log.
    reason_label: str = "Reason"
    action_label: str = "Action"
    action_last: bool = False


EVENTS: Mapping[str, EventKind] = {
    # Strategy channel. Its trades have calls of their own, not event kinds:
    # always silent and unmarked. A condition, so a halt inside a halt tells the strategy chat once.
    "trading_stopped": EventKind(
        "Stopped Trading",
        Level.ACTION,
        "strategy",
        condition=True,
        action="after an operator resets the halt",
        reason_label="Position",
        action_label="Resumes",
        action_last=True,
    ),
    "trading_resumed": EventKind(
        "Resumed Trading", Level.NOTICE, "strategy", glyph=RESOLVED_GLYPH, reason_label=""
    ),
    "strategy_summary": EventKind("Daily Summary", Level.NOTICE, "strategy", glyph=""),
    "ops_summary": EventKind("Daily Summary", Level.NOTICE, glyph=""),
    # Ops channel, needs a person.
    "halted": EventKind(
        "Halted",
        Level.ACTION,
        condition=True,
        action="Find the cause, then reset the halt",
    ),
    "broker_session_lost": EventKind(
        "Broker Session Lost",
        Level.ACTION,
        condition=True,
        action="Restarts itself; check the broker login",
        broker=True,
    ),
    "order_stuck": EventKind(
        "Order Stuck",
        Level.ACTION,
        condition=True,
        action="Check the order at the broker",
    ),
    "order_report_not_applied": EventKind(
        "Order Report Not Applied",
        Level.ACTION,
        condition=True,
        action="Compare the order with the broker",
    ),
    "reconciliation_drift": EventKind(
        "Reconciliation Drift",
        Level.ACTION,
        condition=True,
        action="Compare the ledger with the broker",
        broker=True,
    ),
    "flatten_waiting": EventKind(
        "Flatten Waiting",
        Level.ACTION,
        condition=True,
        action="Check the working orders at the broker",
    ),
    "flatten_failed": EventKind(
        "Flatten Failed",
        Level.ACTION,
        action="Close open positions, then reset the halt",
        broker=True,
    ),
    "flatten_refused": EventKind(
        "Flatten Refused",
        Level.ACTION,
        action="Review the book, reset, flatten again",
    ),
    "poll_failing": EventKind(
        "Poll Failing",
        Level.ACTION,
        condition=True,
        action="Check the venue and the state store",
    ),
    "exit_skipped": EventKind(
        "Exit Skipped",
        Level.ACTION,
        action="Close the position at the broker",
    ),
    "contract_overdue": EventKind(
        "Contract Bars Overdue",
        Level.ACTION,
        action="Check expiry; close or roll",
    ),
    "roll_skipped": EventKind(
        "Roll Skipped While Halted",
        Level.ACTION,
        action="Flatten before the contract settles, then reset the halt",
        broker=True,
    ),
    "run_crashed": EventKind(
        "Run Crashed",
        Level.ACTION,
        action="Check the logs; it restarts itself",
    ),
    "startup_failed": EventKind(
        "Startup Failed",
        Level.ACTION,
        action="Fix what the reason names; it restarts itself",
    ),
    "decision_skipped": EventKind(
        "Decision Skipped",
        Level.ACTION,
        action="Check the position against the strategy's intent",
    ),
    # Ops channel, worth knowing; trading continues or waits on its own.
    "stale_data": EventKind("Stale Data", Level.NOTICE, condition=True, data=True),
    "fetch_failed": EventKind("Fetch Failed", Level.NOTICE, condition=True, data=True),
    "fetch_degraded": EventKind("Fetch Degraded", Level.NOTICE, condition=True, data=True),
    "market_data_not_ready": EventKind(
        "Market Data Not Ready", Level.NOTICE, condition=True, data=True
    ),
    "warmup_incomplete": EventKind("Warm-Up Incomplete", Level.NOTICE, condition=True, data=True),
    "reconciliation_skipped": EventKind(
        "Reconciliation Skipped", Level.NOTICE, condition=True, data=True, broker=True
    ),
    "entries_paused": EventKind("Entries Paused", Level.NOTICE, condition=True),
    "store_write_failing": EventKind("Store Write Failing", Level.NOTICE, condition=True),
    "group_failed": EventKind("Order Group Failed", Level.NOTICE),
    "entry_unfunded": EventKind("Entry Not Funded", Level.NOTICE, broker=True),
    "halt_reset_refused": EventKind("Halt Reset Refused", Level.NOTICE),
    "decision_bar_missing": EventKind("Decision Bar Missing", Level.NOTICE, data=True),
    # Records: only logged.
    "run_started": EventKind("Run Started", Level.RECORD),
    "run_stopped": EventKind("Run Stopped", Level.RECORD),
    "state_recovered": EventKind("State Recovered", Level.RECORD),
    "catch_up_bars": EventKind("Catch-Up Bars Skipped", Level.RECORD),
    "bar_rejected": EventKind("Bar Rejected", Level.RECORD, condition=True),
    "halt_progress": EventKind("Halt Progress", Level.RECORD),
}

# A fill whose adapter reports no fees books commission and tax from the cost model.
_ESTIMATED_FEES = "Fees: estimated from the cost model"

# The engine logs each cause at its own level where it happens; these lines
# record what was notified, so an operator's own halt is not an error.
# A push held back past this many waiting is the least current one: a long
# Telegram outage drops the oldest rather than growing without bound.
OUTBOX_SIZE = 200
# How long a shutdown waits for unsent notifications, after the account is
# released: short, so a stop signal's grace is spent on state, not messages.
CLOSE_TIMEOUT_SECONDS = 5.0


def _never_raises(method):
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception:
            logger.exception("Notification %s failed", method.__name__)
            return None

    return guarded


_LOG_LEVELS = {
    Level.ACTION: logging.WARNING,
    Level.NOTICE: logging.INFO,
    Level.RECORD: logging.INFO,
}


@dataclass(frozen=True)
class SummarySnapshot:
    """The account as the daily summary reports it, supplied by the engine."""

    positions: Mapping[str, float]
    equity: float
    state: str


@dataclass(frozen=True)
class _Line:
    """One event as it will read, in plain text: its title and its ``Label: value`` fields.

    The strategy and mode lead the fields of every message. ``item`` is the
    event's one line in a group, its title when unset; ``fill`` marks a trade,
    whose group is headed as trades filled; ``broker`` shows the account on the
    ops chat.
    """

    glyph: str
    title: str
    fields: tuple[str, ...] = ()
    ring: bool = False
    item: str = ""
    fill: bool = False
    broker: bool = False


@dataclass(frozen=True)
class _Out:
    """One push waiting for the sender: lines it may merge, or a finished message."""

    audience: Audience
    lines: tuple[_Line, ...] = ()
    text: str | None = None


class Alerts:
    """One run's notifications, pushed through ``notifier`` when it is enabled.

    Without a notifier everything is still logged and deduplicated,
    so the engine calls it the same way either way. With one, a sender thread
    delivers; ``LiveTrader.run`` closes it at the end, and whoever builds the
    trader closes it if that fails, so an alert about the failure goes out.
    """

    # A reason in the details; the title's key result is cut shorter.
    REASON_CHARS = 300
    KEY_CHARS = 32
    SUMMARY_HOUR = 8

    def __init__(
        self,
        notifier: Notifier | None = None,
        *,
        timezone: tzinfo = UTC,
    ) -> None:
        self._notifier = notifier
        self._tz = timezone
        self._strategy = ""
        self._account = ""
        self._currency = ""
        self._live = False
        self._clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self._inhibited: Callable[[], bool] = lambda: False
        self._lock = threading.RLock()
        self._problems: dict[str, PersistentAlerts] = {}
        # Callers only append here; the sender thread owns every wait and
        # send. Bounded, so a long Telegram outage drops the oldest.
        self._wake = threading.Condition(self._lock)
        self._outbox: deque[_Out] = deque(maxlen=OUTBOX_SIZE)
        self._dropped = 0
        self._closed = False
        self._abandoned = False
        self._entries = 0
        self._exits = 0
        self._realized_pnl = 0.0
        self._next_summary: datetime | None = None
        self._enabled = self._notifier_enabled()
        self._sender: threading.Thread | None = None
        if self._enabled:
            # Fails the construction, not a later push, if it cannot start.
            self._sender = threading.Thread(target=self._run_sender, name="notify", daemon=True)
            self._sender.start()

    def bind(
        self,
        *,
        strategy: str,
        account: str,
        live: bool,
        currency: str,
        clock: Callable[[], datetime],
        inhibited: Callable[[], bool],
    ) -> None:
        """Name the run every message is about, and take its clock and halt state."""
        self._strategy = strategy
        self._account = account
        self._live = live
        self._currency = currency
        self._clock = clock
        self._inhibited = inhibited

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _notifier_enabled(self) -> bool:
        # Read once: a broken notifier must not fail what it reports on.
        try:
            return self._notifier is not None and bool(self._notifier.enabled)
        except Exception:
            logger.exception("Notifier state unreadable; not pushing")
            return False

    # --- Firing events ---
    #
    # Every public call below is reached from order handling, halts, resets
    # and flattens: a notification failure is logged, never raised.

    @_never_raises
    def fire(
        self,
        kind: str,
        reason: str,
        *,
        symbol: str | None = None,
        subject: Hashable = None,
        content: str | None = None,
        key: str | None = None,
    ) -> None:
        """Report event ``kind`` for ``symbol``, ``subject`` naming one of several (an order).

        ``key`` is the event's key result in its headline, at most
        ``KEY_CHARS`` characters (``TXFR1 order timeout``); the symbol when unset.
        A condition is one problem per kind, symbol and subject: it pushes when
        it opens or its ``content`` changes (unset, it never changes), then as
        its level says until resolved. Any other kind pushes every time.
        """
        spec = EVENTS[kind]
        if spec.condition:
            self._tracker(kind).fire(
                (symbol, subject), reason, content=content or "", short=key or ""
            )
        else:
            self._emit(kind, symbol, reason, key=key or "")

    @_never_raises
    def adopt(
        self, kind: str, reason: str, *, symbol: str | None = None, subject: Hashable = None
    ) -> None:
        """Open condition ``kind`` without pushing: a problem announced before a restart.

        Its later resolution is then pushed as for one opened in this process.
        """
        self._tracker(kind).adopt((symbol, subject), reason)

    @_never_raises
    def hold(self, kind: str, *, symbol: str | None = None, subject: Hashable = None) -> None:
        """Keep condition ``kind`` open without pushing, restarting its hold-down."""
        if kind in self._problems:
            self._problems[kind].hold((symbol, subject))

    @_never_raises
    def clear(self, kind: str, *, symbol: str | None = None, subject: Hashable = None) -> None:
        """Condition ``kind`` did not hold now; it resolves once clear for the repeat interval."""
        if kind in self._problems:
            self._problems[kind].clear((symbol, subject))

    @_never_raises
    def resolve(self, kind: str, *, symbol: str | None = None, subject: Hashable = None) -> None:
        """Condition ``kind`` has ended."""
        if kind in self._problems:
            self._problems[kind].resolve((symbol, subject))

    @_never_raises
    def retain(self, kind: str, subjects: Container[Hashable]) -> None:
        """End every open ``kind`` whose subject is not in ``subjects``, as ``PersistentAlerts.retain``."""
        if kind in self._problems:
            self._problems[kind].retain(_SubjectIn(subjects))

    # --- Trades ---

    @_never_raises
    def entry(
        self,
        *,
        symbol: str,
        side: str,
        price: float,
        quantity: float | None,
        notional: float | None,
        fees_estimated: bool = False,
    ) -> None:
        """A position opened or added to."""
        self._push(
            "strategy",
            [self._entry_line(symbol, side, price, quantity, notional, fees_estimated)],
        )

    @_never_raises
    def exit(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        net_pnl: float,
        net_return: float,
        entry_at: datetime,
        exit_at: datetime,
        quantity: float | None = None,
        partial: bool = False,
        fees_estimated: bool = False,
    ) -> None:
        """A position closed or reduced, with its realized P&L and how long it was held.

        ``net_return`` is in percentage points, as ``TradeResult.net_return`` is.
        """
        line = self._exit_line(
            symbol,
            side,
            entry_price,
            exit_price,
            net_pnl,
            net_return,
            exit_at - entry_at,
            quantity,
            partial,
            fees_estimated,
        )
        self._push("strategy", [line])

    @_never_raises
    def fills(self, fills: Sequence[Mapping[str, object]]) -> None:
        """Many fills of one decision cycle, as one message."""
        lines = [
            self._exit_line(
                str(fill["symbol"]),
                str(fill["side"]),
                float(fill["entry_price"]),  # type: ignore[arg-type]
                float(fill["exit_price"]),  # type: ignore[arg-type]
                float(fill["net_pnl"]),  # type: ignore[arg-type]
                float(fill["net_return"]),  # type: ignore[arg-type]
                fill["exit_at"] - fill["entry_at"],  # type: ignore[operator]
                fill.get("quantity"),  # type: ignore[arg-type]
                bool(fill.get("partial")),
                bool(fill.get("fees_estimated")),
            )
            if fill["type"] == "exit"
            else self._entry_line(
                str(fill["symbol"]),
                str(fill["side"]),
                float(fill["price"]),  # type: ignore[arg-type]
                fill.get("quantity"),  # type: ignore[arg-type]
                fill.get("notional"),  # type: ignore[arg-type]
                bool(fill.get("fees_estimated")),
            )
            for fill in fills
        ]
        self._push("strategy", lines)

    def _entry_line(
        self,
        symbol: str,
        side: str,
        price: float,
        quantity: float | None,
        notional: float | None,
        fees_estimated: bool = False,
    ) -> _Line:
        side_upper = side.upper()
        long = "LONG" in side_upper
        verb = "Add" if "ADD" in side_upper else "Open"
        size = f" {format_exact(quantity)}" if quantity is not None else ""
        title = f"{verb} {'Long' if long else 'Short'}{size} {symbol} @ {format_exact(price)}"
        fields = (f"Notional: ~{_num(notional)} {self._currency}",) if notional is not None else ()
        item = title
        if fees_estimated:
            fields += (_ESTIMATED_FEES,)
            item += " · fees estimated"
        with self._lock:
            self._entries += 1
        logger.info("%s", "; ".join([title, *fields]))
        return _Line("", title, fields, item=item, fill=True)

    def _exit_line(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        net_pnl: float,
        net_return: float,
        held: timedelta,
        quantity: float | None = None,
        partial: bool = False,
        fees_estimated: bool = False,
    ) -> _Line:
        size = f" {format_exact(quantity)}" if quantity is not None else ""
        verb = "Reduce" if partial else "Close"
        title = f"{verb} {side.capitalize()}{size} {symbol} @ {format_exact(exit_price)}"
        pnl = f"{_num(net_pnl, signed=True)} {self._currency}"
        fields = (
            f"P&L: {pnl} ({net_return:+.2f}%)",
            f"Open price: {format_exact(entry_price)}",
            f"Held: {_span(held)}",
        )
        item = f"{title} · {pnl}"
        if fees_estimated:
            fields += (_ESTIMATED_FEES,)
            item += " · fees estimated"
        with self._lock:
            self._realized_pnl += net_pnl
            self._exits += 1
        logger.info("%s; %s", title, "; ".join(fields))
        return _Line("", title, fields, item=item, fill=True)

    # --- Daily summary ---

    def summary_due(self) -> bool:
        """Whether the daily summary is due; the first call starts its window."""
        now = self._clock()
        if self._next_summary is None:
            self._next_summary = self._summary_after(now)
            return False
        return now >= self._next_summary

    def send_summary(self, snapshot: SummarySnapshot) -> None:
        """Push both summaries for the window since the last one, then start the next."""
        with self._lock:
            entries, exits, realized = self._entries, self._exits, self._realized_pnl
            self._entries = self._exits = 0
            self._realized_pnl = 0.0
            self._next_summary = self._summary_after(self._clock())
        held = [
            f"{symbol} {format_exact(quantity, signed=True)}"
            for symbol, quantity in snapshot.positions.items()
        ]
        strategy_line = _Line(
            _glyph(EVENTS["strategy_summary"]),
            f"Daily Summary · {_num(realized, signed=True)} {self._currency}",
            (
                f"Trades: {entries} {'entry' if entries == 1 else 'entries'}"
                f" · {exits} {'exit' if exits == 1 else 'exits'}",
                f"Equity: {_num(snapshot.equity)} {self._currency}",
                f"Position: {', '.join(held) or 'flat'}",
            ),
        )
        # One entry per kind, naming its symbols: several orders stuck on one
        # symbol read as one problem to look at.
        open_now = []
        for kind, tracker in self._problems.items():
            keys = list(tracker)
            if EVENTS[kind].audience != "ops" or not keys:
                continue
            symbols = sorted({symbol for symbol, _subject in keys if symbol})
            open_now.append(EVENTS[kind].name + (f" ({', '.join(symbols)})" if symbols else ""))
        ops_line = _Line(
            _glyph(EVENTS["ops_summary"]),
            f"Daily Summary · {snapshot.state}",
            (f"Unresolved: {_names(open_now) or 'none'}",),
        )
        self._post(_Out("strategy", text=self._compose("strategy", [strategy_line])))
        self._post(_Out("ops", text=self._compose("ops", [ops_line])))

    def _summary_after(self, now: datetime) -> datetime:
        local = now.astimezone(self._tz)
        day = local.date()
        due = datetime.combine(day, time(self.SUMMARY_HOUR), tzinfo=self._tz)
        if due <= local:
            due = datetime.combine(
                day + timedelta(days=1), time(self.SUMMARY_HOUR), tzinfo=self._tz
            )
        return due.astimezone(UTC)

    def format_time(self, ts: datetime) -> str:
        """``ts`` as local time in the notification time zone, unlabelled."""
        return f"{ts.astimezone(self._tz):%Y-%m-%d %H:%M}"

    # --- Delivery ---

    @_never_raises
    def close(self, timeout: float = CLOSE_TIMEOUT_SECONDS) -> None:
        """Stop the sender, letting it send what it holds for at most ``timeout`` seconds.

        A slow or refusing Telegram must not hold a shutdown past its stop
        signal's grace: what is still unsent then is dropped and logged.
        Nothing is pushed after this; a second call does nothing.
        """
        with self._wake:
            if self._closed:
                return
            self._closed = True
            self._wake.notify_all()
        if self._sender is not None:
            self._sender.join(timeout)
        in_flight = self._sender is not None and self._sender.is_alive()
        with self._wake:
            self._abandoned = True
            unsent = len(self._outbox)
            # The send still running when the wait ended may not arrive.
            unsent += int(in_flight)
            self._outbox.clear()
            dropped = self._dropped
        if unsent or dropped:
            logger.warning(
                "Notifications not sent: %d unsent at shutdown, %d dropped while the "
                "queue was full",
                unsent,
                dropped,
            )

    def _tracker(self, kind: str) -> PersistentAlerts:
        tracker = self._problems.get(kind)
        if tracker is None:
            tracker = PersistentAlerts(
                lambda firing: self._on_firing(kind, firing),
                self._clock_now,
                repeat=_pages(EVENTS[kind]),
            )
            self._problems[kind] = tracker
        return tracker

    def _clock_now(self) -> datetime:
        return self._clock()

    def _on_firing(self, kind: str, firing: Firing) -> None:
        symbol, _subject = firing.key  # type: ignore[misc]
        self._emit(
            kind,
            symbol,
            firing.message,
            resolved=firing.resolved,
            firing=firing,
        )

    def _emit(
        self,
        kind: str,
        symbol: str | None,
        message: str,
        *,
        resolved: bool = False,
        key: str = "",
        firing: Firing | None = None,
    ) -> None:
        spec = EVENTS[kind]
        reason = with_symbol(symbol, message)
        name = f"{spec.name} Resolved" if resolved else spec.name
        logger.log(logging.INFO if resolved else _LOG_LEVELS[spec.level], "%s: %s", name, reason)
        if spec.level is Level.RECORD or (resolved and not _pages(spec)):
            return
        if spec.data and self._inhibited():
            logger.info("%s not pushed: the account is halted or its session lost", name)
            return
        glyph = RESOLVED_GLYPH if resolved else _glyph(spec)
        ring = spec.level is Level.ACTION and not resolved and self._live
        line = self._alert_line(spec, symbol, message, glyph, ring, key, firing)
        self._push(spec.audience, [line])

    def _alert_line(
        self,
        spec: EventKind,
        symbol: str | None,
        message: str,
        glyph: str,
        ring: bool,
        key: str,
        firing: Firing | None,
    ) -> _Line:
        """The event as it reads: its key result in the title, the rest as fields."""
        if firing is None:
            reason, short = message, key
        else:
            reason, short = firing.reason, firing.short
        short = short or symbol or ""
        if firing is not None and firing.resolved:
            title = f"{spec.name} resolved"
            if firing.lasted is not None:
                title += f" · after {_span(firing.lasted)}"
            return _Line(glyph, title, (f"Seen: {times(firing.seen)}",), broker=spec.broker)
        led = _clip(_without_code(reason), self.REASON_CHARS)
        title = f"{spec.name} · {_clip(short, self.KEY_CHARS)}" if short else spec.name
        fields = [f"{spec.reason_label}: {led}"] if spec.reason_label else []
        if spec.action:
            action = f"{spec.action_label}: {spec.action}"
            fields = [*fields, action] if spec.action_last else [action, *fields]
        if firing is not None and firing.repeat and firing.lasted is not None:
            fields += [f"Ongoing: {_span(firing.lasted)}", f"Seen: {times(firing.seen)}"]
        return _Line(glyph, title, tuple(fields), ring, broker=spec.broker)

    def _push(self, audience: Audience, lines: list[_Line]) -> None:
        self._post(_Out(audience, lines=tuple(lines)))

    def _post(self, out: _Out) -> None:
        """Queue ``out`` for the sender: the only delivery work done on the caller's thread."""
        if not self._enabled:
            return
        with self._wake:
            if self._closed:
                logger.warning("Notification after shutdown not sent: %s", out)
                return
            if len(self._outbox) == self._outbox.maxlen:
                self._dropped += 1
                if self._dropped == 1:
                    logger.warning("Notification queue full; dropping the oldest")
            self._outbox.append(out)
            self._wake.notify_all()

    def _compose(self, audience: Audience, lines: Sequence[_Line]) -> str:
        """The message for ``lines`` of one audience, as Telegram HTML.

        A bold title, then one expandable quote of ``Label: value`` lines, the
        strategy and mode first. One event is its own fields; several are one
        line each under a count.
        """
        body = [f"Strategy: {self._strategy}", f"Mode: {'LIVE' if self._live else 'SIM'}"]
        if len(lines) == 1:
            line = lines[0]
            glyph, title = line.glyph, line.title
            body += line.fields
            if audience == "ops" and line.broker and self._account:
                body.append(f"Account: {self._account}")
        else:
            if all(line.fill for line in lines):
                glyph, title = "", f"{len(lines)} trades filled"
            else:
                # The most urgent mark in the group heads it.
                glyphs = {line.glyph for line in lines}
                glyph = next((g for g in ("🔴", "🟡", RESOLVED_GLYPH) if g in glyphs), "")
                title = f"{len(lines)} {'alerts' if audience == 'ops' else 'updates'}"
            body += (_marked(line.glyph, line.item or line.title) for line in lines)
        quote = "\n".join(_esc(line) for line in body)
        return f"{_marked(glyph, f'<b>{_esc(title)}</b>')}\n<blockquote expandable>{quote}</blockquote>"

    def _run_sender(self) -> None:
        """Send what is queued, one audience at a time, everything queued for it as one message.

        No time window: pushes that queue up during a send, or in one burst,
        go out together, and a lone push goes out at once.
        """
        while True:
            with self._wake:
                while not self._outbox:
                    if self._closed:
                        return
                    self._wake.wait()
                if self._abandoned:
                    return
                out = self._take()
            if out.text is not None:
                self._send(out.audience, out.text, False)
            else:
                self._send(out.audience, self._compose(out.audience, out.lines), _rings(out.lines))

    def _take(self) -> _Out:
        """Under the lock: the oldest push, merged with every later one of its audience.

        A finished message, such as a summary, goes alone.
        """
        out = self._outbox.popleft()
        if out.text is not None:
            return out
        later = [o for o in self._outbox if o.audience == out.audience and o.text is None]
        for o in later:
            self._outbox.remove(o)
        return _Out(out.audience, lines=out.lines + tuple(line for o in later for line in o.lines))

    def _send(self, audience: Audience, text: str, ring: bool) -> None:
        notifier = self._notifier
        assert notifier is not None
        try:
            notifier.send_message(text, audience=audience, silent=not ring)
        except Exception:
            logger.exception("Notification to %s not sent", audience)


def with_symbol(symbol: str | None, message: str) -> str:
    """The reason line: ``message`` led by ``symbol`` unless it already names it first."""
    if not symbol or message.startswith(f"{symbol} ") or message.startswith(f"{symbol}:"):
        return message
    return f"{symbol}: {message}"


class _SubjectIn:
    """A key container matching the ``(symbol, subject)`` keys whose subject is in ``subjects``."""

    def __init__(self, subjects: Container[Hashable]) -> None:
        self._subjects = subjects

    def __contains__(self, key: object) -> bool:
        return isinstance(key, tuple) and key[1] in self._subjects


def _pages(spec: EventKind) -> bool:
    """Whether a lasting ``spec`` repeats and pushes its resolution: an ops action.

    The strategy chat's Stopped Trading neither repeats nor resolves; Resumed
    Trading says it ended.
    """
    return spec.level is Level.ACTION and spec.audience == "ops"


def _glyph(spec: EventKind) -> str:
    return GLYPHS[spec.level] if spec.glyph is None else spec.glyph


def _marked(glyph: str, text: str) -> str:
    return f"{glyph} {text}" if glyph else text


def _esc(text: str) -> str:
    """``text`` safe inside Telegram HTML: only ``&``, ``<`` and ``>`` need escaping."""
    return html.escape(text, quote=False)


def _num(value: float, *, signed: bool = False) -> str:
    """Money: ``value`` with thousands separators, at most two decimals, none trailing."""
    return _trimmed(value, 2, signed)


def format_exact(value: float, *, signed: bool = False) -> str:
    """A quantity or price: up to eight decimals, none trailing, so 0.004 stays 0.004."""
    return _trimmed(value, 8, signed)


def _trimmed(value: float, places: int, signed: bool) -> str:
    rounded = round(float(value), places) or 0.0  # no "-0"
    text = f"{rounded:+,.{places}f}" if signed else f"{rounded:,.{places}f}"
    return text.rstrip("0").rstrip(".")


def _names(names: Sequence[str]) -> str:
    """At most ``SUMMARY_NAMES`` of ``names``, then how many more."""
    shown = ", ".join(names[:SUMMARY_NAMES])
    return f"{shown} +{len(names) - SUMMARY_NAMES} more" if len(names) > SUMMARY_NAMES else shown


def _span(elapsed: timedelta) -> str:
    """``elapsed`` as its largest unit and the next when it is not zero: ``2d 4h``, ``1h``, ``42m``."""
    minutes = max(int(elapsed.total_seconds()) // 60, 0)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m" if minutes else "<1m"


# The ops summary names this many unresolved problems, then how many more.
SUMMARY_NAMES = 5

# A leading ``Code Name: `` or ``SYMBOL: `` of a reason, which the title says already.
_CODE_PREFIX = re.compile(r"(?:[A-Z][A-Za-z0-9-]*(?: [A-Z][A-Za-z0-9-]*)*: )+")


def _without_code(reason: str) -> str:
    """``reason`` without its leading code or symbol labels, as long as something is left."""
    found = _CODE_PREFIX.match(reason)
    return reason[found.end() :] if found and found.end() < len(reason) else reason


def _rings(lines: Sequence[_Line]) -> bool:
    return any(line.ring for line in lines)


def _clip(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters, its end cut.

    A venue's error text can run to a whole HTTP body. The cause comes first,
    so it is what stays; the full text stays in the log.
    """
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
