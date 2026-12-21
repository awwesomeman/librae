"""Shared CLI utilities for strategy runners.

Provides:
- base_parser(): common CLI arguments
- parse_with_config(): merge config.yaml + CLI args
- build_run(): canonical CLI factory for RunConfig + RunOptions
- run_strategy(): shared main() for all strategy runners, from one StrategySpec
- setup_logging(): root logger config

Config merge priority (low -> high):
    strategy config.yaml -> CLI args
Dict-valued YAML keys (e.g. telegram, strategy) bypass argparse -> attached as dict on Namespace.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING

try:
    import yaml
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(
        "The YAML CLI requires the 'cli' extra: pip install 'librae[cli]'"
    ) from exc

from librae.backtest.cache import build_backtest_cache_key, normalize_backtest_revision
from librae.config.env import RedactSecrets
from librae.core.run_config import (
    AccountConfig,
    AuxiliarySubscription,
    ExecutionPolicy,
    RiskPolicy,
    RunConfig,
    RuntimePolicy,
)
from librae.live.state import normalize_runtime_revision

if TYPE_CHECKING:
    import pandas as pd

    from librae.core.market_data import BatchFeatureFn
    from librae.core.strategy import Strategy
    from librae.integrations import AdapterFactory, HistorySource

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunOptions:
    """Repository orchestration behavior that does not belong to the engine."""

    database_enabled: bool = True
    dry_run: bool = False
    replace_existing: bool = False
    reset_state: bool = False
    backtest_revision: str | None = None
    runtime_revision: str | None = None
    telegram_config: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.dry_run and self.database_enabled:
            raise ValueError("dry_run=True requires database_enabled=False")
        if self.reset_state and not self.database_enabled:
            raise ValueError("reset_state=True requires database_enabled=True")
        revision = normalize_backtest_revision(self.backtest_revision)
        if self.replace_existing and revision is None:
            raise ValueError("replace_existing=True requires backtest_revision")
        object.__setattr__(
            self,
            "backtest_revision",
            revision,
        )
        object.__setattr__(
            self,
            "runtime_revision",
            normalize_runtime_revision(self.runtime_revision),
        )


def _iso_datetime_text(value: str) -> str:
    """Accept an ISO 8601 date or datetime and keep the text as given.

    The text, not a parsed value, enters ``config_hash``, so a caller that
    recomputes the hash from the same arguments gets the same key.
    """
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 date or datetime: {value!r}") from exc
    return value


def _as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def base_parser(description: str) -> argparse.ArgumentParser:
    """Build argument parser with common strategy runner arguments.

    Strategy runners call this, then add strategy-specific args before parse_args().
    """
    p = argparse.ArgumentParser(description=description)
    p.add_argument(
        "--config",
        type=str,
        default=None,
        help="path to strategy config YAML (overrides built-in config)",
    )
    p.add_argument("--mode", default="backtest", choices=["backtest", "sim", "live"])
    p.add_argument(
        "--poll-seconds",
        type=int,
        default=None,
        help="seconds between runtime poll cycles (default: a tenth of the "
        "timeframe, 5 to 300 seconds)",
    )
    p.add_argument(
        "--reconciliation-interval-seconds",
        type=int,
        default=None,
        help="seconds between live broker/account reconciliation checks",
    )
    p.add_argument(
        "--market-data-workers",
        type=int,
        default=None,
        help="bounded concurrent market-data fetches (default: 1)",
    )
    p.add_argument(
        "--start",
        type=_iso_datetime_text,
        default=None,
        help="backtest only: first bar, ISO 8601; overrides strategy.params.start "
        "and periods (requires --end)",
    )
    p.add_argument(
        "--end",
        type=_iso_datetime_text,
        default=None,
        help="backtest only: last bar, ISO 8601; overrides strategy.params.end (requires --start)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-db", action="store_true", help="skip writing to TimescaleDB")
    p.add_argument(
        "--backtest-revision",
        default=None,
        help="caller-owned strategy-code and input-data revision used for backtest caching",
    )
    p.add_argument(
        "--runtime-revision",
        default=None,
        help="caller-owned runtime identity required for live checkpoint compatibility",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="replace the cached run for the same config and backtest revision",
    )
    p.add_argument(
        "--reset-state",
        action="store_true",
        help="delete this config's simulation checkpoint instead of running "
        "(next start begins a fresh run_id); does not touch trade/equity history, "
        "and never clears a live checkpoint",
    )
    return p


def parse_with_config(
    parser: argparse.ArgumentParser,
    config_path: str | Path | None = None,
) -> argparse.Namespace:
    """Parse CLI args, applying config YAML as defaults.

    Args:
        config_path: Path to strategy's own config.yaml -- the single source
            of truth for strategy parameters. ``--config`` on the CLI
            overrides this path.

    Priority (low -> high): config_path -> --config (if provided) -> CLI args.
    Dict-valued YAML keys are attached to the returned Namespace as dict
    attributes, not passed through argparse.
    """
    # WHY: Two-pass parse -- first pass gets --config path,
    # second pass uses config values as defaults for unprovided args.
    args, _ = parser.parse_known_args()

    resolved = Path(args.config) if args.config else (Path(config_path) if config_path else None)

    structured: dict[str, object] = {}

    if resolved:
        try:
            with open(resolved) as f:
                config = yaml.safe_load(f) or {}
        except FileNotFoundError:
            logger.warning("Config file not found: %s", resolved)
        else:
            # WHY: dict values are structured config (strategy, telegram, etc.)
            # that argparse can't handle -- attach them to Namespace directly.
            # Scalars go to argparse as defaults so CLI args can override them.
            flat: dict[str, object] = {}
            for k, v in config.items():
                if isinstance(v, dict):
                    structured[k] = v
                else:
                    flat[k.replace("-", "_")] = v

            parser.set_defaults(**flat)

    result = parser.parse_args()

    # Attach structured keys as attributes
    for k, v in structured.items():
        setattr(result, k, v)

    return result


# ---------------------------------------------------------------------------
# Timeframe flooring (for periods -> start/end conversion)
# ---------------------------------------------------------------------------


def floor_to_timeframe(dt: datetime, timeframe: str) -> datetime:
    """Floor datetime to timeframe boundary.

    E.g. 14:32:01 H1 -> 14:00:00, 14:32:01 M5 -> 14:30:00
    Ensures config_hash stability within the same bar window.
    """
    from librae.core.utils import interval_to_timedelta

    td = interval_to_timedelta(timeframe)
    total_secs = int(td.total_seconds())
    if total_secs <= 0:
        return dt
    epoch = int(dt.timestamp())
    floored_epoch = (epoch // total_secs) * total_secs
    return datetime.fromtimestamp(floored_epoch, tz=UTC)


def _resolve_market_and_data_source(
    symbols: list[str],
    market: str | None,
    data_source: str | None,
    instrument_overrides: dict[str, dict[str, str]] | None = None,
) -> tuple[str, str]:
    """Resolve routing metadata for every symbol.

    Registry values are authoritative; run-wide values are fallbacks for
    unregistered homogeneous universes, and instrument_overrides handles
    mixed universes. A heterogeneous result is represented as
    ``("multi", "multi")`` instead of borrowing the first symbol's route.
    A declared data_source other than ``multi`` is returned unchanged so
    RunConfig can check it against every symbol; returning the resolved value
    would hide a disagreement from that check.
    """
    from librae.config.symbols import declared_specs, load_symbol_registry

    registry = load_symbol_registry()
    overrides = instrument_overrides or {}
    resolved_markets: set[str] = set()
    resolved_sources: set[str] = set()
    for sym in symbols:
        entry = registry.get(sym)
        route = overrides.get(sym, {})
        specs = declared_specs(sym, route)
        symbol_market = route.get("market") or (specs.market if specs else market)
        symbol_source = route.get("data_source") or (entry.data_source if entry else data_source)
        if symbol_market is None or symbol_source is None:
            raise ValueError(
                f"market/data_source cannot be resolved for {sym!r}; set run-wide "
                "values or instrument_overrides for that symbol"
            )
        if market not in (None, "multi") and market != symbol_market:
            raise ValueError(
                f"config.yaml market={market!r} for {sym!r} disagrees with "
                f"its resolved market ({symbol_market!r})"
            )
        resolved_markets.add(symbol_market)
        resolved_sources.add(symbol_source)

    resolved_market = next(iter(resolved_markets)) if len(resolved_markets) == 1 else "multi"
    if data_source not in (None, "multi"):
        return resolved_market, data_source
    resolved_source = next(iter(resolved_sources)) if len(resolved_sources) == 1 else "multi"
    return resolved_market, resolved_source


# ---------------------------------------------------------------------------
# build_run() — CLI factory for RunConfig + RunOptions
# ---------------------------------------------------------------------------


def _parse_auxiliary_subscriptions(raw: object) -> tuple[AuxiliarySubscription, ...]:
    """Read auxiliary declarations with the same care as every other key.

    Indexing the entries directly turned a bare string or a missing timeframe
    into a TypeError or a bare KeyError that named neither the key nor the
    file — the list of plain strings one line above in optional_symbols makes
    the string form the natural mistake.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("strategy.auxiliary_subscriptions must be a list of entries")
    parsed: list[AuxiliarySubscription] = []
    for position, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(
                f"strategy.auxiliary_subscriptions[{position}] must be a mapping with "
                "'symbol' and 'timeframe'"
            )
        missing = sorted({"symbol", "timeframe"} - set(entry))
        if missing:
            raise ValueError(f"strategy.auxiliary_subscriptions[{position}] is missing {missing}")
        parsed.append(
            AuxiliarySubscription(symbol=str(entry["symbol"]), timeframe=str(entry["timeframe"]))
        )
    return tuple(parsed)


