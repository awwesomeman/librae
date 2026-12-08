"""What a run pushes to people: which events, to whom, how loud, in what words.

Every notification names an event kind in ``EVENTS``, which fixes its level,
audience and name, so the same thing always reads the same. Shaped like
common alerting practice: ring only for what needs a person, a severity and a
dedup key per alert, and Alertmanager's grouping, inhibition and resolved
notice (``PersistentAlerts`` cites its documentation).

- ``ACTION`` (🔴) needs a person and rings in live; a repeat follows every
  ``REPEAT_INTERVAL`` while it lasts, and ✅ once when it clears.
- ``NOTICE`` (🟡) is pushed once per problem, silently; its end is only
  counted in the daily digest.
- ``RECORD`` is never pushed: it is logged and counted in the digest.

Those three marks are the only ones: trades and digests carry none, so 🔴
never reads as a loss (P&L is a signed number). On the strategy channel,
Stopped Trading is an action and Resumed Trading its ✅; neither repeats.

A simulation never rings. One sender thread delivers: a lone push goes out
at once, and pushes for one audience that queue up meanwhile, in a burst or
behind a slow send, go out as one message. Data-class notices are held back
while the account is halted or its broker session is lost, and a daily
digest goes to both audiences at ``DIGEST_HOUR`` in the configured time zone.
Nothing here reads the engine: ``LiveTrader`` binds its identity, clock and
halt state.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections import Counter, deque
from collections.abc import Callable, Container, Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from enum import StrEnum

from librae.live.interfaces import Audience, Notifier
from librae.live.persistent_alerts import Firing, PersistentAlerts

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


EVENTS: Mapping[str, EventKind] = {
    # Strategy channel: what the strategy did, silent and unmarked.
    "entry_long": EventKind("Entry Long", Level.NOTICE, "strategy", glyph=""),
    "entry_short": EventKind("Entry Short", Level.NOTICE, "strategy", glyph=""),
    "exit": EventKind("Exit", Level.NOTICE, "strategy", glyph=""),
    "fills": EventKind("Fills", Level.NOTICE, "strategy", glyph=""),
    # A condition, so a halt inside a halt tells the strategy chat once.
    "trading_stopped": EventKind("Stopped Trading", Level.ACTION, "strategy", condition=True),
    "trading_resumed": EventKind("Resumed Trading", Level.NOTICE, "strategy", glyph=RESOLVED_GLYPH),
    "strategy_digest": EventKind("Daily Digest", Level.NOTICE, "strategy", glyph=""),
    "ops_digest": EventKind("Daily Digest", Level.NOTICE, glyph=""),
    # Ops channel, needs a person.
    "halted": EventKind(
        "Halted",
        Level.ACTION,
        condition=True,
        action="Find the cause in the logs or console, then reset the halt.",
    ),
    "broker_session_lost": EventKind(
        "Broker Session Lost",
        Level.ACTION,
        condition=True,
        action="The run restarts itself; check the broker login if this repeats.",
    ),
    "order_stuck": EventKind(
        "Order Stuck",
        Level.ACTION,
        condition=True,
        action="Check the order at the broker; cancel it there if it must not fill.",
    ),
    "order_report_not_applied": EventKind(
        "Order Report Not Applied",
        Level.ACTION,
        condition=True,
        action="Compare the order and its position at the broker with the ledger.",
    ),
    "reconciliation_drift": EventKind(
        "Reconciliation Drift",
        Level.ACTION,
        condition=True,
        action="Compare the ledger with the broker statement.",
    ),
    "flatten_waiting": EventKind(
        "Flatten Waiting",
        Level.ACTION,
        condition=True,
        action="Check the working orders at the broker.",
    ),
    "flatten_failed": EventKind(
        "Flatten Failed",
        Level.ACTION,
        action="Close the positions left open at the broker, then reset the halt.",
    ),
    "flatten_refused": EventKind(
        "Flatten Refused",
        Level.ACTION,
        action="Review the book, reset the halt, then request the flatten again.",
    ),
    "poll_failing": EventKind(
        "Poll Failing",
        Level.ACTION,
        condition=True,
        action="Check the venue and the state store; each cycle retries.",
    ),
    "exit_skipped": EventKind(
        "Exit Skipped",
        Level.ACTION,
        action="Close the position at the broker if it must not stay open.",
    ),
    "contract_overdue": EventKind(
        "Contract Bars Overdue",
        Level.ACTION,
        action="Check whether the contract expired; close or roll the position.",
    ),
    "run_crashed": EventKind(
        "Run Crashed",
        Level.ACTION,
        action="Check the logs; the supervisor restarts the run.",
    ),
    "startup_failed": EventKind(
        "Startup Failed",
        Level.ACTION,
        action="Check the database and its schema revision.",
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
        "Reconciliation Skipped", Level.NOTICE, condition=True, data=True
    ),
    "entries_paused": EventKind("Entries Paused", Level.NOTICE, condition=True),
    "store_write_failing": EventKind("Store Write Failing", Level.NOTICE, condition=True),
    "group_failed": EventKind("Order Group Failed", Level.NOTICE),
    "entry_unfunded": EventKind("Entry Not Funded", Level.NOTICE),
    "halt_reset_refused": EventKind("Halt Reset Refused", Level.NOTICE),
    # Records: logged and counted in the digest, never pushed.
    "run_started": EventKind("Run Started", Level.RECORD),
    "run_stopped": EventKind("Run Stopped", Level.RECORD),
    "state_recovered": EventKind("State Recovered", Level.RECORD),
    "catch_up_bars": EventKind("Catch-Up Bars Skipped", Level.RECORD),
    "bar_rejected": EventKind("Bar Rejected", Level.RECORD, condition=True),
    "halt_progress": EventKind("Halt Progress", Level.RECORD),
}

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
class DigestSnapshot:
    """The account as the daily digest reports it, supplied by the engine."""

    positions: Mapping[str, float]
    equity: float
    equity_change: float
    bars: int
    state: str


@dataclass(frozen=True)
class _Line:
    glyph: str
    name: str
    reason: str
    action: str | None = None
    ring: bool = False


@dataclass(frozen=True)
class _Out:
    """One push waiting for the sender: lines it may merge, or a finished message."""

    audience: Audience
    lines: tuple[_Line, ...] = ()
    text: str | None = None


class Alerts:
    """One run's notifications, pushed through ``notifier`` when it is enabled.

    Without a notifier everything is still logged, deduplicated and counted,
    so the engine calls it the same way either way. With one, a sender thread
    delivers; ``LiveTrader.run`` closes it at the end, and whoever builds the
    trader closes it if that fails, so an alert about the failure goes out.
    """

    REASON_CHARS = 200
    DIGEST_HOUR = 8

    def __init__(
        self,
        notifier: Notifier | None = None,
        *,
        timezone: tzinfo = UTC,
        console_url: str | None = None,
    ) -> None:
        self._notifier = notifier
        self._tz = timezone
        self._console_url = console_url or None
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
        self._counts: Counter[str] = Counter()
        self._resolved: Counter[str] = Counter()
        self._realized_pnl = 0.0
        self._digest_since: datetime | None = None
        self._next_digest: datetime | None = None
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
    ) -> None:
        """Report event ``kind`` for ``symbol``, ``subject`` naming one of several (an order).

        A condition is one problem per kind, symbol and subject: it pushes when
        it opens or its ``content`` changes (unset, it never changes), then as
        its level says until resolved. Any other kind pushes every time.
        """
        spec = EVENTS[kind]
        if spec.condition:
            self._tracker(kind).fire((symbol, subject), reason, content=content or "")
        else:
            self._emit(kind, symbol, reason)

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
    ) -> None:
        """A position opened or added to."""
        self._push("strategy", [self._entry_line(symbol, side, price, quantity, notional)])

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
        periods_held: int,
    ) -> None:
        """A position closed, with its realized P&L."""
        line = self._exit_line(
            symbol, side, entry_price, exit_price, net_pnl, net_return, periods_held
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
                int(fill["periods_held"]),  # type: ignore[call-overload]
            )
            if fill["type"] == "exit"
            else self._entry_line(
                str(fill["symbol"]),
                str(fill["side"]),
                float(fill["price"]),  # type: ignore[arg-type]
                fill.get("quantity"),  # type: ignore[arg-type]
                fill.get("notional"),  # type: ignore[arg-type]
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
    ) -> _Line:
        side_upper = side.upper()
        long = "LONG" in side_upper
        verb = "added" if "ADD" in side_upper else "opened"
        size = f" {quantity:g}" if quantity is not None else ""
        value = f" (~{notional:,.0f} {self._currency})" if notional is not None else ""
        reason = f"{symbol}: {'long' if long else 'short'} {verb}{size} @ {price:,.2f}{value}"
        kind = "entry_long" if long else "entry_short"
        self._count(kind)
        logger.info("%s: %s", EVENTS[kind].name, reason)
        return _Line("", EVENTS[kind].name, reason)

    def _exit_line(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        net_pnl: float,
        net_return: float,
        periods_held: int,
    ) -> _Line:
        reason = (
            f"{symbol}: {side.lower()} closed @ {exit_price:,.2f} (entry {entry_price:,.2f}), "
            f"P&L {net_pnl:+,.2f} {self._currency} ({net_return:+.2%}), "
            f"held {periods_held} bars"
        )
        with self._lock:
            self._realized_pnl += net_pnl
        self._count("exit")
        logger.info("Exit: %s", reason)
        return _Line("", EVENTS["exit"].name, reason)

    # --- Daily digest ---

    def digest_due(self) -> bool:
        """Whether the daily digest is due; the first call starts its window."""
        now = self._clock()
        if self._next_digest is None:
            self._digest_since = now
            self._next_digest = self._digest_after(now)
            return False
        return now >= self._next_digest

    def send_digest(self, snapshot: DigestSnapshot) -> None:
        """Push both digests for the window since the last one, then start the next."""
        now = self._clock()
        since = self.format_time(self._digest_since or now)
        with self._lock:
            counts, resolved = self._counts, self._resolved
            realized = self._realized_pnl
            self._counts, self._resolved, self._realized_pnl = Counter(), Counter(), 0.0
            self._digest_since = now
            self._next_digest = self._digest_after(now)
        positions = (
            ", ".join(f"{symbol} {quantity:+g}" for symbol, quantity in snapshot.positions.items())
            or "flat"
        )
        self._post(
            _Out(
                "strategy",
                text=self._message(
                    EVENTS["strategy_digest"],
                    [
                        f"Since {since}: {counts['entry_long'] + counts['entry_short']} entries, "
                        f"{counts['exit']} exits, "
                        f"realized P&L {realized:+,.2f} {self._currency}",
                        f"Positions: {positions} · Equity {snapshot.equity:,.2f} {self._currency} "
                        f"({snapshot.equity_change:+,.2f} over {snapshot.bars:,} bars)",
                    ],
                ),
            )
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
        events = [
            f"{EVENTS[kind].name} {count}"
            + (f" ({resolved[kind]} resolved)" if resolved.get(kind) else "")
            for kind, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            if EVENTS[kind].audience == "ops"
        ]
        self._post(
            _Out(
                "ops",
                text=self._message(
                    EVENTS["ops_digest"],
                    [
                        f"State: {snapshot.state} · Unresolved: {_first(open_now) or 'none'}",
                        f"Since {since}: {_first(events) or 'no events'}",
                    ],
                ),
            )
        )

    def _digest_after(self, now: datetime) -> datetime:
        local = now.astimezone(self._tz)
        day = local.date()
        due = datetime.combine(day, time(self.DIGEST_HOUR), tzinfo=self._tz)
        if due <= local:
            due = datetime.combine(day + timedelta(days=1), time(self.DIGEST_HOUR), tzinfo=self._tz)
        return due.astimezone(UTC)

    def format_time(self, ts: datetime) -> str:
        """``ts`` in the notification time zone, labelled by its UTC offset.

        Not the zone's abbreviation: Asia/Taipei's ``CST`` also names US
        Central and China time.
        """
        local = ts.astimezone(self._tz)
        return f"{local:%Y-%m-%d %H:%M} {_utc_offset(local)}"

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
        self._emit(kind, symbol, firing.message, repeat=firing.repeat, resolved=firing.resolved)

    def _count(self, kind: str, *, resolved: bool = False) -> None:
        with self._lock:
            (self._resolved if resolved else self._counts)[kind] += 1

    def _emit(
        self,
        kind: str,
        symbol: str | None,
        message: str,
        *,
        repeat: bool = False,
        resolved: bool = False,
    ) -> None:
        spec = EVENTS[kind]
        reason = with_symbol(symbol, message)
        if not repeat:
            self._count(kind, resolved=resolved)
        name = f"{spec.name} Resolved" if resolved else spec.name
        logger.log(logging.INFO if resolved else _LOG_LEVELS[spec.level], "%s: %s", name, reason)
        if spec.level is Level.RECORD or (resolved and not _pages(spec)):
            return
        if spec.data and self._inhibited():
            logger.info("%s not pushed: the account is halted or its session lost", name)
            return
        glyph = RESOLVED_GLYPH if resolved else _glyph(spec)
        ring = spec.level is Level.ACTION and not resolved and self._live
        action = None if resolved else spec.action
        self._push(spec.audience, [_Line(glyph, name, reason, action, ring)])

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

    def _render(self, audience: Audience, lines: Sequence[_Line]) -> str:
        if len(lines) == 1:
            line = lines[0]
            body = [_clip(line.reason, self.REASON_CHARS)]
            if line.action:
                body.append(line.action)
            return self._message_text(line.glyph, line.name, body)
        glyphs = {line.glyph for line in lines}
        trades = {EVENTS[kind].name for kind in ("entry_long", "entry_short", "exit")}
        if all(line.name in trades for line in lines):
            head, noun = "", EVENTS["fills"].name
        else:
            # The most urgent mark in the group heads it.
            head = next((g for g in ("🔴", "🟡", RESOLVED_GLYPH) if g in glyphs), "")
            noun = "Alerts" if audience == "ops" else "Updates"
        return self._message_text(
            head,
            f"{len(lines)} {noun}",
            [
                _marked(line.glyph, f"{line.name} — {_clip(line.reason, self.REASON_CHARS)}")
                for line in lines
            ],
        )

    def _message(self, spec: EventKind, body: list[str]) -> str:
        return self._message_text(_glyph(spec), spec.name, body)

    def _message_text(self, glyph: str, name: str, body: list[str]) -> str:
        mode = "LIVE" if self._live else "SIM"
        title = f"[{mode}] {self._strategy}·{self._account} — {name}"
        lines = [_marked(glyph, title), *body]
        if self._console_url:
            lines.append(self._console_url)
        return "\n".join(lines)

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
                self._send(out.audience, self._render(out.audience, out.lines), _rings(out.lines))

    def _take(self) -> _Out:
        """Under the lock: the oldest push, merged with every later one of its audience.

        A finished message, such as a digest, goes alone.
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


# The digest lists at most this many items a line, so it stays readable.
DIGEST_ITEMS = 5


def _first(items: Sequence[str]) -> str:
    shown = ", ".join(items[:DIGEST_ITEMS])
    rest = len(items) - DIGEST_ITEMS
    return f"{shown}, and {rest} more" if rest > 0 else shown


def _utc_offset(local: datetime) -> str:
    offset = local.utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds()) // 60
    if minutes == 0:
        return "UTC"
    sign = "+" if minutes > 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")


def _rings(lines: Sequence[_Line]) -> bool:
    return any(line.ring for line in lines)


def _clip(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters, its middle cut.

    A venue's error text can run to a whole HTTP body. The cause comes first
    and a repeat's duration last, so both ends are kept; the full text stays
    in the log.
    """
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = limit * 3 // 5
    tail = limit - head - 3
    return f"{text[:head]} … {text[-tail:]}"
