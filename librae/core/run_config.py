"""Unified run configuration — single source of truth for all execution paths.

RunConfig is a frozen dataclass that holds result-affecting run parameters and
two explicit non-result fields:
- Strategy params (stored in DB backtest_runs.params)
- Execution policy (typed fill and liquidity assumptions)
- Risk policy (typed engine-level portfolio limits)
- Runtime polling policy (not stored in DB)
- Description (free text for readers, stored in DB backtest_runs.description)

CLI workflows use ``build_run()`` in ``librae/orchestration/cli.py``; library
callers may construct the validated dataclass directly.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from functools import cached_property
from math import isfinite
from numbers import Real
from typing import Any, Literal, cast, get_args

from librae.core.utils import interval_to_timedelta, to_canonical

RunMode = Literal["backtest", "sim", "live"]
LiveMode = Literal["sim", "live"]
# Which of a venue's sessions a feed carries; validate_session_mode in
# trading_calendar says which calendars define each.
MarketDataSessionMode = Literal["regular", "extended", "overnight"]
MARKET_DATA_SESSION_MODES: tuple[str, ...] = get_args(MarketDataSessionMode)
RebalanceResidualPolicy = Literal["discard", "fail", "defer_all", "defer_symbols"]
DecisionAnchor = Literal["regular_open", "regular_close"]
DECISION_ANCHORS: tuple[str, ...] = get_args(DecisionAnchor)
# A runtime is stale after three missed poll-cycle heartbeats. Consumers use
# the persisted poll_seconds rather than inferring cadence from the bar timeframe.
HEARTBEAT_STALE_AFTER_POLLS = 3


@dataclass(frozen=True, slots=True)
class AuxiliarySubscription:
    """One extra, non-executing market-data input for a configured symbol.

    A run has exactly one executing cadence per symbol — two primaries for one
    position would mean two execution cadences for one book. Extra frequencies
    are therefore read-only context, reached through ``ctx.market_data`` and
    never a source of fills. The symbol must already be in the run, so the
    input reuses its resolved instrument and data route rather than
    introducing one the run never resolved.
    """

    symbol: str
    timeframe: str

    def __post_init__(self) -> None:
        for field_name in ("symbol", "timeframe"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"AuxiliarySubscription.{field_name} must be a non-empty string")
        object.__setattr__(self, "symbol", self.symbol.strip())
        object.__setattr__(self, "timeframe", to_canonical(self.timeframe))


@dataclass(frozen=True, slots=True, order=True)
class DecideAt:
    """One decision time per session: a regular-session open or close plus an offset.

    Why the decision time is set apart from the bar timeframe:
    docs/decisions/2026-12-10-scheduled-decisions.md
    """

    anchor: DecisionAnchor
    offset_minutes: int

    def __post_init__(self) -> None:
        if self.anchor not in DECISION_ANCHORS:
            raise ValueError(
                f"decide_at anchor must be one of {DECISION_ANCHORS}, got {self.anchor!r}"
            )
        if isinstance(self.offset_minutes, bool) or not isinstance(self.offset_minutes, int):
            raise ValueError(
                f"decide_at offset_minutes must be an integer, got {self.offset_minutes!r}"
            )


def _decide_at_entries(value: object) -> tuple[DecideAt, ...]:
    """Validate ``ExecutionPolicy.decide_at`` items, sorted and de-duplicated:
    neither their order nor a repeat changes when the strategy decides."""
    if isinstance(value, (str, Mapping)) or not isinstance(value, (list, tuple)):
        raise ValueError("decide_at must be a list of {anchor, offset_minutes} entries or None")
    if not value:
        raise ValueError("decide_at must not be empty; leave it unset to decide on every bar")
    entries: list[DecideAt] = []
    for position, entry in enumerate(value):
        if isinstance(entry, Mapping):
            keys = set(entry)
            if keys != {"anchor", "offset_minutes"}:
                raise ValueError(
                    f"decide_at[{position}] must have exactly the keys anchor and "
                    f"offset_minutes, got {sorted(map(str, keys))}"
                )
            entry = DecideAt(anchor=entry["anchor"], offset_minutes=entry["offset_minutes"])
        if not isinstance(entry, DecideAt):
            raise ValueError(
                f"decide_at[{position}] must be a mapping or DecideAt, got {type(entry).__name__}"
            )
        entries.append(entry)
    return tuple(sorted(set(entries)))


def default_poll_seconds(timeframe: str) -> int:
    """The check cadence a run without ``runtime.poll_seconds`` uses.

    A tenth of a bar, so a bar is seen soon after it is available and the
    next poll comes well before the following bar closes; at least 5 s to
    bound request rates, at most 300 s to bound the Stalled window and keep
    halt and order checks frequent. Reasons:
    docs/decisions/2026-12-10-scheduled-decisions.md
    """
    seconds = int(interval_to_timedelta(timeframe).total_seconds())
    return min(max(seconds // 10, 5), 300)


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """The single cash and PnL ledger used by one engine run.

    A run owns exactly one account; callers coordinate multiple accounts as
    separate runs. Why this is a scope decision rather than a missing
    feature: docs/decisions/2026-09-09-one-run-owns-one-execution-venue.md
    """

    currency: str
    initial_cash: float
    account_id: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, str) or not self.account_id:
            raise ValueError("account_id must be a non-empty string")
        if not isinstance(self.currency, str) or not self.currency:
            raise ValueError("account currency must be a non-empty string")
        if (
            isinstance(self.initial_cash, bool)
            or not isinstance(self.initial_cash, Real)
            or not isfinite(self.initial_cash)
            or self.initial_cash <= 0
        ):
            raise ValueError("account initial_cash must be finite and positive")


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """Run-wide matching and pre-trade liquidity assumptions.

    Backtest and simulation fill an intent without an explicit limit at the
    next bar's open, the first price observed after the decision. Live market
    orders are filled by the broker.

    ``max_bar_volume_participation_rate`` caps the cumulative filled quantity for
    one symbol in one bar. ``None`` disables the cap. With a cap enabled,
    missing (NaN) volume rejects the fill and insufficient volume produces a
    partial fill. Open, limit, and protective fills use the previous completed bar's
    volume so later information cannot change an earlier fill.
    Forced end-of-run exits fill at the completed final close and use its volume.

    ``adv_lookback_sessions`` and ``max_adv_participation_rate`` form one
    optional session-level capacity limit. ADV uses exactly N completed
    sessions, excluding the execution session. Intraday data therefore needs
    a calendar_id for every configured symbol. A session with missing volume
    leaves its windows without ADV, which rejects the fill.

    ``max_rebalance_delay_bars`` bounds how many otherwise eligible backtest
    or live events a ``PortfolioWeights`` decision may wait for every required
    order side and coherent completed-bar snapshot. Zero preserves fail-fast
    execution. In live mode, broker-resting time remains governed separately
    by ``live_order_timeout_seconds``.

    ``rebalance_residual_policy`` opts portfolio targets into cross-bar
    execution slicing. ``discard`` preserves the one-shot compatibility
    behavior; ``fail`` rejects any incomplete staged rebalance without partial
    mutation; ``defer_all`` waits whenever any residual symbol cannot execute,
    while ``defer_symbols`` lets independently executable symbols make progress.

    ``live_order_timeout_seconds`` is a local live-trading safety timeout.
    After the first placement attempt, a non-terminal broker order older than
    this wall-clock duration is canceled and the deployment halts for operator
    review. It is not a broker time-in-force instruction. ``None`` leaves order
    lifetime to the broker; an order still working a bar after placement then
    alerts instead.

    ``warmup_periods`` is the feature-history window in both backtest and
    live/sim: a feature function is given each symbol's last
    ``warmup_periods`` bars. Neither engine decides until every symbol has
    ``history_periods`` bars, which is longer only when the ADV lookback
    needs it; a backtest with ``start`` reads the bars before it as that
    history. It is explicit and validated here because too short a window
    changes engine behavior and can invalidate recursive features, ADV, or
    strategy inputs. ``librae.testing.validate_feature_warmup`` checks that a
    feature function gives on this window the values a full-history backtest
    is given.

    ``decide_at`` calls the strategy only at the given times of each session
    instead of on every bar; ``None`` decides on every bar. Mappings with
    ``anchor`` and ``offset_minutes`` are accepted as entries. The timeframe
    still sets which bars are read and on which grid orders fill.
    """

    max_bar_volume_participation_rate: float | None = 0.1
    adv_lookback_sessions: int | None = None
    max_adv_participation_rate: float | None = None
    max_rebalance_delay_bars: int = 0
    live_order_timeout_seconds: int | None = None
    warmup_periods: int = 720
    rebalance_residual_policy: RebalanceResidualPolicy = "discard"
    decide_at: tuple[DecideAt, ...] | None = None

    def __post_init__(self) -> None:
        if self.decide_at is not None:
            object.__setattr__(self, "decide_at", _decide_at_entries(self.decide_at))
        for field_name in (
            "max_bar_volume_participation_rate",
            "max_adv_participation_rate",
        ):
            rate = getattr(self, field_name)
            if rate is not None and (
                isinstance(rate, bool)
                or not isinstance(rate, (int, float))
                or not isfinite(rate)
                or not 0 < rate <= 1
            ):
                raise ValueError(f"{field_name} must be in (0, 1] or None, got {rate}")

        lookback = self.adv_lookback_sessions
        if lookback is not None and (
            isinstance(lookback, bool) or not isinstance(lookback, int) or lookback <= 0
        ):
            raise ValueError(
                f"adv_lookback_sessions must be a positive integer or None, got {lookback}"
            )
        if (lookback is None) != (self.max_adv_participation_rate is None):
            raise ValueError(
                "adv_lookback_sessions and max_adv_participation_rate must be configured together"
            )
        if (
            isinstance(self.max_rebalance_delay_bars, bool)
            or not isinstance(self.max_rebalance_delay_bars, int)
            or self.max_rebalance_delay_bars < 0
        ):
            raise ValueError("max_rebalance_delay_bars must be a non-negative integer")
        if self.rebalance_residual_policy not in (
            "discard",
            "fail",
            "defer_all",
            "defer_symbols",
        ):
            raise ValueError(
                "rebalance_residual_policy must be 'discard', 'fail', "
                f"'defer_all', or 'defer_symbols', got {self.rebalance_residual_policy!r}"
            )
        if (
            self.rebalance_residual_policy
            in (
                "defer_all",
                "defer_symbols",
            )
            and self.max_rebalance_delay_bars == 0
        ):
            raise ValueError(
                "deferred rebalance_residual_policy requires positive max_rebalance_delay_bars"
            )
        timeout = self.live_order_timeout_seconds
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0
        ):
            raise ValueError(
                f"live_order_timeout_seconds must be a positive integer or None, got {timeout}"
            )
        if (
            isinstance(self.warmup_periods, bool)
            or not isinstance(self.warmup_periods, int)
            or self.warmup_periods <= 0
        ):
            raise ValueError(
                f"warmup_periods must be a positive integer, got {self.warmup_periods}"
            )

    @property
    def history_periods(self) -> int:
        """Bars each symbol needs before the first decision: ``warmup_periods``,
        or ``adv_lookback_sessions + 1`` when that is longer. The longer ADV
        history is fetched and kept, but never lengthens the feature window."""
        return max(self.warmup_periods, (self.adv_lookback_sessions or 0) + 1)


@dataclass(frozen=True, slots=True)
class RuntimePolicy:
    """Operational cadence and concurrency for sim/live polling.

    ``poll_seconds`` left as ``None`` is resolved by ``RunConfig`` from the
    timeframe (``default_poll_seconds``); a value overrides it.
    """

    poll_seconds: int | None = None
    reconciliation_interval_seconds: int = 300
    market_data_workers: int = 1

    def __post_init__(self) -> None:
        if self.poll_seconds is not None and (
            isinstance(self.poll_seconds, bool)
            or not isinstance(self.poll_seconds, int)
            or self.poll_seconds < 0
        ):
            raise ValueError("poll_seconds must be a non-negative integer or None")
        if (
            isinstance(self.reconciliation_interval_seconds, bool)
            or not isinstance(self.reconciliation_interval_seconds, int)
            or self.reconciliation_interval_seconds <= 0
        ):
            raise ValueError("reconciliation_interval_seconds must be a positive integer")
        if (
            isinstance(self.market_data_workers, bool)
            or not isinstance(self.market_data_workers, int)
            or self.market_data_workers <= 0
        ):
            raise ValueError("market_data_workers must be a positive integer")


@dataclass(frozen=True, slots=True)
class RiskPolicy:
    """Optional engine-level portfolio risk limits.

    Rate/weight limits are ratios, not percentages. ``max_order_notional`` is
    denominated in the account currency. ``None`` disables a limit.
    Strategy-specific parameters remain in ``RunConfig.params``.
    """

    max_position_weight: float | None = None
    max_drawdown_rate: float | None = None
    max_gross_exposure: float | None = None
    max_net_exposure: float | None = None
    max_order_notional: float | None = None
    max_limit_price_deviation_rate: float | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "max_position_weight",
            "max_drawdown_rate",
            "max_gross_exposure",
            "max_net_exposure",
            "max_order_notional",
            "max_limit_price_deviation_rate",
        ):
            value = getattr(self, field_name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{field_name} must be finite and positive or None, got {value}")
        limit_price_rate = self.max_limit_price_deviation_rate
        if limit_price_rate is not None and limit_price_rate > 1:
            raise ValueError(
                f"max_limit_price_deviation_rate must be at most 1.0, got {limit_price_rate}"
            )


class FrozenDict(dict[str, object]):
    """JSON-serializable dict that rejects mutation after construction."""

    def _immutable(self, *_args: object, **_kwargs: object) -> None:
        raise TypeError("RunConfig mappings are immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable
    __ior__ = _immutable


# Margin keys a cost override may not set; refused with the replacement named.
_MARGIN_COST_KEYS = frozenset(
    {
        "long_margin_rate",
        "short_margin_rate",
        "maintenance_margin_rate",
        "long_margin_mode",
        "short_margin_mode",
    }
)


def _freeze(value: object, *, path: str) -> object:
    """Validate and detach one caller-owned JSON-like config value."""
    value_type = type(value)
    if value_type is dict or value_type is FrozenDict:
        mapping = cast(dict[object, object], value)
        frozen: dict[str, object] = {}
        for key, item in mapping.items():
            if type(key) is not str:
                raise TypeError(f"{path} mapping keys must be strings")
            string_key = cast(str, key)
            frozen[string_key] = _freeze(item, path=f"{path}[{string_key!r}]")
        return FrozenDict(frozen)
    if value_type is list or value_type is tuple:
        sequence = cast(list[object] | tuple[object, ...], value)
        return tuple(_freeze(item, path=f"{path}[{index}]") for index, item in enumerate(sequence))
    if value is None or value_type is bool or value_type is int or value_type is str:
        return value
    if value_type is float:
        number = cast(float, value)
        if not isfinite(number):
            raise ValueError(f"{path} float values must be finite")
        return number
    raise TypeError(
        f"{path} contains unsupported {value_type.__name__}; "
        "expected JSON-like scalars, dictionaries, lists, or tuples"
    )


def _canonicalize_for_hash(obj: object) -> object:
    """Encode config values with explicit type tags for a stable hash."""
    if obj is None:
        return ("null",)
    if isinstance(obj, bool):
        return ("bool", obj)
    if isinstance(obj, int):
        return ("int", str(obj))
    if isinstance(obj, float):
        if not isfinite(obj):
            raise ValueError("RunConfig float values must be finite")
        return ("float", obj.hex())
    if isinstance(obj, str):
        return ("str", str(obj))
    if isinstance(obj, dict):
        return (
            "mapping",
            [(key, _canonicalize_for_hash(value)) for key, value in sorted(obj.items())],
        )
    if isinstance(obj, (list, tuple)):
        return ("sequence", [_canonicalize_for_hash(value) for value in obj])
    raise TypeError(f"RunConfig contains unsupported {type(obj).__name__}")


def _hash(obj: object) -> str:
    blob = json.dumps(
        _canonicalize_for_hash(obj),
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class RunConfig:
    """Unified parameter container for all execution paths.

    CLI workflows create this through ``build_run()``. Library callers may
    construct it directly and receive the same validation.
    """

    # === Strategy identification (stored in DB) ===
    strategy_name: str
    symbols: tuple[str, ...]
    timeframe: str
    market: str
    data_source: str
    account: AccountConfig
    mode: RunMode
    execution: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    risk: RiskPolicy = field(default_factory=RiskPolicy)
    # Explicit live execution route. It is never inferred from market,
    # data_source, or symbol; instrument_overrides[symbol]["broker"] wins
    # — resolve it through broker_for(), never by reading this field alone.
    broker: str | None = None
    start: str | None = None
    end: str | None = None
    params: dict[str, Any] | None = None
    # Cost-model overrides. cost_overrides applies to every symbol in this
    # run (falls back to the built-in symbol/market registries for anything not listed);
    # symbol_cost_overrides applies to one symbol only and wins over
    # cost_overrides for that symbol — see CostModel.from_config(). In a
    # multi-symbol run, a run-wide multiplier or tick_size may not differ
    # from a registered symbol's own value unless that symbol sets its own
    # in symbol_cost_overrides. symbol_cost_overrides is
    # the escape hatch for a symbol that isn't in the built-in registry
    # (no file to edit, no path to point at — just pass
    # {"MYSYM": {"multiplier": 1.0}}) and for multi-asset runs mixing
    # symbols with different multipliers (e.g. TXFR1=200 + MXFR1=50 in the
    # same tw_futures run). Margin is not a cost: see instrument_overrides.
    cost_overrides: dict[str, float] | None = None
    symbol_cost_overrides: dict[str, dict[str, float]] | None = None
    # Closed per-symbol routing and stable execution-constraint schema. Cost
    # fields remain in symbol_cost_overrides so accounting inputs and venue
    # identifiers cannot be accidentally mixed into CostModel construction.
    # A contract without registered margin declares it here ("margin"), and
    # a rate-basis contract may tighten it with "leverage" (librae.config.symbols).
    instrument_overrides: dict[str, dict[str, object]] | None = None
    # Run-wide trading-session calendar fallback, mirroring market/data_source:
    # resolve_symbol() uses it for any symbol without its own registry entry or
    # instrument_overrides[symbol]["calendar_id"]. Lets a homogeneous, dynamically
    # discovered universe (e.g. a screening strategy) share one calendar without
    # enumerating every symbol up front. None if unset — calendar_id stays optional
    # per SymbolInfo and is only required where session-boundary awareness is
    # actually used (intraday ADV, session-aware resampling).
    # Subscriptions the strategy can run without. Everything else blocks
    # evaluation until its data is ready, which is the default. Declared per
    # run rather than on the instrument or the subscription: the same
    # instrument can be load-bearing for one strategy and a nice-to-have for
    # another, so this is policy, not identity.
    optional_symbols: tuple[str, ...] = ()
    # Extra read-only frequencies for symbols already in the run, reached
    # through ``ctx.market_data``. Without them, a strategy needing daily
    # context while executing hourly has to resample inside itself and pay
    # warmup for the finer bars.
    auxiliary_subscriptions: tuple[AuxiliarySubscription, ...] = ()
    calendar_id: str | None = None
    # Run-wide market-data subscription identity. ``extended`` includes all
    # sessions exposed by the source and is the adapter default; ``regular``
    # requests only the venue's regular session.
    session_mode: MarketDataSessionMode = "extended"

    # === Non-result fields (excluded from config_hash) ===
    runtime: RuntimePolicy = field(default_factory=RuntimePolicy)
    # Free text for people reading the run, stored with it. Editing it must not
    # change a run's identity, its backtest cache key or its live checkpoint.
    description: str | None = None
    # The bar length the console draws the run's charts at by default, stored with it for
    # the same readers: a whole multiple of the timeframe, never finer than it.
    display_timeframe: str | None = None

    def __post_init__(self) -> None:
        """Validate invariants and detach mutable caller-owned values."""
        if not isinstance(self.execution, ExecutionPolicy):
            raise TypeError("execution must be an ExecutionPolicy")
        if not isinstance(self.risk, RiskPolicy):
            raise TypeError("risk must be a RiskPolicy")
        if not isinstance(self.runtime, RuntimePolicy):
            raise TypeError("runtime must be a RuntimePolicy")
        if isinstance(self.symbols, str):
            raise ValueError("symbols must be a collection of identifiers, not one string")
        object.__setattr__(self, "symbols", tuple(self.symbols))
        if not isinstance(self.account, AccountConfig):
            raise TypeError("account must be an AccountConfig")
        if self.instrument_overrides is not None:
            if type(self.instrument_overrides) not in (dict, FrozenDict):
                raise TypeError("instrument_overrides must be a dictionary or None")
            from librae.config.symbols import validate_instrument_overrides

            validate_instrument_overrides(
                self.instrument_overrides,
                symbols=self.symbols,
            )
        for field_name in (
            "params",
            "cost_overrides",
            "symbol_cost_overrides",
            "instrument_overrides",
        ):
            value = getattr(self, field_name)
            if value is not None:
                if type(value) is not dict and type(value) is not FrozenDict:
                    raise TypeError(f"{field_name} must be a dictionary or None")
                object.__setattr__(
                    self,
                    field_name,
                    _freeze(value, path=f"RunConfig.{field_name}"),
                )

        if not self.symbols or any(
            not isinstance(symbol, str) or not symbol for symbol in self.symbols
        ):
            raise ValueError("symbols must contain non-empty string identifiers")
        if self.mode not in ("backtest", "sim", "live"):
            raise ValueError(f"mode must be 'backtest', 'sim', or 'live', got {self.mode!r}")
        if self.mode == "sim" and (
            self.execution.max_rebalance_delay_bars
            or self.execution.rebalance_residual_policy != "discard"
        ):
            raise ValueError(
                "deferred portfolio rebalancing is supported only when mode='backtest'"
            )
        if self.mode == "live" and self.execution.rebalance_residual_policy != "discard":
            raise ValueError("rebalance_residual_policy is supported only when mode='backtest'")
        if len(self.symbols) != len(set(self.symbols)):
            raise ValueError("symbols must not contain duplicates")
        if len(self.symbols) > 1 and "commission_per_contract" in (self.cost_overrides or {}):
            raise ValueError(
                "cost_overrides['commission_per_contract'] would charge every symbol one "
                "per-contract fee, but the fee differs by product; set it per symbol in "
                "symbol_cost_overrides"
            )
        self._refuse_margin_in_cost_overrides()
        from librae.config.symbols import validate_product_overrides

        validate_product_overrides(
            self.symbols,
            instrument_overrides=self.instrument_overrides or {},
            cost_overrides=self.cost_overrides or {},
            symbol_cost_overrides=self.symbol_cost_overrides or {},
        )
        if len(self.symbols) > 1:
            self._refuse_run_wide_contract_economics_over_registered()
        object.__setattr__(self, "optional_symbols", tuple(self.optional_symbols))
        optional = set(self.optional_symbols)
        if len(optional) != len(self.optional_symbols):
            raise ValueError("optional_symbols must not contain duplicates")
        unknown_optional = optional - set(self.symbols)
        if unknown_optional:
            raise ValueError(
                f"optional_symbols must be configured symbols; got {sorted(unknown_optional)}"
            )
        object.__setattr__(self, "auxiliary_subscriptions", tuple(self.auxiliary_subscriptions))
        # Compare against the canonical run timeframe: __post_init__ canonicalizes
        # self.timeframe further down, and build_run passes the YAML form
        # verbatim, so a raw "1h" here would silently accept an auxiliary that
        # duplicates the executing cadence.
        canonical_timeframe = to_canonical(self.timeframe)
        seen_auxiliary: set[tuple[str, str]] = set()
        for auxiliary in self.auxiliary_subscriptions:
            if not isinstance(auxiliary, AuxiliarySubscription):
                raise TypeError("auxiliary_subscriptions must contain AuxiliarySubscription values")
            if auxiliary.symbol not in set(self.symbols):
                raise ValueError(
                    f"auxiliary_subscriptions must reference configured symbols; "
                    f"got {auxiliary.symbol!r}"
                )
            identity = (auxiliary.symbol, auxiliary.timeframe)
            if identity in seen_auxiliary:
                raise ValueError(f"duplicate auxiliary subscription for {auxiliary.symbol!r}")
            seen_auxiliary.add(identity)
            if auxiliary.timeframe == canonical_timeframe:
                raise ValueError(
                    f"auxiliary subscription for {auxiliary.symbol!r} repeats the primary "
                    "cadence; an executing cadence is already subscribed"
                )
        if self.symbols and self.symbols[0] in optional:
            # symbols[0] is the default symbol for bare intents and the run's
            # cadence anchor, so it cannot be an input the run may proceed
            # without.
            raise ValueError(
                f"optional_symbols cannot contain the primary symbol {self.symbols[0]!r}"
            )
        for field_name in ("strategy_name", "timeframe", "market", "data_source"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field_name} must be a non-empty string")
        from librae.config.symbols import validate_data_source_routes

        validate_data_source_routes(
            self.symbols,
            data_source=self.data_source,
            overrides=self.instrument_overrides or {},
        )
        object.__setattr__(self, "timeframe", to_canonical(self.timeframe))
        self._refuse_unsupported_rolls()
        if self.mode != "backtest" and interval_to_timedelta(
            self.timeframe
        ) > interval_to_timedelta("MN1"):
            # A sim or live run's history is read back from equity points within a year of
            # its start, which a bar longer than a month can outrun.
            raise ValueError(
                f"timeframe {self.timeframe} is longer than one month; sim and live run on "
                "bars of a month or shorter"
            )
        self._validate_display_timeframe()
        if self.runtime.poll_seconds is None:
            object.__setattr__(
                self,
                "runtime",
                replace(self.runtime, poll_seconds=default_poll_seconds(self.timeframe)),
            )
        for field_name in ("start", "end", "description"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{field_name} must be a string or None")
        if self.broker is not None and (not isinstance(self.broker, str) or not self.broker):
            raise ValueError("broker must be a non-empty string or None")
        if self.session_mode not in MARKET_DATA_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {MARKET_DATA_SESSION_MODES}, "
                f"got {self.session_mode!r}"
            )
        if self.calendar_id is not None and (
            not isinstance(self.calendar_id, str) or not self.calendar_id
        ):
            raise ValueError("calendar_id must be a non-empty string or None")
        # A run setting under params would be read by nothing but the strategy.
        misplaced = sorted(
            set(self.params or {})
            & {
                item.name
                for section in (
                    RunConfig,
                    AccountConfig,
                    ExecutionPolicy,
                    RiskPolicy,
                    RuntimePolicy,
                )
                for item in fields(section)
            }
        )
        if misplaced:
            raise ValueError(
                f"params {misplaced} name run settings; set them in their RunConfig section"
            )

    def _validate_display_timeframe(self) -> None:
        """A display bar holds a whole number of the run's bars, so none is split."""
        if self.display_timeframe is None:
            return
        if not isinstance(self.display_timeframe, str) or not self.display_timeframe:
            raise ValueError("display_timeframe must be a non-empty string or None")
        display = to_canonical(self.display_timeframe)
        if display.startswith("MN"):
            # A month is no fixed length, and display bars are fixed lengths of time.
            raise ValueError(
                f"display_timeframe {display} must be in minutes, hours, days or weeks"
            )
        shown, step = interval_to_timedelta(display), interval_to_timedelta(self.timeframe)
        if shown < step or shown % step:
            raise ValueError(
                f"display_timeframe {display} must be the timeframe {self.timeframe} or a whole "
                "multiple of it"
            )
        object.__setattr__(self, "display_timeframe", display)

    def _refuse_unsupported_rolls(self) -> None:
        """A rolled series runs on bars of a session or shorter."""
        from librae.config.symbols import refuse_roll_on_long_bars

        rolled = sorted(
            symbol
            for symbol, route in (self.instrument_overrides or {}).items()
            if route.get("roll") is True
        )
        refuse_roll_on_long_bars(rolled, self.timeframe)

    def _refuse_margin_in_cost_overrides(self) -> None:
        """Margin belongs to the instrument, so a cost override may not set it."""
        where = [("cost_overrides", self.cost_overrides or {})] + [
            (f"symbol_cost_overrides[{symbol!r}]", costs)
            for symbol, costs in (self.symbol_cost_overrides or {}).items()
        ]
        for name, costs in where:
            keys = sorted(set(costs) & _MARGIN_COST_KEYS)
            if keys:
                raise ValueError(
                    f"{name} sets {keys}, but margin is not a cost: a contract takes its "
                    "margin from its product or registry entry, or declares the venue's terms "
                    "in instrument_overrides[symbol]['margin']; a rate-basis contract may "
                    "tighten them with instrument_overrides[symbol]['leverage'] (a perpetual "
                    "configured at rate 0.2 is leverage 5); a spot short takes its market's "
                    "short-sale terms, and a spot long is fully paid"
                )

    def _refuse_run_wide_contract_economics_over_registered(self) -> None:
        """A run-wide multiplier or tick_size fills in for symbols without
        their own; across products it would silently replace a registered
        contract's or a product's value, so a value that differs is refused
        instead."""
        from librae.config.symbols import declared_specs

        run_wide = self.cost_overrides or {}
        for field_name in ("multiplier", "tick_size"):
            if field_name not in run_wide:
                continue
            for symbol in self.symbols:
                specs = declared_specs(symbol, (self.instrument_overrides or {}).get(symbol, {}))
                own = getattr(specs, field_name, None)
                if (
                    own is None
                    or own == run_wide[field_name]
                    or field_name in (self.symbol_cost_overrides or {}).get(symbol, {})
                ):
                    continue
                raise ValueError(
                    f"cost_overrides[{field_name!r}]={run_wide[field_name]!r} would replace "
                    f"the registered {field_name}={own!r} of {symbol!r}; set it per symbol "
                    "in symbol_cost_overrides"
                )

    @property
    def symbol(self) -> str:
        """Primary symbol (single-asset convenience)."""
        return self.symbols[0]

    def broker_for(self, symbol: str) -> str | None:
        """Resolve which venue executes *symbol*: the override wins, else the run's.

        The one place this rule lives. Reading ``broker`` directly answers a
        different question on any run that routes a symbol elsewhere, which is
        how a venue check can both miss a real violation and invent one.
        """
        override = (self.instrument_overrides or {}).get(symbol, {})
        resolved = override.get("broker") or self.broker
        return resolved if isinstance(resolved, str) and resolved else None

    @property
    def account_id(self) -> str:
        """Stable identity of this run's single account."""
        return self.account.account_id

    @cached_property
    def config_hash(self) -> str:
        """Deterministic hash of all result-affecting config.

        Includes: strategy_name, symbols, timeframe, market, data_source, broker,
        session_mode, calendar_id, account, start, end, params, cost_overrides,
        symbol_cost_overrides, instrument_overrides, execution, risk.
        Excludes: runtime behavior and description.
        """
        return _hash(self._hash_input())

    def _hash_input(self) -> dict[str, object]:
        """The ``config_hash`` input, before canonicalization."""
        return {
            "strategy_name": self.strategy_name,
            # Primary-symbol order is observable engine behaviour.
            "symbols": self.symbols,
            # Result-affecting: a run that may proceed without an input
            # sees different data than one that blocks on it.
            # Sorted: unlike ``symbols``, optional membership has no
            # observable order, so declaration order must not change
            # the run identity.
            **(
                {"optional_symbols": tuple(sorted(self.optional_symbols))}
                if self.optional_symbols
                else {}
            ),
            # Sorted for the same reason as optional_symbols:
            # declaration order is not observable.
            **(
                {
                    "auxiliary_subscriptions": tuple(
                        sorted(
                            (auxiliary.symbol, auxiliary.timeframe)
                            for auxiliary in self.auxiliary_subscriptions
                        )
                    )
                }
                if self.auxiliary_subscriptions
                else {}
            ),
            "timeframe": self.timeframe,
            "market": self.market,
            "data_source": self.data_source,
            "mode": self.mode,
            "broker": self.broker,
            # ``extended`` is the implicit default. Omitting it keeps
            # live checkpoint/cache keys compatible with configs that
            # never set it, while any other session is a distinct input.
            **({"session_mode": self.session_mode} if self.session_mode != "extended" else {}),
            "calendar_id": self.calendar_id,
            "account": asdict(self.account),
            "start": self.start,
            "end": self.end,
            "params": self.params,
            "cost_overrides": self.cost_overrides,
            "symbol_cost_overrides": self.symbol_cost_overrides,
            "instrument_overrides": self.instrument_overrides,
            "execution": execution_settings(self.execution),
            "risk": asdict(self.risk),
        }