def build_run(strategy_name: str, run_file: str) -> tuple[RunConfig, RunOptions]:
    """Build engine config and orchestration options from CLI + YAML.

    This is the canonical repository runner factory. It:
    1. Parse start/end from --start/--end, else params (or convert periods -> start/end)
    2. Extract per-run and per-symbol overrides
    3. Derive dry-run behavior and database wiring
    """
    p = base_parser(f"{strategy_name} strategy")
    config_path = Path(run_file).parent / "config.yaml"
    args = parse_with_config(p, config_path=config_path)

    scfg = getattr(args, "strategy", {})
    params = dict(scfg.get("params", {}))
    if "perf" in scfg:
        raise ValueError(
            "strategy.perf was removed; annualization and grouped performance "
            "belong in post-run analysis"
        )
    if "symbol_overrides" in scfg:
        raise ValueError("strategy.symbol_overrides was renamed to strategy.symbol_cost_overrides")
    execution_raw = scfg.get("execution", {})
    if not isinstance(execution_raw, dict):
        raise ValueError("strategy.execution must be a mapping")
    unknown_execution_keys = set(execution_raw) - {
        "max_bar_volume_participation_rate",
        "adv_lookback_sessions",
        "max_adv_participation_rate",
        "max_rebalance_delay_bars",
        "rebalance_residual_policy",
        "live_order_timeout_seconds",
        "warmup_periods",
        "decide_at",
    }
    if unknown_execution_keys:
        raise ValueError(f"unknown strategy.execution settings: {sorted(unknown_execution_keys)}")
    risk_raw = scfg.get("risk", {})
    if not isinstance(risk_raw, dict):
        raise ValueError("strategy.risk must be a mapping")
    unknown_risk_keys = set(risk_raw) - {
        "max_position_weight",
        "max_drawdown_rate",
        "max_gross_exposure",
        "max_net_exposure",
        "max_order_notional",
        "max_limit_price_deviation_rate",
    }
    if unknown_risk_keys:
        raise ValueError(f"unknown strategy.risk settings: {sorted(unknown_risk_keys)}")
    symbols_raw = scfg.get("symbol", scfg.get("symbols", ""))
    if isinstance(symbols_raw, list):
        symbols = symbols_raw
    else:
        symbols = [s.strip() for s in str(symbols_raw).split(",")]

    timeframe = scfg.get("timeframe", "H1")
    instrument_overrides = scfg.get("instrument_overrides")
    market, data_source = _resolve_market_and_data_source(
        symbols,
        scfg.get("market"),
        scfg.get("data_source"),
        instrument_overrides,
    )
    if "initial_balance" in scfg:
        raise ValueError("strategy.initial_balance was replaced by strategy.account.initial_cash")
    account_raw = scfg.get("account")
    if account_raw is None:
        from librae.config.symbols import declared_specs

        routes = instrument_overrides or {}
        currencies = {
            routes.get(symbol, {}).get("currency")
            or getattr(declared_specs(symbol, routes.get(symbol, {})), "currency", None)
            for symbol in symbols
        }
        if None in currencies or len(currencies) != 1:
            raise ValueError(
                "strategy.account is required when account currency cannot be "
                "inferred as one value for all symbols"
            )
        account = AccountConfig(
            currency=str(next(iter(currencies))),
            initial_cash=scfg.get("initial_cash", 100_000),
        )
    else:
        if not isinstance(account_raw, dict) or not account_raw:
            raise ValueError("strategy.account must be a mapping")
        if "initial_cash" in scfg:
            raise ValueError("strategy.initial_cash is only valid for an inferred single account")
        unknown_account_keys = set(account_raw) - {
            "account_id",
            "currency",
            "initial_cash",
        }
        if unknown_account_keys:
            raise ValueError(f"unknown strategy.account settings: {sorted(unknown_account_keys)}")
        try:
            account = AccountConfig(
                account_id=account_raw.get("account_id", "default"),
                currency=account_raw["currency"],
                initial_cash=account_raw["initial_cash"],
            )
        except KeyError as exc:
            raise ValueError("strategy.account requires currency and initial_cash") from exc

    # 1. Parse start/end (pop from params so they don't enter config_hash via
    # params). periods is a data-window specifier, not a strategy param, so it
    # is popped even when start/end are given.
    start = params.pop("start", None)
    end = params.pop("end", None)
    periods = params.pop("periods", None)
    if args.start is not None or args.end is not None:
        # Sim and live run from now and never read start/end; accepting the
        # flags there would suggest a window the run does not have.
        if args.mode != "backtest":
            raise ValueError(
                f"--start and --end apply to backtest only; mode={args.mode!r} runs "
                "from now and does not read them"
            )
        if args.start is None or args.end is None:
            raise ValueError("--start and --end must be given together")
        if _as_utc(args.start) >= _as_utc(args.end):
            raise ValueError(f"--start {args.start} must be before --end {args.end}")
        start, end = args.start, args.end
    elif start is None and periods is not None:
        from librae.core.utils import interval_to_timedelta

        now = datetime.now(UTC)
        end_dt = floor_to_timeframe(now, timeframe)
        start_dt = end_dt - interval_to_timedelta(timeframe) * periods
        start = start_dt.isoformat()
        end = end_dt.isoformat()

    # 2. Extract per-run and per-symbol configuration
    cost_overrides = scfg.get("cost_overrides")
    symbol_cost_overrides = scfg.get("symbol_cost_overrides")

    # 3. dry_run -> no_db
    dry_run = args.dry_run
    if args.mode == "live" and dry_run:
        raise ValueError(
            "--mode live --dry-run is unsafe: dry-run only disables persistence and "
            "notifications; use --mode sim for no-order execution"
        )
    no_db = args.no_db or dry_run

    reconciliation_interval_seconds = (
        args.reconciliation_interval_seconds
        if args.reconciliation_interval_seconds is not None
        else 300
    )
    market_data_workers = args.market_data_workers if args.market_data_workers is not None else 1

    execution = ExecutionPolicy(**execution_raw)
    risk = RiskPolicy(**risk_raw)

    config = RunConfig(
        strategy_name=strategy_name,
        symbols=symbols,
        timeframe=timeframe,
        market=market,
        data_source=data_source,
        account=account,
        mode=args.mode,
        execution=execution,
        risk=risk,
        broker=scfg.get("broker"),
        session_mode=scfg.get("session_mode", "extended"),
        optional_symbols=tuple(scfg.get("optional_symbols", ()) or ()),
        auxiliary_subscriptions=_parse_auxiliary_subscriptions(scfg.get("auxiliary_subscriptions")),
        calendar_id=scfg.get("calendar_id"),
        start=start,
        end=end,
        params=params or None,
        cost_overrides=cost_overrides,
        symbol_cost_overrides=symbol_cost_overrides,
        instrument_overrides=instrument_overrides,
        description=scfg.get("description"),
        display_timeframe=scfg.get("display_timeframe"),
        runtime=RuntimePolicy(
            poll_seconds=args.poll_seconds,
            reconciliation_interval_seconds=reconciliation_interval_seconds,
            market_data_workers=market_data_workers,
        ),
    )
    options = RunOptions(
        database_enabled=not no_db,
        dry_run=dry_run,
        replace_existing=args.force,
        reset_state=args.reset_state,
        backtest_revision=args.backtest_revision,
        runtime_revision=args.runtime_revision,
        telegram_config=getattr(args, "telegram", None),
    )
    if config.mode == "live" and options.runtime_revision is None:
        raise ValueError("--runtime-revision is required for live mode")
    if config.mode == "backtest" and options.database_enabled and config.auxiliary_subscriptions:
        # The backtest writer refuses them; failing here saves running the
        # whole backtest only to lose it at the write.
        raise ValueError(
            "a backtest with strategy.auxiliary_subscriptions cannot be saved to the "
            "database; pass --no-db to run it without saving"
        )
    return config, options


