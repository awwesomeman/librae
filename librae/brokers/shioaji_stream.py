"""Minute bars for a live Shioaji poll, built from its tick subscription.

Shioaji's ``kbars()`` serves after-hours analysis: it is capped at 270
queries during the session, and live data is to come from the quote
subscription, which costs no traffic
(https://sinotrade.github.io/zh/tutor/limit/). So a live poll is answered
from subscribed ticks, aggregated into the minutes ``kbars()`` would return,
and ``kbars()`` settles only the minutes the stream cannot vouch for. This is
NautilusTrader's request-then-subscribe split for bars
(https://github.com/nautechsystems/nautilus_trader/blob/develop/docs/concepts/data/index.md),
and Shioaji's quote manager tutorial, whose tick callback only appends and
whose reader aggregates
(https://sinotrade.github.io/zh/tutor/advanced/quote_manager_basic/).

A trade belongs to the minute it happened in, start included and end
excluded; a print in the minute after a segment closes (TAIFEX's closing
auction, stamped 13:45:00.024 on 2026-11-05) belongs to the segment's last
minute. Built that way from historical ticks, TXFR1 for the trading days
2026-11-04 and 2026-11-05 and MXFR1 for 2026-11-05, all 3,414 minutes equal
``kbars()``.

A tick whose cumulative volume follows the previous tick's shows that no
trade between them was missed. ``kbars()`` settles what that cannot show:
the minutes before the subscription, the minutes around a tick that does not
follow on or a lost connection, and each segment's last minutes, which no
later tick of the segment follows. Until then a minute is not served as
complete. NautilusTrader's order-book recovery treats a sequence gap the same
way: stop emitting, recover once from a snapshot, resume
(https://github.com/nautechsystems/nautilus_trader/blob/develop/docs/developer_guide/adapters.md).
A trade missed after a thin contract's last tick shows only at its next
tick, so its minute can be released short and is then revised.

``kbars()`` is asked for such minutes ``SEGMENT_END_SETTLE`` after the last of
them closed. The first of them is worth asking for sooner, once the stream has
traded in a later minute, since an answer holding a later minute settles those
before it: a decision after a restart waits on the minute its subscription
began in, and at a session's close the settled refill comes too late for it.
An early answer still short of what the book holds is not taken.

A ``kbars()`` query that fails, or answers without moving the settled
point on (empty, or running behind the stream), is asked again twice as
long after, up to an hour: Shioaji answers empty once a query limit is
exceeded (https://sinotrade.github.io/zh/tutor/limit/), and a fixed pace
spends the budget on answers that settle nothing. Until an answer moves it
on, a poll for complete bars raises, so the caller sees a failing feed
rather than one that answers on time with nothing new.

Any error the SDK raises counts toward a lost session, whichever call
raised it: ``kbars()``, ``subscribe()``, ``unsubscribe()`` or a live poll's
contract lookup. Its type mostly says nothing about the session: on
2026-12-07 every ``kbars()`` from a night close on raised
``ShioajiConnectionError`` ("SessionNotEstablished") until the process was
restarted, eight hours later, and on 2026-12-09 every poll raised
``ShioajiValueError`` from the SDK's contracts API, with the same subcode,
for eight and a half hours. Once calls have kept failing for
``_SESSION_LOST_AFTER_NS`` with none going through, the first poll that
fails while the session is due ends the process with
``BrokerSessionLostError``. An ``AuthError`` does say: the call had no
valid session, "session expired or logged out", and ``TokenError``, an
invalid or expired token (HTTP 401), derives from it (shioaji 1.7.0 type
stub); after a logout on the simulation venue on 2026-12-16 every contract
lookup raised it. So it counts at once (``counts_as_lost``), though no
sooner than ``_SESSION_LOST_AFTER_NS`` after the login, which keeps a
restart loop as slow as that constant's comment says. The adapter's reads
and order preparation apply the same rule, at any hour.

The session is due while the contract's market is in session, from
``_DUE_BEFORE_OPEN_NS`` before it opens, and while a poll still owes one of
its minutes: the last minutes of a closed segment, until ``kbars()`` settles
them. A decision at a segment's close waits on those, so a dead session
cannot be kept through the break after it; one at the open needs the new
login's subscription in place by then. Otherwise nothing is lost by waiting
outside the sessions, and a broker down for maintenance there would only
fail the new login. A lookup that goes through clears only failed lookups:
on 2026-12-07 the SDK answered them with no session, since ``kbars()`` is
asked only after one.

A new process logs in afresh; logging in again within this one would race
the contract lookups and dated queries that share the session, and whether
a second ``login()`` on the same client restores its callbacks is
unverified.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

import pandas as pd

from librae.core.trading_calendar import next_segment_open_after, period_start, segment_closes
from librae.live.interfaces import BrokerSessionLostError

from .base import SEGMENT_END_SETTLE

logger = logging.getLogger(__name__)

_TAIPEI = "Asia/Taipei"
_MINUTE_NS = 60 * 1_000_000_000
_TAIPEI_UTC_OFFSET_NS = 8 * 60 * _MINUTE_NS
_SETTLE_NS = SEGMENT_END_SETTLE.value
_EPOCH = datetime(1970, 1, 1)
_MICROSECOND = timedelta(microseconds=1)

# The stream is taken to hold every trade from the first minute starting this
# long after the subscription is acknowledged by the host clock. On
# 2026-11-05 three resubscriptions to MXFR1 got their first tick 0.1-0.8 s
# after subscribe(), none from before it; kbars() settles that minute before
# any streamed one is served anyway.
_SUBSCRIBE_MARGIN_NS = 2 * 1_000_000_000

# How long after a minute closes kbars() is first asked for it, once the stream
# has traded in a later one (``_MinuteBook.early_refill_due``). A margin of our
# own: how soon kbars() carries a new minute is unmeasured beyond half a second
# being too soon (``drop_incomplete_ohlcv``). Asked too soon it settles
# nothing, and the minute waits for the refill due once it has settled.
_KBARS_LAG_NS = 10 * 1_000_000_000

# kbars() refills, and retries of a failed seed, of one contract come at most
# this often, and early refills (``_MinuteBook.early_refill_due``) too, so a
# stream that keeps breaking costs a few queries an hour.
_QUERY_SPACING_NS = 5 * _MINUTE_NS

# The longest a refill that left its gap open waits before the next: the
# spacing doubles up to here, so a gap kbars() never settles costs about a
# query an hour rather than the day's budget.
_MAX_QUERY_SPACING_NS = 60 * _MINUTE_NS

# How long SDK calls have to keep failing, with none going through in
# between, before the session counts as gone: two query spacings, so a failed
# kbars() is asked once more first, however far apart the backoff puts them;
# a contract lookup, asked every poll, fails that long throughout.
# A process whose login succeeds therefore lives at least this long, which
# bounds a restart loop to a few logins an hour against Shioaji's 1,000 a day
# (https://sinotrade.github.io/zh/tutor/limit/); a login that itself fails is
# retried as fast as the supervisor restarts the process.
_SESSION_LOST_AFTER_NS = 2 * _QUERY_SPACING_NS

# How long before its market opens a session is due again. The new process has
# to log in, seed and subscribe before the first minute, and should its session
# be dead too, one more login has to fit. A dead session that still answers
# lookups shows only in the seed: asked again one spacing after it fails and
# two after that, it counts as lost at the second retry. The fourth spacing is
# for the two logins. No longer than that: the further from the open, the
# likelier a broker still down for maintenance refuses the login.
_DUE_BEFORE_OPEN_NS = 4 * _QUERY_SPACING_NS

# kbars() queries the streams of one session may spend in a Taipei day.
# Shioaji allows 270 during the session for everything the account runs, a
# scheduled collection included, and exceeding limits repeatedly can suspend
# the account (https://sinotrade.github.io/zh/tutor/limit/).
_DAILY_KBARS_BUDGET = 100

# Ticks waiting for the next poll. A full queue drops the oldest, which the
# volume check then reports as a gap.
_INBOX_SIZE = 200_000

# Solace session events Shioaji forwards
# (https://sinotrade.github.io/zh/tutor/callback/event_cb/): the session went
# down, failed to connect, or is reconnecting; and a refused subscription.
_CONNECTION_LOST_EVENTS = frozenset({1, 2, 12})
_SUBSCRIPTION_REFUSED_EVENT = 4

_COLUMNS = ["ts", "open", "high", "low", "close", "volume"]


def log_session_event(resp_code: int, event_code: int, _info: str, event: str) -> None:
    """The SDK's event handler without its ``info`` text, which carries the account identifier."""
    logger.info("Shioaji event: response %s, event %s, %s", resp_code, event_code, event)


