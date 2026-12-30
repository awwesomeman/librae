"""Shared market-data identity and bar validation contracts."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from librae.core.run_config import MarketDataSessionMode
from librae.core.trading_calendar import (
    ALWAYS_OPEN_CALENDAR,
    bar_start_problem,
    bucket_geometry_is_known,
    period_bars,
    period_close,
    period_start,
    segment_closes,
    segment_open_phases,
    session_labels,
    session_ordinals,
)
from librae.core.utils import interval_to_timedelta, to_canonical

OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")
CAN_BUY_COLUMN = "can_buy"
CAN_SELL_COLUMN = "can_sell"
SIDE_TRADABILITY_COLUMNS = (CAN_BUY_COLUMN, CAN_SELL_COLUMN)
AVAILABLE_AT_COLUMN = "available_at"
# The contract a continuous series' bar is priced on (e.g. "TX202611"); a
# change between two bars is a roll.
CONTRACT_COLUMN = "contract"
# On the first bar of a rolled series' new contract only: the expiring
# contract's price at that bar's open.
PREVIOUS_CONTRACT_OPEN_COLUMN = "previous_contract_open"
# What a rolled symbol's bars carry for the engine's roll alone: neither
# reaches ``Context`` bars.
ROLL_COLUMNS = frozenset({CONTRACT_COLUMN, PREVIOUS_CONTRACT_OPEN_COLUMN})
# When a sim/live engine received a bar version: wall clock, not a bar clock.
OBSERVED_AT_COLUMN = "observed_at"


def _detach_object_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Copy a frame and recursively detach mutable object-dtype feature cells."""
    detached = frame.copy(deep=True)
    for position, dtype in enumerate(detached.dtypes):
        if pd.api.types.is_object_dtype(dtype):
            detached.iloc[:, position] = detached.iloc[:, position].map(deepcopy)
    return detached


@dataclass(frozen=True, slots=True, order=True)
class MarketDataSubscription:
    """Immutable identity of one homogeneous OHLCV subscription."""

    symbol: str
    timeframe: str
    calendar_id: str
    session_mode: MarketDataSessionMode
    data_source: str
    instrument_type: str

    def __post_init__(self) -> None:
        for field_name in (
            "symbol",
            "timeframe",
            "calendar_id",
            "session_mode",
            "data_source",
            "instrument_type",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
            if value != value.strip():
                raise ValueError(f"{field_name} must not contain leading or trailing whitespace")
        object.__setattr__(self, "timeframe", to_canonical(self.timeframe))
        from librae.config.symbols import validate_instrument_type

        validate_instrument_type(self.instrument_type)
        from librae.core.trading_calendar import validate_calendar_id, validate_session_mode

        validate_calendar_id(self.calendar_id)
        validate_session_mode(self.calendar_id, self.session_mode)

    def to_dict(self) -> dict[str, str]:
        """Return the stable JSON/manifest representation of this identity."""
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "calendar_id": self.calendar_id,
            "session_mode": self.session_mode,
            "data_source": self.data_source,
            "instrument_type": self.instrument_type,
        }

    @classmethod
    def from_dict(cls, value: object) -> MarketDataSubscription:
        """Parse one persisted identity without filling missing legacy fields."""
        if not isinstance(value, dict):
            raise ValueError("market-data subscription must be an object")
        required = {
            "symbol",
            "timeframe",
            "calendar_id",
            "session_mode",
            "data_source",
            "instrument_type",
        }
        if set(value) != required:
            raise ValueError(
                "market-data subscription fields must be exactly "
                f"{sorted(required)}; got {sorted(value)}"
            )
        return cls(**value)