# ---------------------------------------------------------------------------
# check_existing_run() — revision-aware dedup for backtest
# ---------------------------------------------------------------------------


def check_existing_run(
    config: RunConfig,
    backtest_revision: str | None,
) -> str | None:
    """Revision-aware cache check. Returns an existing run_id or None.

    Shared by strategy backtest + signal backtest.
    """
    cache_key = build_backtest_cache_key(config.config_hash, backtest_revision)
    if cache_key is None:
        return None

    try:
        import psycopg2

        from librae.db.timescale_reader import get_run_by_backtest_cache_key
    except ImportError as exc:
        logger.warning(
            "Database dedup is unavailable because the optional 'db' dependencies "
            "could not be imported (%s). From a repository clone run "
            "'uv sync --extra db', or pass --no-db when persistence is not needed.",
            exc,
        )
        return None

    if not os.getenv("TIMESCALE_DSN"):
        logger.warning(
            "backtest cache check skipped: TIMESCALE_DSN is not set. Pass --no-db "
            "to suppress this check entirely."
        )
        return None
    try:
        existing = get_run_by_backtest_cache_key(cache_key)
    except psycopg2.OperationalError:
        # Only an unreachable database may skip dedup; any other error is a
        # bug that would make every run miss the cache.
        logger.warning(
            "backtest cache check failed (TimescaleDB unreachable?) — "
            "skipping dedup and running the backtest. Pass --no-db to "
            "suppress this check entirely.",
            exc_info=True,
        )
        return None
    if not existing:
        return None

    logger.info(
        "Run with backtest_cache_key=%s exists (run_id=%s), skipping",
        cache_key,
        existing["run_id"],
    )
    return existing["run_id"]