def _now_ns() -> int:
    return pd.Timestamp.now(tz=UTC).value


def _tick_ns(at: datetime) -> int:
    """UTC epoch nanoseconds of a tick's naive Taipei wall-clock time."""
    return (at - _EPOCH) // _MICROSECOND * 1000 - _TAIPEI_UTC_OFFSET_NS


def _first_minute_stamped(day: date) -> int:
    """Start of the first minute ``kbars()`` dates ``day``: it dates a minute
    by its end, so that is the minute ending at midnight."""
    return pd.Timestamp(day, tz=_TAIPEI).value - _MINUTE_NS


def _next_minute_after(at_ns: int) -> int:
    return at_ns - at_ns % _MINUTE_NS + _MINUTE_NS


def _is_sdk_error(error: Exception) -> bool:
    # Every error the SDK raises derives from ShioajiError (shioaji 1.7.0 type
    # stub, _core.pyi); one raised without the SDK imported cannot be its own.
    sdk = sys.modules.get("shioaji")
    return sdk is not None and isinstance(error, sdk.ShioajiError)


def _is_auth_error(error: Exception) -> bool:
    sdk = sys.modules.get("shioaji")
    return sdk is not None and isinstance(error, sdk.AuthError)


def _in_session(at_ns: int, calendar_id: str) -> bool:
    try:
        period_start(pd.Timestamp(at_ns, tz=UTC), "1m", calendar_id)
    except ValueError:
        return False
    return True