def execution_settings(execution: ExecutionPolicy) -> dict[str, object]:
    """An execution policy as hashed and stored with the run.

    An unset ``decide_at``, deciding on every bar, is left out, as the
    default ``session_mode`` is from the hash: a run that never sets it keeps
    one ``config_hash`` and stored policy.
    """
    settings = asdict(execution)
    if execution.decide_at is None:
        del settings["decide_at"]
    return settings


# The run's environment: where and with what account it ran, not what it is.
_ENVIRONMENT_FIELDS = ("mode", "start", "end", "data_source", "broker", "account")
_ENVIRONMENT_INSTRUMENT_OVERRIDES = ("broker", "data_source", "data_adapter")
_ENVIRONMENT_EXECUTION_FIELDS = ("live_order_timeout_seconds",)


def version_settings(config: RunConfig) -> dict[str, object]:
    """The strategy's settings that ``strategy_version`` hashes, as stored.

    The ``config_hash`` input without the run's environment, so a backtest, a
    sim and a live run of one strategy share it. A symbol whose overrides were
    all environment drops out, as does an emptied ``instrument_overrides``:
    routing one symbol to a broker must not read as a different strategy.
    """
    settings = config._hash_input()
    for name in _ENVIRONMENT_FIELDS:
        del settings[name]
    overrides = {
        symbol: kept
        for symbol, override in (config.instrument_overrides or {}).items()
        if (
            kept := {
                key: value
                for key, value in override.items()
                if key not in _ENVIRONMENT_INSTRUMENT_OVERRIDES
            }
        )
    }
    settings["instrument_overrides"] = overrides or None
    execution = cast(dict[str, object], settings["execution"])
    for name in _ENVIRONMENT_EXECUTION_FIELDS:
        del execution[name]
    # A plain JSON document: it is stored as is and read back for comparison.
    return cast(dict[str, object], json.loads(json.dumps(settings, allow_nan=False)))


def strategy_version(config: RunConfig, code_revision: str | None) -> str | None:
    """Hash of the code revision and ``version_settings``; None when unversioned."""
    return version_from_settings(version_settings(config), code_revision)


def version_from_settings(settings: Mapping[str, object], code_revision: str | None) -> str | None:
    """``strategy_version`` from settings already computed or read back."""
    if code_revision is None:
        return None
    if not isinstance(code_revision, str) or not code_revision.strip():
        raise ValueError("code_revision must be a non-empty string or None")
    return _hash({"code_revision": code_revision.strip(), "settings": dict(settings)})