# ---------------------------------------------------------------------------
# reset_realtime_state() — delete a sim/live checkpoint, not its history
# ---------------------------------------------------------------------------


def reset_realtime_state(config: RunConfig) -> None:
    """Delete this config's simulation checkpoint so the next start begins a
    fresh run_id. Does not touch position_events/equity_curve/etc — those are
    real execution history, not derivable from the checkpoint, and require
    a separate, explicit decision to discard.

    Works on a checkpoint this build cannot read, which is the situation that
    most often sends an operator here: after a _STATE_SCHEMA_VERSION bump the
    engine refuses to start, and the only way forward is to clear the old
    checkpoint.

    Live checkpoints are deliberately out of reach. Their state key includes an
    adapter-observed execution identity, so a config hash alone cannot tell a
    paper checkpoint from a production one, and clearing the wrong one restarts
    a funded account with an empty book while the broker still holds the
    positions. See the live-migration procedure in
    docs/guides/optional-infrastructure.md.
    """
    if config.mode == "backtest":
        raise ValueError("--reset-state applies to sim/live only; backtest has no checkpoint")
    if config.mode == "live":
        raise ValueError(
            "--reset-state does not clear live checkpoints: the live state key includes "
            "the adapter-observed execution identity, so a config hash alone cannot "
            "select between a paper and a production checkpoint. Follow the live "
            "migration procedure in docs/guides/optional-infrastructure.md — stop flat, "
            "then start a new checkpoint or migrate the stored document explicitly."
        )

    from librae.db.timescale_state import TimescaleLiveStateStore
    from librae.live.execution_identity import runtime_state_key

    state_key = runtime_state_key(config.mode, config.config_hash)
    store = TimescaleLiveStateStore()

    if not store.acquire_lease(state_key):
        raise RuntimeError(
            f"cannot reset state_key={state_key!r}: another sim/live process "
            "currently holds its lease — stop it first"
        )
    try:
        try:
            existing = store.load(state_key)
        except ValueError as exc:
            # A checkpoint this build cannot parse — a runtime-state schema
            # bump is the usual cause — is the case this command exists for,
            # so clearing one must never require parsing it first. Reaching
            # here means a row was read, so there is something to delete.
            store.delete(state_key)
            logger.info(
                "Deleted unreadable checkpoint for state_key=%s (%s); next start "
                "begins a fresh run — trade/equity history is untouched",
                state_key,
                exc,
            )
            return
        if existing is None:
            logger.info("No checkpoint found for state_key=%s; nothing to reset", state_key)
            return
        store.delete(state_key)
        logger.info(
            "Deleted checkpoint for state_key=%s (was run_id=%s); next start begins "
            "a fresh run — trade/equity history for that run_id is untouched",
            state_key,
            existing.run_id,
        )
    finally:
        store.release_lease(state_key)