class _MarketDataSource:
    """Run-owned immutable source used by lazy point-in-time views."""

    __slots__ = ("_frames", "_index", "_monotonic", "subscriptions")

    def __init__(self, frames: Mapping[MarketDataSubscription, pd.DataFrame]) -> None:
        subscriptions = tuple(sorted(frames))
        self.subscriptions = subscriptions
        self._frames = tuple(_detach_object_features(frames[item]) for item in subscriptions)
        self._monotonic = tuple(frame.index.is_monotonic_increasing for frame in self._frames)
        self._index = {subscription: index for index, subscription in enumerate(subscriptions)}

    def __deepcopy__(self, memo: dict[int, object]) -> _MarketDataSource:
        # The source is engine-owned and has no mutating API. Views carry only
        # immutable prefix counts, so sharing it cannot advance an old view.
        return self

    def index_of(self, subscription: MarketDataSubscription) -> int:
        try:
            return self._index[subscription]
        except KeyError as exc:
            raise KeyError(f"unknown market-data subscription: {subscription!r}") from exc

    def row_count(self, index: int) -> int:
        return len(self._frames[index])

    def history(
        self,
        subscription: MarketDataSubscription,
        visible_count: int,
        limit: int | None,
    ) -> pd.DataFrame:
        index = self.index_of(subscription)
        frame = self._frames[index]
        visible = frame.iloc[:visible_count]
        if self._monotonic[index]:
            if limit is not None:
                visible = visible.tail(limit)
        else:
            visible = visible.sort_index(kind="stable")
            if limit is not None:
                visible = visible.tail(limit)
        return _detach_object_features(visible)


