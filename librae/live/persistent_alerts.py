"""Alerts for a problem seen again cycle after cycle: when it starts, while it lasts, when it ends.

Shaped like Alertmanager's ``repeat_interval`` and ``send_resolved``
(https://prometheus.io/docs/alerting/latest/configuration/): notify when a
problem first fires, repeat it every ``REPEAT_INTERVAL`` while it keeps
firing, and notify once when it resolves. A problem seen clear resolves only
after staying clear for ``REPEAT_INTERVAL``, as Prometheus's
``keep_firing_for`` holds an alert
(https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/),
so one that comes and goes is one problem rather than an alert per change.

The caller names each problem by a key, as PagerDuty's ``dedup_key`` does.
Unlike PagerDuty, a firing whose content differs from the open one's is a new
problem and notifies at once, so a state that goes A, B, then A again alerts
three times. Callers decide what fires and what clears; nothing here reads the
engine.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Container, Hashable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# Shorter than Alertmanager's 4h default: each of these problems needs a
# person, and a stuck order blocks the strategy. Hourly still holds a
# day-long fault on a one-minute feed to 24 alerts instead of 1,440. Also the
# hold before a resolution, so a problem that flaps alerts no faster.
REPEAT_INTERVAL = timedelta(hours=1)


@dataclass(frozen=True)
class Firing:
    """One notification of an open problem: its first, a repeat, or its resolution.

    ``message`` is the line for a log. The rest is what a renderer builds on:
    the latest ``reason`` and ``short`` label, how long the problem lasted so
    far and how many times it was seen.
    """

    key: Hashable
    message: str
    repeat: bool = False
    resolved: bool = False
    reason: str = ""
    short: str = ""
    lasted: timedelta | None = None
    seen: int = 1


@dataclass
class _Open:
    message: str
    content: str
    since: datetime
    notified_at: datetime
    short: str = ""
    seen: int = 1
    clear_since: datetime | None = None


class PersistentAlerts:
    """Open problems by key, notifying through ``send(firing)`` at ``clock()`` time.

    ``repeat=False`` notifies a problem only when it opens or changes, never
    again while it lasts, for problems that need no reminder.
    """

    def __init__(
        self,
        send: Callable[[Firing], None],
        clock: Callable[[], datetime],
        *,
        repeat: bool = True,
    ) -> None:
        self._send = send
        self._clock = clock
        self._repeat = repeat
        self._open: dict[Hashable, _Open] = {}

    def __iter__(self) -> Iterator[Hashable]:
        """The keys of the problems open now."""
        return iter(list(self._open))

    def fire(
        self, key: Hashable, message: str, *, content: str | None = None, short: str = ""
    ) -> None:
        """Record that problem ``key`` holds now, notifying if it is new, changed or due again.

        ``content`` is what makes a later firing the same problem, ``message``
        by default; ``short`` is its label for a headline. A due repeat carries
        the latest message, how long the problem has lasted and how many times
        it was seen.
        """
        now = self._clock()
        content = message if content is None else content
        problem = self._open.get(key)
        if problem is None or problem.content != content:
            self._open[key] = _Open(message, content, since=now, notified_at=now, short=short)
            self._deliver(Firing(key, message, reason=message, short=short))
            return
        problem.seen += 1
        problem.message = message
        problem.short = short
        problem.clear_since = None
        if not self._repeat or now - problem.notified_at < REPEAT_INTERVAL:
            # Visible at the default level, so the log shows a problem lasting
            # between its alerts.
            logger.info("%s, seen %d times: %s", key, problem.seen, message)
            return
        problem.notified_at = now
        self._deliver(
            Firing(
                key,
                f"{message} — still so after {duration(now - problem.since)}, "
                f"seen {times(problem.seen)}",
                repeat=True,
                reason=message,
                short=short,
                lasted=now - problem.since,
                seen=problem.seen,
            )
        )

    def adopt(self, key: Hashable, message: str) -> None:
        """Open problem ``key`` without notifying, as one already announced; no-op if open."""
        if key not in self._open:
            now = self._clock()
            self._open[key] = _Open(message, "", since=now, notified_at=now)

    def hold(self, key: Hashable) -> None:
        """Record that open problem ``key`` holds now without alerting, restarting its hold-down."""
        problem = self._open.get(key)
        if problem is not None:
            problem.clear_since = None

    def clear(self, key: Hashable) -> None:
        """Record that problem ``key`` did not hold now; it resolves once clear for ``REPEAT_INTERVAL``."""
        problem = self._open.get(key)
        if problem is None:
            return
        now = self._clock()
        if problem.clear_since is None:
            problem.clear_since = now
        elif now - problem.clear_since >= REPEAT_INTERVAL:
            self.resolve(key)

    def resolve(self, key: Hashable) -> None:
        """Record that problem ``key`` has ended, notifying once if it was open."""
        problem = self._open.pop(key, None)
        if problem is None:
            return
        ended = problem.clear_since or self._clock()
        self._deliver(
            Firing(
                key,
                f"cleared after {duration(ended - problem.since)}, "
                f"seen {times(problem.seen)}; last: {problem.message}",
                resolved=True,
                reason=problem.message,
                short=problem.short,
                lasted=ended - problem.since,
                seen=problem.seen,
            )
        )

    def retain(self, keys: Container[Hashable]) -> None:
        """End every open problem whose key is not in ``keys``.

        One last seen clear resolves. One still firing is dropped without an
        alert: its last alert said how it ended.
        """
        for key in [key for key in self._open if key not in keys]:
            if self._open[key].clear_since is None:
                del self._open[key]
            else:
                self.resolve(key)

    def _deliver(self, firing: Firing) -> None:
        # Callers sit in order handling: a failed notification must not
        # skip the halt or bookkeeping that follows it.
        try:
            self._send(firing)
        except Exception:
            logger.exception("Alert %r not sent", firing.key)


def duration(elapsed: timedelta) -> str:
    """``elapsed`` as hours and minutes, or minutes and seconds under an hour."""
    # A clock stepped back would otherwise show a negative duration.
    minutes, seconds = divmod(max(int(elapsed.total_seconds()), 0), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def times(count: int) -> str:
    """``count`` as a person says it: ``once`` or ``N times``."""
    return "once" if count == 1 else f"{count} times"