# ---------------------------------------------------------------------------
# run_strategy() — shared main() for all strategy runners
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StrategyParts:
    """The strategy object and its one feature callback, used by every mode.

    ``features`` is the per-symbol ``feature_fn`` and ``batch_features`` the
    cross-asset ``batch_feature_fn``; exactly one is given.
    """

    strategy: Strategy
    features: Callable[[pd.DataFrame], pd.DataFrame] | None = None
    batch_features: BatchFeatureFn | None = None

    def __post_init__(self) -> None:
        if (self.features is None) == (self.batch_features is None):
            raise ValueError("StrategyParts takes exactly one of features and batch_features")


@dataclass(frozen=True, slots=True)
class StrategySpec:
    """One strategy definition that ``run_strategy`` runs in backtest, sim and live.

    ``build`` is the one place ``config.params`` is read. ``history`` supplies
    a backtest's bars; without it the strategy runs sim and live only.
    ``adapter_factories`` and ``data_adapter_overrides`` reach
    ``build_live_trader`` unchanged, the overrides built from the run's config.
    """

    build: Callable[[RunConfig], StrategyParts]
    history: HistorySource | None = None
    adapter_factories: Mapping[str, AdapterFactory] | None = None
    data_adapter_overrides: Callable[[RunConfig], Mapping[str, object]] | None = None