class _MinuteBook:
    """One contract's minutes: settled ones from ``kbars()``, then streamed ones."""

    def __init__(self, stream_code: str, calendar_id: str) -> None:
        self.stream_code = stream_code
        self.calendar_id = calendar_id
        self.first_day: date | None = None
        self.seeded_on: date | None = None  # Taipei date of the last seed
        # Minute start (UTC ns) -> (open, high, low, close, volume). Every
        # minute before final_before is complete; later ones may change.
        self.history: dict[int, tuple[float, ...]] = {}
        self.final_before: int | None = None
        self.last_refill_ns: int | None = None
        self.last_early_refill_ns: int | None = None
        # Doubled by each query that leaves the gap where it was, reset by
        # one that moves it on; above _QUERY_SPACING_NS the gap is stuck.
        self.refill_spacing_ns = _QUERY_SPACING_NS
        self.seed_retry_ns: int | None = None  # set while a seed is owed
        # Minutes built from ticks. The stream holds every trade from
        # covered_from on; None while it holds none for certain.
        self.minutes: dict[int, list[float]] = {}
        self.covered_from: int | None = None
        self.last_total: int | None = None
        self.last_minute: int | None = None
        self.segment: tuple[int, int] | None = None  # (a minute in it, its close)
        self.ended_segment: int | None = None  # close of the last segment handed to kbars()

    # -- ticks ---------------------------------------------------------------

    def start_stream(self, from_ns: int) -> None:
        self.covered_from = from_ns
        self.last_total = None

    def _minute_of(self, at_ns: int) -> tuple[int | None, bool]:
        """The kbars() minute a trade at ``at_ns`` counts in, and whether it
        is the first of its trading segment here (having ended the last)."""
        minute = at_ns - at_ns % _MINUTE_NS
        if self.segment is not None:
            seen, close = self.segment
            if seen <= minute < close:
                return minute, False
            if close <= at_ns < close + _MINUTE_NS:
                return close - _MINUTE_NS, False
        # The minute itself, or for a closing print the one before it.
        for candidate in (minute, minute - _MINUTE_NS):
            start = pd.Timestamp(candidate, tz=UTC)
            try:
                period_start(start, "1m", self.calendar_id)
            except ValueError:
                continue
            close = segment_closes(pd.DatetimeIndex([start]), "1m", self.calendar_id)[0].value
            new_segment = self.segment is None or self.segment[1] != close
            if new_segment and self.segment is not None:
                self._end_segment(self.segment[1])
            self.segment = (candidate, close)
            return candidate, new_segment
        return None, False

    def add_tick(self, at_ns: int, price: float, volume: int, total: int) -> None:
        minute, new_segment = self._minute_of(at_ns)
        if minute is None:
            logger.warning(
                "Shioaji %s traded at %s, outside the %s sessions; tick ignored",
                self.stream_code,
                pd.Timestamp(at_ns, tz=UTC).isoformat(),
                self.calendar_id,
            )
            return
        if self.last_total is not None:
            if new_segment:
                # Whether a segment restarts the cumulative volume or carries
                # it on, its first tick is one of these.
                continuous = total in (volume, self.last_total + volume)
            elif total <= self.last_total:
                return  # delivered before
            else:
                continuous = total == self.last_total + volume
            if not continuous:
                logger.warning(
                    "Shioaji %s cumulative volume went from %d to %d on a %d-lot tick "
                    "at %s: trades are missing, so its minutes from %s wait for kbars()",
                    self.stream_code,
                    self.last_total,
                    total,
                    volume,
                    pd.Timestamp(at_ns, tz=UTC).isoformat(),
                    pd.Timestamp(
                        minute if self.last_minute is None else self.last_minute, tz=UTC
                    ).isoformat(),
                )
                self._settle_streamed()
                self.covered_from = minute + _MINUTE_NS
        self.last_total = total
        self.last_minute = minute
        row = self.minutes.get(minute)
        if row is None:
            self.minutes[minute] = [price, price, price, price, float(volume)]
        else:
            row[1] = max(row[1], price)
            row[2] = min(row[2], price)
            row[3] = price
            row[4] += volume

    def end_segment(self, now_ns: int) -> None:
        if self.segment is not None and now_ns >= self.segment[1]:
            self._end_segment(self.segment[1])

    def _end_segment(self, close: int) -> None:
        """Hand a closed segment's last minutes to kbars(): a trade missed
        after its last tick would show at no later tick of the segment, and
        the next segment may restart the cumulative volume."""
        if self.ended_segment == close:
            return
        self.ended_segment = close
        if self.covered_from is None:
            return  # every streamed minute already waits for kbars()
        self._settle_streamed()
        self.covered_from = max(self.covered_from, close)

    def connection_lost(self) -> None:
        self._settle_streamed()
        self.covered_from = None
        self.last_total = None

    def _settle_streamed(self) -> None:
        """Make final the streamed minutes before the last tick's: the stream
        held every trade in them, so kbars() has nothing to add."""
        if (
            self.covered_from is None
            or self.final_before is None
            or self.covered_from > self.final_before
            or self.last_minute is None
            or self.last_minute <= self.final_before
        ):
            return
        start, end = self.final_before, self.last_minute
        for minute in [m for m in self.history if start <= m < end]:
            del self.history[minute]
        for minute, row in self.minutes.items():
            if start <= minute < end:
                self.history[minute] = tuple(row)
        self.final_before = end

    # -- kbars ---------------------------------------------------------------

    def holds_gap(self) -> bool:
        return (
            self.final_before is None
            or self.covered_from is None
            or self.final_before < self.covered_from
        )

    def skip_closed_market(self) -> None:
        """Take the gap's minutes outside the sessions as settled: nothing traded there."""
        if not self.holds_gap() or self.final_before is None or self.covered_from is None:
            return
        start = pd.Timestamp(self.final_before, tz=UTC)
        try:
            period_start(start, "1m", self.calendar_id)
            return
        except ValueError:
            pass
        opens = next_segment_open_after(start, self.calendar_id).value
        self.final_before = min(opens, self.covered_from)
        if not self.holds_gap():
            self.refill_spacing_ns = _QUERY_SPACING_NS

    def refill_stuck(self) -> bool:
        return self.holds_gap() and self.refill_spacing_ns > _QUERY_SPACING_NS

    def refill_due_ns(self) -> int | None:
        """When kbars() may next be asked to settle the gap; None while
        there is no gap it could settle."""
        if not self.holds_gap() or self.covered_from is None:
            return None
        due = self.covered_from + _SETTLE_NS
        if self.last_refill_ns is not None:
            due = max(due, self.last_refill_ns + self.refill_spacing_ns)
        return due

    def early_refill_due(self, now_ns: int) -> bool:
        """Whether kbars() is worth asking before ``refill_due_ns``.

        The gap's first minute is over and the stream has traded in a later
        one, so an answer may settle it (``early_answer_settles``). It changes
        nothing about when that refill is due, and a gap kbars() is failing to
        settle is left to its backoff.
        """
        if (
            not self.holds_gap()
            or self.refill_stuck()
            or self.final_before is None
            or self.last_minute is None
            or self.last_minute <= self.final_before
        ):
            return False
        due = self.final_before + _MINUTE_NS + _KBARS_LAG_NS
        for asked_ns in (self.last_refill_ns, self.last_early_refill_ns):
            if asked_ns is not None:
                due = max(due, asked_ns + _QUERY_SPACING_NS)
        return now_ns >= due

    def early_answer_settles(self, minutes: pd.DataFrame, first_day: date) -> bool:
        """Whether an early answer from ``first_day`` is far enough along to take.

        It has to hold a minute after the gap's first and, in each one before
        its newest, no fewer lots than the book has, settled or streamed; else
        kbars() is still catching up. Lots traded before the stream began
        cannot be checked: for those a later minute is all that shows the one
        before it whole, as in ``drop_incomplete_ohlcv``.
        """
        if minutes.empty or self.final_before is None:
            return False
        starts = pd.DatetimeIndex(minutes["ts"]).as_unit("ns").asi8.tolist()
        lots = dict(zip(starts, minutes["volume"], strict=True))
        first, newest = _first_minute_stamped(first_day), max(starts)
        return newest > self.final_before and all(
            lots.get(minute, 0) >= row[4]
            for book in (self.history, self.minutes)
            for minute, row in book.items()
            if first <= minute < newest
        )

    def took_refill(self, settled_before: int | None) -> None:
        """Space the next refill by whether this one moved the gap on."""
        if not self.holds_gap() or (
            self.final_before is not None
            and (settled_before is None or self.final_before > settled_before)
        ):
            self.refill_spacing_ns = _QUERY_SPACING_NS
        else:
            self.back_off()

    def back_off(self) -> None:
        self.refill_spacing_ns = min(2 * self.refill_spacing_ns, _MAX_QUERY_SPACING_NS)

    def take_kbars(self, minutes: pd.DataFrame, first_day: date, queried_ns: int) -> None:
        """Replace the settled minutes with one ``kbars()`` answer from ``first_day``.

        A minute is final once a later one is in the answer, or once it
        closed ``SEGMENT_END_SETTLE`` before the query (see
        ``drop_incomplete_ohlcv``), unless the answer runs behind the
        stream.
        """
        if minutes.empty and (self.history or self.minutes):
            # Shioaji answers empty once the daily traffic cap is spent
            # (https://sinotrade.github.io/zh/tutor/limit/). Trades already
            # seen in the window show this answer is not that nothing traded.
            logger.warning(
                "Shioaji kbars() for %s came back empty; its unsettled minutes stay so",
                self.stream_code,
            )
            return
        starts = pd.DatetimeIndex(minutes["ts"]).as_unit("ns").asi8.tolist() if len(minutes) else []
        values = minutes[["open", "high", "low", "close", "volume"]].itertuples(
            index=False, name=None
        )
        answer = {start: tuple(map(float, row)) for start, row in zip(starts, values, strict=True)}
        newest = max(starts, default=None)
        settled = queried_ns - _SETTLE_NS
        final_before = settled - settled % _MINUTE_NS
        # Every streamed trade happened, so an answer that ends before a
        # streamed minute, or counts fewer lots in its own newest one, is
        # running late from there. Short of that in a minute it has passed,
        # the two disagree, and kbars() is the record.
        late = min(
            (
                m
                for m, row in self.minutes.items()
                if m < final_before and (m not in answer or answer[m][4] < row[4])
            ),
            default=None,
        )
        # A late minute is a streamed one, so the empty-answer return above
        # did not apply and the answer has a newest minute.
        if late is not None and late >= newest:
            trusted = newest
            logger.warning(
                "Shioaji kbars() for %s runs behind the stream from %s; "
                "its minutes from there wait for the next refill",
                self.stream_code,
                pd.Timestamp(late, tz=UTC).isoformat(),
            )
            # Settled minutes it has not reached yet stay as they were.
            kept = self.final_before if self.final_before is not None else trusted
            answer = {m: row for m, row in answer.items() if m < trusted}
            answer.update((m, row) for m, row in self.history.items() if trusted <= m < kept)
            final_before = max(trusted, kept)
        elif newest is not None:
            final_before = max(final_before, newest)
        self.history = answer
        self.final_before = final_before
        self.first_day = first_day
        self.minutes = {m: row for m, row in self.minutes.items() if m >= final_before}

    # -- reading -------------------------------------------------------------

    def frame(self, first_day: date, *, complete_only: bool) -> tuple[pd.DataFrame, int | None]:
        """Minutes stamped from ``first_day`` on, and the start before which
        every one is complete (None: all but the one still forming)."""
        if self.final_before is None:
            raise RuntimeError(f"Shioaji {self.stream_code} minutes read before kbars() seeded")
        if self.first_day is None or first_day > self.first_day:
            first = _first_minute_stamped(first_day)
            for book in (self.history, self.minutes):
                for minute in [m for m in book if m < first]:
                    del book[minute]
            self.first_day = first_day
        settled = self.final_before
        rows = {m: row for m, row in self.history.items() if m < settled}
        complete_through = settled if self.holds_gap() else None
        if complete_through is None:
            rows.update((m, row) for m, row in self.minutes.items() if m >= settled)
        elif not complete_only:
            # What is known so far of the minutes still to be settled.
            rows.update((m, row) for m, row in self.history.items() if m >= settled)
            rows.update((m, row) for m, row in self.minutes.items() if m >= settled)
        frame = pd.DataFrame(sorted((m, *row) for m, row in rows.items()), columns=_COLUMNS)
        frame["ts"] = pd.to_datetime(frame["ts"], unit="ns", utc=True)
        return frame, complete_through