@dataclass(frozen=True, slots=True)
class MarketDataView:
    """Point-in-time, identity-keyed market history exposed to a strategy.

    Views are lazy snapshots: immutable visibility counts freeze the as-of
    frontier, while ``history`` materializes only selected rows and returns a
    deep copy. Later engine progress and caller mutation therefore cannot
    change an already emitted ``Context``.
    """

    as_of: datetime
    _source: _MarketDataSource = field(repr=False)
    _visible_counts: tuple[int, ...] = field(repr=False)
    _history_limit: int | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        timestamp = pd.Timestamp(self.as_of)
        if timestamp.tz is None:
            raise ValueError("MarketDataView.as_of must be timezone-aware")
        if not isinstance(self._source, _MarketDataSource):
            raise TypeError("MarketDataView source must be an engine market-data source")
        visible_counts = tuple(self._visible_counts)
        if len(visible_counts) != len(self._source.subscriptions):
            raise ValueError("MarketDataView visibility must cover every subscription")
        for index, count in enumerate(visible_counts):
            if (
                isinstance(count, bool)
                or not isinstance(count, int)
                or count < 0
                or count > self._source.row_count(index)
            ):
                raise ValueError("MarketDataView visibility counts are invalid")
        if self._history_limit is not None and (
            isinstance(self._history_limit, bool)
            or not isinstance(self._history_limit, int)
            or self._history_limit <= 0
        ):
            raise ValueError("MarketDataView history limit must be a positive integer or None")
        object.__setattr__(self, "as_of", timestamp.tz_convert("UTC").to_pydatetime())
        object.__setattr__(self, "_visible_counts", visible_counts)

    @property
    def subscriptions(self) -> tuple[MarketDataSubscription, ...]:
        """Return the exact identities available through this view."""
        return self._source.subscriptions

    def history(
        self,
        subscription: MarketDataSubscription,
        *,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Return visible rows for one exact identity in canonical time order."""
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            raise ValueError("limit must be a positive integer or None")
        index = self._source.index_of(subscription)
        effective_limit = limit
        if self._history_limit is not None:
            effective_limit = (
                self._history_limit
                if effective_limit is None
                else min(effective_limit, self._history_limit)
            )
        return self._source.history(subscription, self._visible_counts[index], effective_limit)

    def _with_history_limit(self, limit: int) -> MarketDataView:
        """Return the same frozen frontier with a bounded history window."""
        return MarketDataView(
            as_of=self.as_of,
            _source=self._source,
            _visible_counts=self._visible_counts,
            _history_limit=limit,
        )

    @classmethod
    def _from_causal_frames(
        cls,
        frames: Mapping[MarketDataSubscription, pd.DataFrame],
        *,
        as_of: datetime,
        history_limit: int | None = None,
    ) -> MarketDataView:
        """Build an engine-owned view from histories already filtered to ``as_of``."""
        source = _MarketDataSource(frames)
        return cls(
            as_of=as_of,
            _source=source,
            _visible_counts=tuple(
                source.row_count(index) for index in range(len(source.subscriptions))
            ),
            _history_limit=history_limit,
        )


@dataclass(frozen=True, slots=True)
class FeatureBatch:
    """Immutable point-in-time input for one cross-asset feature evaluation."""

    event_ts: datetime
    as_of: datetime
    primary_subscriptions: tuple[MarketDataSubscription, ...]
    active_primary_subscriptions: tuple[MarketDataSubscription, ...]
    market_data: MarketDataView

    def __post_init__(self) -> None:
        event_ts = pd.Timestamp(self.event_ts)
        as_of = pd.Timestamp(self.as_of)
        if event_ts.tz is None:
            raise ValueError("FeatureBatch.event_ts must be timezone-aware")
        if as_of.tz is None:
            raise ValueError("FeatureBatch.as_of must be timezone-aware")
        event_ts = event_ts.tz_convert("UTC")
        as_of = as_of.tz_convert("UTC")
        if as_of < event_ts:
            raise ValueError("FeatureBatch.as_of must not be earlier than event_ts")

        try:
            primary = tuple(self.primary_subscriptions)
        except TypeError as exc:
            raise TypeError("FeatureBatch.primary_subscriptions must be a sequence") from exc
        try:
            active = tuple(self.active_primary_subscriptions)
        except TypeError as exc:
            raise TypeError("FeatureBatch.active_primary_subscriptions must be a sequence") from exc
        if any(not isinstance(item, MarketDataSubscription) for item in primary):
            raise TypeError(
                "FeatureBatch.primary_subscriptions must contain MarketDataSubscription values"
            )
        if not primary:
            raise ValueError("FeatureBatch.primary_subscriptions must not be empty")
        if len(set(primary)) != len(primary):
            raise ValueError("FeatureBatch.primary_subscriptions must not contain duplicates")
        if any(not isinstance(item, MarketDataSubscription) for item in active):
            raise TypeError(
                "FeatureBatch.active_primary_subscriptions must contain "
                "MarketDataSubscription values"
            )
        if not active:
            raise ValueError("FeatureBatch.active_primary_subscriptions must not be empty")
        if len(set(active)) != len(active):
            raise ValueError(
                "FeatureBatch.active_primary_subscriptions must not contain duplicates"
            )
        active_set = set(active)
        if not active_set.issubset(primary):
            raise ValueError("FeatureBatch active subscriptions must be primary subscriptions")
        if active != tuple(item for item in primary if item in active_set):
            raise ValueError("FeatureBatch active subscriptions must follow primary order")
        if not isinstance(self.market_data, MarketDataView):
            raise TypeError("FeatureBatch.market_data must be a MarketDataView")
        if pd.Timestamp(self.market_data.as_of) != as_of:
            raise ValueError("FeatureBatch.market_data must use the batch as_of frontier")
        if not set(primary).issubset(self.market_data.subscriptions):
            raise ValueError("FeatureBatch.market_data must contain every primary subscription")

        object.__setattr__(self, "event_ts", event_ts.to_pydatetime())
        object.__setattr__(self, "as_of", as_of.to_pydatetime())
        object.__setattr__(self, "primary_subscriptions", primary)
        object.__setattr__(self, "active_primary_subscriptions", active)


type BatchFeatureOutput = Mapping[MarketDataSubscription, pd.DataFrame]
type BatchFeatureFn = Callable[[FeatureBatch], BatchFeatureOutput]


def validate_feature_frame(
    output: object,
    *,
    label: str,
    event_ts: datetime,
    visible_index: pd.DatetimeIndex | None = None,
) -> pd.DataFrame:
    """Require one causal, current-event feature frame."""
    if not isinstance(output, pd.DataFrame):
        raise TypeError(f"{label} feature callback must return a pandas DataFrame")
    if output.empty:
        raise ValueError(f"{label} feature output must not be empty")
    if not isinstance(output.index, pd.DatetimeIndex):
        raise ValueError(f"{label} feature output must use a DatetimeIndex")

    index = output.index
    if index.tz is None:
        raise ValueError(f"{label} feature output index must be timezone-aware")
    if index.hasnans:
        raise ValueError(f"{label} feature output index must not contain NaT")
    if not index.is_unique:
        raise ValueError(f"{label} feature output timestamps must be unique")
    if not index.is_monotonic_increasing:
        raise ValueError(f"{label} feature output timestamps must be strictly increasing")

    event_timestamp = pd.Timestamp(event_ts)
    if bool((index > event_timestamp).any()):
        raise ValueError(f"{label} feature output contains a timestamp after event {event_ts}")
    if index[-1] != event_timestamp:
        raise ValueError(
            f"{label} feature output final timestamp {index[-1]} does not match event {event_ts}"
        )
    if visible_index is not None and not bool(index.isin(visible_index).all()):
        raise ValueError(f"{label} feature output contains a timestamp outside its causal history")
    return output


def evaluate_batch_features(
    batch_feature_fn: BatchFeatureFn,
    batch: FeatureBatch,
) -> dict[MarketDataSubscription, pd.DataFrame]:
    """Evaluate and atomically validate one subscription-keyed feature batch."""
    output = batch_feature_fn(batch)
    if not isinstance(output, Mapping):
        raise TypeError("batch_feature_fn must return a mapping")
    if any(not isinstance(item, MarketDataSubscription) for item in output):
        raise TypeError("batch_feature_fn output keys must be MarketDataSubscription values")
    expected = set(batch.active_primary_subscriptions)
    actual = set(output)
    if actual != expected or len(output) != len(expected):
        missing = tuple(item for item in batch.active_primary_subscriptions if item not in actual)
        extra = tuple(item for item in output if item not in expected)
        raise ValueError(
            "batch_feature_fn output must exactly cover active primary subscriptions; "
            f"missing={missing!r}, extra={extra!r}"
        )

    validated: dict[MarketDataSubscription, pd.DataFrame] = {}
    for subscription in batch.active_primary_subscriptions:
        visible_index = batch.market_data.history(subscription).index
        if visible_index.empty:
            raise ValueError(f"active primary {subscription!r} has no visible bar")
        # Each frame ends at its own newest bar: off one bar grid, the bars
        # decided together start at different times.
        validated[subscription] = _detach_object_features(
            validate_feature_frame(
                output[subscription],
                label=repr(subscription),
                event_ts=visible_index[-1].to_pydatetime(),
                visible_index=visible_index,
            )
        )
    return validated


def subscription_from_instrument(
    instrument: object,
    *,
    timeframe: str,
    session_mode: MarketDataSessionMode,
    calendar_id: str | None = None,
) -> MarketDataSubscription:
    """Build a bar identity from one already-resolved ``SymbolInfo``-like value."""
    if calendar_id is None:
        calendar_id = getattr(instrument, "calendar_id", None)
    symbol = getattr(instrument, "symbol", None)
    if calendar_id is None:
        raise ValueError(f"market-data subscription for {symbol!r} requires a resolved calendar_id")
    return MarketDataSubscription(
        symbol=symbol,
        timeframe=timeframe,
        calendar_id=calendar_id,
        session_mode=session_mode,
        data_source=getattr(instrument, "data_source", None),
        instrument_type=getattr(instrument, "instrument_type", None),
    )


def bar_grids_align(subscriptions: Sequence[MarketDataSubscription]) -> bool:
    """Whether the primaries' bars start on one shared grid.

    On one grid no symbol's bar starts while another symbol's bar is still
    open, so ordering bars by start also orders them by completion. Off it,
    a bar that starts later can complete first.

    Alignment is read from the calendars' session boundaries, not their
    names. Primaries are aligned when they share one bar geometry, or when:

    - intraday, every segment of every calendar opens at one phase of the
      period's grid (bars start at their segment's open plus whole periods,
      and none is longer than the period). Bars outside the sessions an
      extended feed carries are taken to start on the clock grid, phase zero;
    - one day, week or month, no symbol's bar starts while another's is open.
    """
    if len(subscriptions) < 2:
        return True

    def geometry(subscription: MarketDataSubscription) -> tuple[str, str]:
        # Every mode of an always-open calendar reads the same whole day.
        always_open = subscription.calendar_id == ALWAYS_OPEN_CALENDAR
        return subscription.calendar_id, "any" if always_open else subscription.session_mode

    if len({geometry(subscription) for subscription in subscriptions}) == 1:
        return True
    timeframes = {subscription.timeframe for subscription in subscriptions}
    return len(timeframes) == 1 and _grids_align(
        subscriptions, to_canonical(next(iter(timeframes)))
    )


def _grids_align(subscriptions: Sequence[MarketDataSubscription], canonical: str) -> bool:
    if canonical.startswith(("M", "H")) and not canonical.startswith("MN"):
        period_seconds = int(interval_to_timedelta(canonical).total_seconds())
        phases: set[int] = set()
        for subscription in subscriptions:
            phases |= segment_open_phases(
                subscription.calendar_id, period_seconds, subscription.session_mode
            )
            if not bucket_geometry_is_known(
                calendar_id=subscription.calendar_id, session_mode=subscription.session_mode
            ):
                phases.add(0)
        return len(phases) == 1
    if canonical not in ("D1", "W1", "MN1"):
        return False
    bars = [
        period_bars(calendar_id, canonical, session_mode)
        for calendar_id, session_mode in {
            (subscription.calendar_id, subscription.session_mode) for subscription in subscriptions
        }
    ]
    # Compare only where every calendar has sessions.
    first = max(int(starts[0]) for starts, _ in bars)
    last = min(int(closes[-1]) for _, closes in bars)
    bars = [
        (starts[keep], closes[keep])
        for starts, closes in bars
        if (keep := (starts >= first) & (closes <= last)).any()
    ]
    all_starts = np.unique(np.concatenate([starts for starts, _ in bars]))
    return not any(
        bool(
            (
                np.searchsorted(all_starts, closes, side="left")
                > np.searchsorted(all_starts, starts, side="right")
            ).any()
        )
        for starts, closes in bars
    )


def _utc_index(values: object, *, field_name: str) -> pd.DatetimeIndex:
    if isinstance(getattr(values, "dtype", None), pd.DatetimeTZDtype) and len(values):
        index = pd.DatetimeIndex(values, freq=None).tz_convert("UTC").rename(None)
        if index.hasnans:
            raise ValueError(f"{field_name} values must not contain NaT")
        return index
    try:
        raw_values = list(values)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} values must be valid timestamps") from exc

    normalized: list[pd.Timestamp] = []
    for value in raw_values:
        try:
            timestamp = pd.Timestamp(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} values must be valid timestamps") from exc
        if pd.isna(timestamp):
            raise ValueError(f"{field_name} values must not contain NaT")
        if timestamp.tz is None:
            raise ValueError(f"{field_name} values must be timezone-aware")
        normalized.append(timestamp.tz_convert("UTC"))
    if not normalized:
        return pd.DatetimeIndex([], tz="UTC")
    return pd.DatetimeIndex(normalized)


def completion_floor(
    timestamp: pd.Timestamp,
    subscription: MarketDataSubscription,
    *,
    allow_extended_calendar_inference: bool,
) -> pd.Timestamp:
    timeframe = subscription.timeframe
    calendar_sized = timeframe.startswith(("D", "W", "MN"))
    geometry_known = bucket_geometry_is_known(
        calendar_id=subscription.calendar_id,
        session_mode=subscription.session_mode,
    )
    if calendar_sized and not geometry_known and not allow_extended_calendar_inference:
        raise ValueError(
            "available_at is required for extended-session calendar bars because "
            f"calendar_id={subscription.calendar_id!r} describes only its regular "
            "sessions, so the extended day has no close to derive"
        )
    if not calendar_sized and not geometry_known:
        # The nominal fixed duration is conservative for a shortened final bucket.
        return timestamp + interval_to_timedelta(timeframe)
    try:
        expected_start = period_start(
            timestamp, timeframe, subscription.calendar_id, session_mode=subscription.session_mode
        )
        floor = period_close(
            timestamp, timeframe, subscription.calendar_id, session_mode=subscription.session_mode
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"cannot establish completion for {subscription.symbol!r} "
            f"timeframe={timeframe} at {timestamp.isoformat()}"
        ) from exc
    if timestamp != expected_start:
        raise ValueError(
            f"bar timestamp {timestamp.isoformat()} is not the canonical "
            f"timeframe={timeframe} start for calendar_id={subscription.calendar_id!r}"
        )
    return floor


def completion_floors(
    timestamps: pd.DatetimeIndex,
    subscription: MarketDataSubscription,
    *,
    allow_extended_calendar_inference: bool,
) -> pd.DatetimeIndex:
    """``completion_floor`` of every bar of an increasing series.

    A sim or live run asks this of its whole cached window several times on every poll,
    so an intraday series asks it of the first and last bar of each trading segment only.
    Between two bars it accepts, every bar on the same grid completes one interval after
    it starts. The last is asked too because it is the one a segment's close can cut
    short, and because a TAIFEX night runs past midnight: its session is looked up by
    local date, and the calendar can end between the two. A series that does not fit
    goes bar by bar, which names the first bar refused.
    """

    def ask(bars: Iterable[pd.Timestamp]) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(
            [
                completion_floor(
                    bar,
                    subscription,
                    allow_extended_calendar_inference=allow_extended_calendar_inference,
                )
                for bar in bars
            ]
        )

    interval = interval_to_timedelta(subscription.timeframe)
    if interval >= pd.Timedelta(days=1) or timestamps.empty:
        return ask(timestamps)

    step = int(interval.as_unit("ns").value)
    starts = timestamps.as_unit("ns").asi8
    floors = starts + step
    ends = np.array([0, len(starts) - 1])
    fits = np.ones(len(starts), dtype=bool)
    if bucket_geometry_is_known(
        calendar_id=subscription.calendar_id, session_mode=subscription.session_mode
    ):
        closes = segment_closes(
            timestamps,
            subscription.timeframe,
            subscription.calendar_id,
            session_mode=subscription.session_mode,
        ).asi8
        first = np.flatnonzero(np.append(True, closes[1:] != closes[:-1]))
        last = np.append(first[1:], len(starts)) - 1
        ends = np.union1d(first, last)
        on_grid = (starts - np.repeat(starts[first], last - first + 1)) % step == 0
        fits = on_grid & (floors <= closes)  # NaT, outside every segment, is the lowest close
        fits[ends] = True
    if fits.all():
        with suppress(ValueError):
            asked = ask(timestamps[ends])
            floors[ends] = asked.as_unit("ns").asi8
            # The bars asked hold every resolution the whole series would.
            return pd.DatetimeIndex(floors.view("datetime64[ns]"), tz="UTC").as_unit(asked.unit)
    return ask(timestamps)


def validate_bar_cadence(
    timestamps: pd.DatetimeIndex,
    timeframe: str,
    calendar_id: str,
    *,
    session_mode: MarketDataSessionMode,
    context: str = "bar data",
) -> None:
    """Validate non-overlap plus calendar-sized per-series cadence.

    Intraday bars need not share a provider-independent phase, but two
    observations of one subscription cannot overlap. A bar overlaps its
    predecessor when it starts before that bar closed, and a bar closes where
    ``completion_floor`` says it does: a nominal interval, clamped at the
    segment close when the segment ends first. That clamp is the whole
    difference — without it the short gap a truncated bucket leaves before the
    next segment opens reads as an overlap.

    Whether the calendar describes this feed's geometry at all is one
    question, asked once per series rather than once per bar: an
    extended-session feed carries hours the calendar says nothing about, and
    there the nominal interval is the only bound there is. A bar that lands
    outside every segment keeps that nominal bound too — the calendar has no
    close to clamp it at.

    Calendar-sized bars use the first observation as that series' phase.
    Missing whole bars are allowed; different symbols remain free to use other
    phases.
    """
    canonical = to_canonical(timeframe)
    if canonical.startswith(("M", "H")) and not canonical.startswith("MN"):
        interval = interval_to_timedelta(canonical)
        if not bucket_geometry_is_known(calendar_id=calendar_id, session_mode=session_mode):
            diffs = pd.Series(timestamps).diff().dropna()
            if bool((diffs < interval).any()):
                raise ValueError(f"{context} timestamps overlap timeframe={canonical}")
            return
        starts = timestamps.tz_convert("UTC").as_unit("ns").asi8
        nominal = starts + int(interval.as_unit("ns").value)
        closes = segment_closes(timestamps, canonical, calendar_id, session_mode=session_mode).asi8
        placed = closes != pd.NaT.value
        bounds = np.where(placed, np.minimum(nominal, closes), nominal)
        if bool((starts[1:] < bounds[:-1]).any()):
            raise ValueError(f"{context} timestamps overlap timeframe={canonical}")
        return
    if not canonical.startswith(("D", "W", "MN")):
        return

    expected_starts = pd.DatetimeIndex(
        [
            period_start(timestamp, canonical, calendar_id, session_mode=session_mode)
            for timestamp in timestamps
        ]
    )
    mismatched = np.flatnonzero(timestamps != expected_starts)
    if mismatched.size:
        first = int(mismatched[0])
        raise ValueError(
            f"{context} timestamps are not the canonical timeframe={canonical} period starts: "
            f"{timestamps[first].isoformat()} should be {expected_starts[first].isoformat()} "
            f"under session_mode={session_mode!r}; "
            "stamp each bar at the start its session_mode reads, or set the session_mode "
            "the bars were cut for"
        )

    if canonical.startswith("D"):
        interval = int(canonical[1:])
        ordinals = np.asarray(session_ordinals(timestamps, calendar_id), dtype=np.int64)
    else:
        labels = session_labels(timestamps, calendar_id)
        if canonical.startswith("W"):
            interval = int(canonical[1:])
            ordinals = pd.PeriodIndex(pd.to_datetime(labels), freq="W-SUN").asi8
        else:
            interval = int(canonical[2:])
            ordinals = pd.PeriodIndex(pd.to_datetime(labels), freq="M").asi8
    diffs = np.diff(ordinals)
    if np.any(diffs < interval) or np.any(diffs % interval != 0):
        raise ValueError(f"{context} timestamps are not aligned to timeframe={canonical}")


class BarTimestampError(ValueError):
    """Bar timestamps that are not bar starts on their calendar.

    A type of its own because no retry can fix one: a caller holding rows in
    an ordered queue drops such a row instead of retrying it forever.
    """


_REPORTED_BAR_STARTS = 5


def validate_bar_starts(
    timestamps: object,
    timeframe: str,
    calendar_id: str,
    *,
    session_mode: MarketDataSessionMode,
    context: str = "bar data",
) -> None:
    """Reject the batch if any timestamp is not a bar start on this calendar.

    The rule per timestamp is ``bar_start_problem``. It catches what the
    other checks miss because the series stays well formed: a feed stamped at
    bar close or in the wrong time zone is still increasing and evenly spaced.
    Every timestamp is checked before raising, so the error says how many are
    wrong and shows the first few with the reason for each.

    Order and duplicates are not judged here: a table holding many contracts
    per bar repeats each timestamp.
    """
    index = _utc_index(timestamps, field_name="bar timestamps").unique().sort_values()
    problems = [
        (timestamp, problem)
        for timestamp in index
        if (
            problem := bar_start_problem(
                timestamp, timeframe, calendar_id, session_mode=session_mode
            )
        )
        is not None
    ]
    if not problems:
        return
    shown = "; ".join(
        f"{timestamp.isoformat()} ({problem})"
        for timestamp, problem in problems[:_REPORTED_BAR_STARTS]
    )
    raise BarTimestampError(
        f"{context}: {len(problems)} of {len(index)} timestamps are not "
        f"{to_canonical(timeframe)} bar starts on calendar {calendar_id!r} "
        f"({session_mode}); first {min(len(problems), _REPORTED_BAR_STARTS)}: {shown}"
    )


def normalize_bar_times(
    timestamps: object,
    available_at: object | None,
    subscription: MarketDataSubscription,
) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    """Normalize row clocks and validate the currently supplied row versions.

    ``available_at`` is version-local: a later correction to an older bar may
    legitimately have a later availability than a newer bar.  It therefore
    has no cross-row monotonicity requirement.
    """
    normalized_ts = _utc_index(timestamps, field_name="bar timestamps")
    if not normalized_ts.is_monotonic_increasing:
        raise ValueError("bar timestamps must be increasing within a subscription")
    validate_bar_cadence(
        normalized_ts,
        subscription.timeframe,
        subscription.calendar_id,
        session_mode=subscription.session_mode,
        context=f"{subscription.symbol!r} subscription",
    )
    provided = available_at is not None
    normalized_available = (
        _utc_index(available_at, field_name=AVAILABLE_AT_COLUMN) if provided else None
    )
    if normalized_available is not None and len(normalized_available) != len(normalized_ts):
        raise ValueError("available_at must have one value per bar timestamp")

    floors = completion_floors(
        normalized_ts, subscription, allow_extended_calendar_inference=provided
    )
    if normalized_available is None:
        normalized_available = floors
    elif np.any(normalized_available < floors):
        first = int(np.flatnonzero(normalized_available < floors)[0])
        raise ValueError(
            f"available_at {normalized_available[first].isoformat()} is earlier than "
            f"bar completion {floors[first].isoformat()} for {subscription.symbol!r}"
        )
    return normalized_ts, normalized_available


def validate_ohlcv_values(data: pd.DataFrame, *, context: str = "data") -> None:
    """Fail fast on OHLCV values that cannot safely drive fills or accounting.

    A missing (NaN) volume means the source reports none, as for an index; a
    fill or ADV that needs it is rejected instead of reading it as zero.
    """
    missing = sorted(set(OHLCV_COLUMNS) - set(data.columns))
    if missing:
        raise ValueError(f"{context} missing required OHLCV columns: {', '.join(missing)}")
    if data.empty:
        raise ValueError(f"{context} must contain at least one OHLCV bar")

    non_numeric = [
        column for column in OHLCV_COLUMNS if not pd.api.types.is_numeric_dtype(data[column])
    ]
    if non_numeric:
        raise ValueError(f"{context} OHLCV columns must be numeric: {', '.join(non_numeric)}")

    values = data.loc[:, list(OHLCV_COLUMNS)].to_numpy(dtype=np.float64, na_value=np.nan)
    open_price, high, low, close, volume = values.T
    if not np.isfinite(values[:, :4]).all():
        raise ValueError(f"{context} OHLC prices must be finite")
    if np.isinf(volume).any():
        raise ValueError(f"{context} volume must be finite or missing")
    if np.any(open_price <= 0) or np.any(high <= 0) or np.any(low <= 0) or np.any(close <= 0):
        raise ValueError(f"{context} OHLC prices must be positive")
    if np.any(high < np.maximum.reduce([open_price, low, close])) or np.any(
        low > np.minimum.reduce([open_price, high, close])
    ):
        raise ValueError(
            f"{context} OHLC values are inconsistent: low <= open/close <= high is required"
        )
    if np.any(volume < 0):
        raise ValueError(f"{context} volume must be non-negative")

    present_tradability_columns = [
        column for column in SIDE_TRADABILITY_COLUMNS if column in data.columns
    ]
    if present_tradability_columns and len(present_tradability_columns) != len(
        SIDE_TRADABILITY_COLUMNS
    ):
        raise ValueError(f"{context} must provide can_buy and can_sell together")
    for column in present_tradability_columns:
        if not pd.api.types.is_bool_dtype(data[column]) or data[column].isna().any():
            raise ValueError(f"{context} {column} must contain non-null booleans")