def run_strategy(strategy_name: str, run_file: str, spec: StrategySpec) -> None:
    """Run a strategy in the mode its command line selects.

    ``strategy_name`` and ``run_file`` go to ``build_run``. A backtest is
    skipped when the database already holds one under the same
    configuration and ``--backtest-revision``, unless ``--force``. Otherwise
    it fetches every subscription through ``spec.history`` from the
    ``history_periods`` bars before ``config.start`` through ``config.end``,
    runs ``Backtest`` with the spec's feature callback, so each bar's
    features come from the window sim reads, prints the metrics, and unless
    ``--no-db`` saves the result, its signals and its bars from
    ``config.start`` on.
    """
    setup_logging()
    config, options = build_run(strategy_name, run_file)
    if options.reset_state:
        reset_realtime_state(config)
        return
    if config.mode == "backtest" and spec.history is None:
        raise ValueError(
            f"{strategy_name!r} has no history source, so it runs only in sim and live; "
            "give its StrategySpec a history to backtest it"
        )
    log_run_summary(config, options)
    if config.mode == "backtest":
        _run_backtest(config, options, spec)
        return

    from librae.orchestration.live import build_live_trader

    parts = spec.build(config)
    trader = build_live_trader(
        parts.strategy,
        parts.features,
        config=config,
        batch_feature_fn=parts.batch_features,
        database_enabled=options.database_enabled,
        telegram_config=options.telegram_config,
        notify=not options.dry_run,
        runtime_revision=options.runtime_revision,
        adapter_factories=spec.adapter_factories,
        data_adapter_overrides=(
            spec.data_adapter_overrides(config) if spec.data_adapter_overrides else None
        ),
    )
    trader.run()