class ShioajiBarStream:
    """Tick subscriptions and minute books for one Shioaji session."""

    def __init__(
        self, api: Any, query_minutes: Callable[[Any, date, date, str], pd.DataFrame]
    ) -> None:
        self._api = api
        self._query_minutes = query_minutes
        self._lock = threading.Lock()
        self._inbox: deque[tuple] = deque(maxlen=_INBOX_SIZE)
        self._books: dict[str, _MinuteBook] = {}
        self._subscribed: dict[str, Any] = {}  # stream code -> contract it was asked with
        self._contracts: dict[str, Any] = {}  # lookups kept for the session (contract())
        self._lost: set[str] = set()  # stream codes whose subscription a lost connection ended
        self._callbacks_set = False
        self._budget_day: date | None = None
        self._queries_today = 0
        self._login_ns = _now_ns()  # the adapter builds the stream on login
        # Of the session's calls ("session": kbars(), subscribe(),
        # unsubscribe()), of a poll's contract lookups ("lookup") and of those
        # kept for the session ("kept"), each its own, so a lookup that goes
        # through does not clear one that keeps failing: when the first error
        # since one went through came, what the latest said, and whether the
        # session counts as lost by now.
        self._failing: dict[str, tuple[int, str, bool]] = {}

    # -- SDK callbacks: they only append, as Shioaji asks of quote callbacks.
    # SDK 1.7.10 dropped an exception raised in one without a trace on
    # 2026-11-05.

    def _on_tick(self, *args: Any) -> None:
        # The streaming tutorial passes (exchange, tick); the SDK stub
        # declares the tick alone, which is what SDK 1.7.10 passed.
        tick = args[-1]
        self._inbox.append(
            (
                "tick",
                tick.code,
                tick.datetime,
                tick.close,
                tick.volume,
                tick.total_volume,
                tick.simtrade,
            )
        )

    def _on_event(self, resp_code: int, event_code: int, info: str, event: str) -> None:
        log_session_event(resp_code, event_code, info, event)
        if event_code in _CONNECTION_LOST_EVENTS:
            self._inbox.append(("lost", event))
        elif event_code == _SUBSCRIPTION_REFUSED_EVENT:
            self._inbox.append(("refused", event))

    def _on_session_down(self) -> None:
        self._inbox.append(("lost", "session down"))

    # -- polling -------------------------------------------------------------

    def contract[R](
        self, lookup: Callable[[], R], calendar_id: str, *, key: str | None = None
    ) -> R:
        """``lookup()``, a live poll's contract lookup, counted toward a lost session.

        With ``key``, the first answer is kept for the session under it.
        """
        with self._lock, self._ending_lost_session(calendar_id):
            if key is not None and key in self._contracts:
                return self._contracts[key]
            found = self._sdk_call(lookup, kind="lookup" if key is None else "kept")
            if key is not None:
                self._contracts[key] = found
            return found

    def minutes(
        self,
        contract: Any,
        first_day: date,
        last_day: date,
        calendar_id: str,
        *,
        complete_only: bool,
        series: str | None = None,
        earlier: tuple[int, Any] | None = None,
    ) -> tuple[pd.DataFrame, int | None]:
        """Minutes of ``contract`` stamped ``first_day`` to ``last_day``.

        Returns them start-stamped in UTC, as ``shioaji_kbar_starts`` leaves
        ``kbars()`` minutes, with the start before which every one is
        complete (see ``_MinuteBook.frame``). ``series`` is what was polled,
        ``contract``'s code by default; for an alias, ``contract`` is the
        dated contract it stands for, and a new one replaces the last's
        minutes. ``earlier``, a start and a contract, has ``kbars()`` of that
        contract answer for the minutes before the start.
        """
        stream_code = str(getattr(contract, "target_code", "") or contract.code)
        with self._lock, self._ending_lost_session(calendar_id):
            self._drain()
            book = self._book(series or str(contract.code), stream_code, calendar_id)
            if stream_code not in self._subscribed:
                self._subscribe(contract, stream_code)
            now = _now_ns()
            book.end_segment(now)
            today = pd.Timestamp(now, tz=UTC).tz_convert(_TAIPEI).date()
            if book.seeded_on == today and book.first_day is not None:
                # A book keeps what a seed fetched until the next day, so a
                # narrower poll between two wider ones (a warmup re-probe
                # after a poll of the newest bars) costs no second seed.
                first_day = min(first_day, book.first_day)
            seed = book.final_before is None or book.first_day is None or first_day < book.first_day
            if seed and book.seed_retry_ns is not None and now < book.seed_retry_ns:
                raise RuntimeError(
                    f"Shioaji kbars() has not seeded {stream_code}'s minutes from {first_day}; "
                    f"it is asked again from {pd.Timestamp(book.seed_retry_ns, tz=UTC)}"
                )
            if not seed:
                book.skip_closed_market()
            due_ns = book.refill_due_ns()
            due = due_ns is not None and now >= due_ns
            early = not seed and not due and book.early_refill_due(now)
            if seed or due or early:
                # Not book.first_day: an earlier day's seed still reaches
                # back further until frame() trims it below.
                query_from = first_day
                settled_before = book.final_before
                was_stuck = book.refill_stuck()
                self._spend_query(stream_code)
                if seed:
                    book.seed_retry_ns = now + book.refill_spacing_ns
                if due:
                    book.last_refill_ns = now
                if early:
                    book.last_early_refill_ns = now
                try:
                    answer = self._ask_kbars(
                        stream_code, contract, query_from, last_day, calendar_id, earlier
                    )
                except Exception:
                    # A failed query settles nothing either, and still
                    # spends the budget.
                    if not early:
                        book.back_off()
                    raise
                if not early or book.early_answer_settles(answer, query_from):
                    book.take_kbars(answer, query_from, now)
                seeded = seed and book.first_day == query_from
                if seeded:
                    book.seed_retry_ns = None
                    book.seeded_on = today
                book.skip_closed_market()
                if seed and not seeded:
                    book.back_off()
                elif seed and not due and not was_stuck:
                    # A wider seed moves nothing on that the stream holds.
                    book.refill_spacing_ns = _QUERY_SPACING_NS
                elif not early:
                    book.took_refill(settled_before)
                logger.info(
                    "Shioaji kbars() %s %s; %s",
                    "seeded" if seed else "refilled",
                    stream_code,
                    "the stream carries it on"
                    if not book.holds_gap()
                    else "its minutes wait for the next query"
                    if book.final_before is None
                    else f"minutes from {pd.Timestamp(book.final_before, tz=UTC).isoformat()} "
                    "wait for the next refill",
                )
            if complete_only and book.refill_stuck():
                # Raised rather than served: the bars stop at the gap either
                # way, and only a failed fetch reaches the caller's alerts.
                if book.final_before is None:
                    owed = f"seeded {stream_code}'s minutes from {first_day}"
                    retry_ns = book.seed_retry_ns
                else:
                    since = pd.Timestamp(book.final_before, tz=UTC).isoformat()
                    owed = f"settled {stream_code}'s minutes from {since}"
                    retry_ns = book.refill_due_ns()
                retry = (
                    ""
                    if retry_ns is None
                    else f"; it is asked again from {pd.Timestamp(retry_ns, tz=UTC).isoformat()}"
                )
                raise RuntimeError(
                    f"Shioaji kbars() has not {owed}{retry}, and its bars stop there until it does"
                )
            return book.frame(first_day, complete_only=complete_only)

    def _ask_kbars(
        self,
        stream_code: str,
        contract: Any,
        first_day: date,
        last_day: date,
        calendar_id: str,
        earlier: tuple[int, Any] | None,
    ) -> pd.DataFrame:
        """kbars() of ``contract``, but of ``earlier``'s contract before its start.

        Asked of both only when the window reaches back to the start's day,
        the second query spending the budget too. The window then holds
        session minutes on both sides, so one empty half is a query that went
        unanswered (Shioaji answers empty once its traffic cap is spent):
        it raises, settling nothing, rather than replace the minutes it
        lacks. Both empty is one empty answer (``take_kbars``).
        """
        query = self._query_minutes
        if earlier is None:
            return self._sdk_call(query, contract, first_day, last_day, calendar_id)
        start, before = earlier
        day = pd.Timestamp(start, tz=UTC).tz_convert(_TAIPEI).date()
        if first_day > day:
            return self._sdk_call(query, contract, first_day, last_day, calendar_id)
        older = self._sdk_call(query, before, first_day, min(day, last_day), calendar_id)
        self._spend_query(stream_code)
        newer = self._sdk_call(query, contract, day, last_day, calendar_id)
        if older.empty != newer.empty:
            empty, other = (before, contract) if older.empty else (contract, before)
            raise RuntimeError(
                f"Shioaji kbars() of {getattr(empty, 'code', empty)} came back empty while "
                f"{getattr(other, 'code', other)}'s did not; {stream_code}'s minutes wait "
                "for the next query"
            )
        switch = pd.Timestamp(start, tz=UTC)
        return pd.concat(
            [older.loc[older["ts"] < switch], newer.loc[newer["ts"] >= switch]],
            ignore_index=True,
        )

    def counts_as_lost(self, error: Exception) -> bool:
        """Whether ``error`` alone says this login's session is gone (see the module docstring)."""
        return _is_auth_error(error) and _now_ns() >= self._login_ns + _SESSION_LOST_AFTER_NS

    def _sdk_call[R](
        self,
        call: Callable[..., R],
        *args: Any,
        kind: Literal["session", "lookup", "kept"] = "session",
    ) -> R:
        """``call(*args)``, recording whether the SDK answered it (see the module docstring)."""
        try:
            result = call(*args)
        except Exception as error:
            if _is_sdk_error(error):
                now = _now_ns()
                first, _, lost = self._failing.get(kind, (now, "", False))
                lost = lost or now >= first + _SESSION_LOST_AFTER_NS or self.counts_as_lost(error)
                self._failing[kind] = (first, f"{type(error).__name__}: {error}", lost)
            raise
        if kind == "session":
            self._failing.clear()
        else:
            self._failing.pop(kind, None)
        return result

    @contextmanager
    def _ending_lost_session(self, calendar_id: str) -> Iterator[None]:
        """End the process at a failing poll once the session counts as lost,
        while ``calendar_id``'s session is due (see the module docstring)."""
        try:
            yield
        except Exception as error:
            lost = [(first, latest) for first, latest, is_lost in self._failing.values() if is_lost]
            if lost and self._session_due(calendar_id):
                first, latest = min(lost)
                raise BrokerSessionLostError(
                    f"Shioaji SDK calls have failed since "
                    f"{pd.Timestamp(first, tz=UTC).isoformat()} with none going through: {latest}"
                ) from error
            raise

    def _session_due(self, calendar_id: str) -> bool:
        """Whether ``calendar_id``'s market is in session or about to open, or a
        poll still owes one of its session minutes (see the module docstring)."""
        now = _now_ns()
        return any(_in_session(at, calendar_id) for at in (now, now + _DUE_BEFORE_OPEN_NS)) or any(
            book.calendar_id == calendar_id
            and book.holds_gap()
            and book.final_before is not None
            and _in_session(book.final_before, calendar_id)
            for book in self._books.values()
        )

    def _book(self, code: str, stream_code: str, calendar_id: str) -> _MinuteBook:
        book = self._books.get(code)
        if book is not None and book.stream_code == stream_code and book.calendar_id == calendar_id:
            return book
        if book is not None:
            # A rolling alias moved to its next contract; its kbars() and its
            # ticks come from that one now.
            logger.info("Shioaji %s follows %s instead of %s", code, stream_code, book.stream_code)
            del self._books[code]
            self._release(book.stream_code)
        book = _MinuteBook(stream_code, calendar_id)
        self._books[code] = book
        if stream_code in self._subscribed:
            book.start_stream(_next_minute_after(_now_ns() + _SUBSCRIBE_MARGIN_NS))
        return book

    def _release(self, stream_code: str) -> None:
        if stream_code not in self._subscribed or any(
            book.stream_code == stream_code for book in self._books.values()
        ):
            return
        contract = self._subscribed.pop(stream_code)
        self._sdk_call(lambda: self._api.unsubscribe(contract, quote_type="tick"))

    def _subscribe(self, contract: Any, stream_code: str) -> None:
        if not self._callbacks_set:
            self._api.set_on_tick_fop_v1_callback(self._on_tick)
            self._api.set_event_callback(self._on_event)
            self._api.set_session_down_callback(self._on_session_down)
            self._callbacks_set = True
        if stream_code in self._lost:
            # A reconnected session may have kept the subscription or not;
            # replacing it leaves exactly one.
            try:
                self._api.unsubscribe(contract, quote_type="tick")
            except Exception:
                logger.info("Shioaji %s had no tick subscription left to replace", stream_code)
        self._sdk_call(lambda: self._api.subscribe(contract, quote_type="tick"))
        self._lost.discard(stream_code)
        self._subscribed[stream_code] = contract
        covered_from = _next_minute_after(_now_ns() + _SUBSCRIBE_MARGIN_NS)
        for book in self._books.values():
            if book.stream_code == stream_code:
                book.start_stream(covered_from)
        logger.info(
            "Shioaji subscribed to %s ticks; streamed minutes from %s",
            stream_code,
            pd.Timestamp(covered_from, tz=UTC).isoformat(),
        )

    def _drain(self) -> None:
        books_by_code: dict[str, list[_MinuteBook]] = {}
        for book in self._books.values():
            books_by_code.setdefault(book.stream_code, []).append(book)
        while self._inbox:
            item = self._inbox.popleft()
            if item[0] == "lost":
                logger.warning(
                    "Shioaji quote connection lost (%s); streamed minutes wait for kbars() "
                    "once the subscriptions are renewed",
                    item[1],
                )
                self._lost.update(self._subscribed)
                self._subscribed.clear()
                for book in self._books.values():
                    book.connection_lost()
                continue
            if item[0] == "refused":
                logger.warning("Shioaji refused a quote subscription change: %s", item[1])
                continue
            _, code, at, close, volume, total, simtrade = item
            if simtrade:
                continue  # pre-open trial matching, not a trade
            if code not in self._subscribed:
                continue
            for book in books_by_code.get(code, ()):
                book.add_tick(_tick_ns(at), float(close), int(volume), int(total))

    def _spend_query(self, stream_code: str) -> None:
        today = pd.Timestamp.now(tz=_TAIPEI).date()
        if self._budget_day != today:
            self._budget_day = today
            self._queries_today = 0
        if self._queries_today >= _DAILY_KBARS_BUDGET:
            raise RuntimeError(
                f"Shioaji bar stream has spent its {_DAILY_KBARS_BUDGET} kbars() queries for "
                f"{today}; {stream_code} needs another to settle its minutes, so its bars "
                "stop here rather than come out incomplete"
            )
        self._queries_today += 1