def _window_end(value: str) -> datetime:
    """``config.end`` in UTC as the last bar start to include; a date covers its whole UTC day."""
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return _as_utc(value).astimezone(UTC)
    return datetime.combine(day, time.max, tzinfo=UTC)


def _history_frame(
    frame: object, label: str, start: datetime, end: datetime, *, primary: bool
) -> pd.DataFrame:
    """One history frame indexed by bar start in UTC, cut at ``end``.

    A primary must have a bar in ``[start, end]``: without one the run would
    trade nothing of it, or end before the window it is saved under.
    """
    import pandas as pd

    if not isinstance(frame, pd.DataFrame) or "ts" not in frame.columns:
        raise ValueError(f"history for {label} must be a DataFrame with a ts column")
    if frame.empty:
        raise ValueError(f"history for {label} has no bar up to {end.isoformat()}")
    starts = pd.DatetimeIndex(frame["ts"])
    if starts.hasnans:
        raise ValueError(f"history for {label} has a ts that is NaT")
    if starts.tz is None:
        raise ValueError(f"history for {label} must have timezone-aware ts")
    bars = frame.drop(columns="ts").set_axis(starts.tz_convert("UTC").rename("datetime"))
    bars = bars[bars.index <= end]
    if bars.empty:
        raise ValueError(f"history for {label} has no bar up to {end.isoformat()}")
    if primary and not (bars.index >= start).any():
        raise ValueError(
            f"history for {label} has no bar from {start.isoformat()} to {end.isoformat()}"
        )
    return bars


def _days_within(
    days: Iterable[str], start: datetime, end: datetime, calendar_id: str | None
) -> list[str]:
    """The ``YYYY-MM-DD`` session dates from ``days`` that fall in ``[start, end]``, dated in the
    calendar's own time zone, which is the zone a session's date is given in."""
    from zoneinfo import ZoneInfo

    from librae.core.trading_calendar import calendar_timezone

    zone = ZoneInfo(calendar_timezone(calendar_id))
    first = start.astimezone(zone).date().isoformat()
    last = end.astimezone(zone).date().isoformat()
    return [day for day in days if first <= day <= last]


def _run_backtest(config: RunConfig, options: RunOptions, spec: StrategySpec) -> None:
    import pandas as pd

    from librae.backtest.engine import Backtest
    from librae.config.symbols import resolve_symbol
    from librae.core.cost_model import CostModel
    from librae.core.market_data import subscription_from_instrument

    if config.start is None or config.end is None:
        raise ValueError(
            "a backtest needs its window: pass --start and --end, or set start and end "
            "(or periods) in strategy.params"
        )
    if (
        options.database_enabled
        and options.backtest_revision is not None
        and not options.replace_existing
        and check_existing_run(config, options.backtest_revision) is not None
    ):
        return
    history = spec.history
    assert history is not None  # run_strategy refuses a backtest without one
    parts = spec.build(config)
    start = _as_utc(config.start).astimezone(UTC)
    end = _window_end(config.end)
    if start > end:
        raise ValueError(f"backtest start {config.start} is after its end {config.end}")

    data_gaps: list[dict[str, str]] | None = None

    def fetch(symbol: str, timeframe: str, *, primary: bool = True) -> pd.DataFrame:
        frame = history(
            symbol,
            timeframe,
            start,
            end,
            history_periods=config.execution.history_periods,
            session_mode=config.session_mode,
        )
        nonlocal data_gaps
        if primary and "data_gaps" in frame.attrs:  # the window's sessions, not the warmup's
            calendar_id = resolve_symbol(config, symbol).calendar_id
            data_gaps = (data_gaps or []) + [
                {"symbol": symbol, "date": day}
                for day in _days_within(frame.attrs["data_gaps"], start, end, calendar_id)
            ]
        return _history_frame(frame, f"{symbol} {timeframe}", start, end, primary=primary)

    data = pd.concat(
        {symbol: fetch(symbol, config.timeframe) for symbol in config.symbols},
        names=["symbol", "datetime"],
    )
    auxiliary_data = {}
    for auxiliary in config.auxiliary_subscriptions:
        instrument = resolve_symbol(
            config,
            auxiliary.symbol,
            multiplier=CostModel.from_config(config, symbol=auxiliary.symbol).multiplier,
        )
        subscription = subscription_from_instrument(
            instrument, timeframe=auxiliary.timeframe, session_mode=config.session_mode
        )
        auxiliary_data[subscription] = fetch(auxiliary.symbol, auxiliary.timeframe, primary=False)

    backtest = Backtest(
        data=data,
        strategy=parts.strategy,
        config=config,
        auxiliary_data=auxiliary_data or None,
        feature_fn=parts.features,
        batch_feature_fn=parts.batch_features,
    )
    backtest.run()
    output = backtest.build_output()
    print(output.metrics)
    if not options.database_enabled:
        return

    from librae.db.timescale_writer import save_strategy_results

    bars = data[data.index.get_level_values("datetime") >= start]
    signals = backtest.signals
    save_strategy_results(
        output,
        bars.drop(columns=[column for column in signals.columns if column in bars]).join(signals),
        config,
        replace_existing=options.replace_existing,
        backtest_revision=options.backtest_revision,
        store_bars=True,
        data_gaps=data_gaps,
    )
    logger.info("Saved backtest run_id=%s", output.run_metadata.run_id)


def _mask_token(token: str) -> str:
    if len(token) <= 8:
        return "****"
    return f"{token[:4]}...{token[-4:]}"


def _get_code_rev() -> str:
    try:
        out = subprocess.check_output(
            ["git", "describe", "--always", "--dirty"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception as exc:
        logger.warning("git describe failed, code_rev will be 'unknown': %s", exc)
        return "unknown"


def log_run_summary(config: RunConfig, options: RunOptions) -> None:
    """Log engine configuration and repository orchestration separately."""
    telegram = options.telegram_config or {}
    masked_telegram = (
        {
            key: (_mask_token(str(value)) if "token" in key.lower() else value)
            for key, value in telegram.items()
        }
        if telegram
        else None
    )
    lines = [
        "=" * 60,
        "Run Config:",
        f"  strategy:    {config.strategy_name}",
        f"  symbols:     {config.symbols}",
        f"  timeframe:   {config.timeframe}",
        f"  mode:        {config.mode}",
        f"  data_source: {config.data_source}",
        f"  broker:      {config.broker}",
        f"  start:       {config.start}",
        f"  end:         {config.end}",
        f"  config_hash: {config.config_hash}",
        f"  code_rev:    {options.runtime_revision or _get_code_rev()}",
        "  --- strategy params (stored in DB) ---",
        f"  account:     {config.account}",
        f"  params:      {config.params}",
        f"  cost_overrides: {config.cost_overrides}",
        f"  symbol_cost_overrides: {config.symbol_cost_overrides}",
        f"  instrument_overrides: {config.instrument_overrides}",
        f"  optional_symbols: {config.optional_symbols}",
        f"  auxiliary_subscriptions: {config.auxiliary_subscriptions}",
        f"  calendar_id: {config.calendar_id}",
        f"  session_mode: {config.session_mode}",
        f"  execution:   {config.execution}",
        f"  risk:        {config.risk}",
        "  --- orchestration options ---",
        f"  database_enabled: {options.database_enabled}",
        f"  dry_run:     {options.dry_run}",
        f"  replace_existing: {options.replace_existing}",
        f"  backtest_revision: {options.backtest_revision}",
        f"  runtime_revision: {options.runtime_revision}",
        f"  runtime:     {config.runtime}",
        f"  telegram:    {masked_telegram}",
        "=" * 60,
    ]
    logger.info("\n".join(lines))


def setup_logging() -> None:
    """Configure root logger for strategy runners."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Filters only run on the handler that owns them, so attach to every
    # root handler rather than the root logger.
    redact = RedactSecrets()
    for handler in logging.getLogger().handlers:
        handler.addFilter(redact)
