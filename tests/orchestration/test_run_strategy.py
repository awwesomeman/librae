"""run_strategy runs one StrategySpec in backtest, sim and live."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from librae import Context, OrderIntent, Strategy, attach_funding_rate, interval_to_timedelta
from librae.core.run_config import (
    AccountConfig,
    AuxiliarySubscription,
    ExecutionPolicy,
    RunConfig,
)
from librae.orchestration.cli import RunOptions, StrategyParts, StrategySpec, run_strategy

from tests.conftest import FULL_MARGIN_DECLARATION

_REVISION = "sha256:" + "0" * 64


class _EnterOnSignal(Strategy):
    def __init__(self) -> None:
        self.calls: list[pd.Timestamp] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(pd.Timestamp(ctx.ts))
        if not ctx.positions.get(ctx.symbol) and ctx.bar.get("entry_signal"):
            return [OrderIntent(action="long", symbol=ctx.symbol, quantity=1.0)]
        return []


class _RecordingFeatures:
    """A feature function that records the window each call is given."""

    def __init__(self) -> None:
        self.window_lengths: list[int] = []

    def __call__(self, bars: pd.DataFrame) -> pd.DataFrame:
        self.window_lengths.append(len(bars))
        out = bars.copy()
        out["entry_signal"] = (out["close"] > out["close"].mean()).astype(float)
        return out


class _History:
    """H1 bars from history_periods before start through end, plus a bar after end."""

    def __init__(self, *, columns: dict[str, float] | None = None) -> None:
        self.calls: list[tuple[str, str, datetime, datetime, int, str]] = []
        self._columns = columns or {}

    def __call__(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        history_periods: int,
        session_mode: str,
    ) -> pd.DataFrame:
        self.calls.append((symbol, timeframe, start, end, history_periods, session_mode))
        step = interval_to_timedelta(timeframe)
        ts = pd.date_range(pd.Timestamp(start) - step * history_periods, end, freq=step)
        ts = ts.append(pd.DatetimeIndex([ts[-1] + step]))
        close = 100 + np.sin(np.arange(len(ts)) / 3.0)
        return pd.DataFrame(
            {
                "ts": ts,
                "open": close,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 1_000.0,
                **self._columns,
            }
        )


def _config(**overrides: object) -> RunConfig:
    defaults: dict[str, object] = dict(
        strategy_name="probe",
        symbols=["BTCUSDT"],
        timeframe="H1",
        market="crypto",
        data_source="binance_spot",
        account=AccountConfig(currency="USDT", initial_cash=100_000.0),
        mode="backtest",
        execution=ExecutionPolicy(warmup_periods=5),
        start="2024-01-02",
        end="2024-01-03",
    )
    defaults.update(overrides)
    return RunConfig(**defaults)


def _run(
    spec: StrategySpec,
    config: RunConfig,
    options: RunOptions,
    *,
    existing_run: str | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Run ``spec`` as a runner would; return the cache lookup and the save."""
    with (
        patch("librae.orchestration.cli.build_run", return_value=(config, options)),
        patch("librae.orchestration.cli.check_existing_run", return_value=existing_run) as lookup,
        patch("librae.db.timescale_writer.save_strategy_results") as save,
    ):
        run_strategy("probe", "run.py", spec)
    return lookup, save


def _spec(
    history: _History | None = None,
    *,
    strategy: Strategy | None = None,
    features: _RecordingFeatures | None = None,
) -> StrategySpec:
    return StrategySpec(
        build=lambda config: StrategyParts(
            strategy=strategy or _EnterOnSignal(), features=features or _RecordingFeatures()
        ),
        history=history,
    )


def test_strategy_parts_take_exactly_one_feature_callback() -> None:
    with pytest.raises(ValueError, match="exactly one of features and batch_features"):
        StrategyParts(strategy=_EnterOnSignal())
    with pytest.raises(ValueError, match="exactly one of features and batch_features"):
        StrategyParts(strategy=_EnterOnSignal(), features=MagicMock(), batch_features=MagicMock())


def test_reset_state_resets_and_runs_nothing() -> None:
    config = _config(mode="sim")
    options = RunOptions(database_enabled=True, reset_state=True)
    build = MagicMock()

    with (
        patch("librae.orchestration.cli.build_run", return_value=(config, options)),
        patch("librae.orchestration.cli.reset_realtime_state") as reset,
        patch("librae.orchestration.live.build_live_trader") as trader,
    ):
        run_strategy("probe", "run.py", StrategySpec(build=build))

    reset.assert_called_once_with(config)
    build.assert_not_called()
    trader.assert_not_called()


def test_a_spec_without_history_refuses_a_backtest_before_anything_runs() -> None:
    build = MagicMock()

    with (
        patch(
            "librae.orchestration.cli.build_run",
            return_value=(_config(), RunOptions(database_enabled=False)),
        ),
        patch("librae.orchestration.cli.log_run_summary") as log_summary,
        pytest.raises(ValueError, match="has no history source, so it runs only in sim and live"),
    ):
        run_strategy("probe", "run.py", StrategySpec(build=build))

    build.assert_not_called()
    log_summary.assert_not_called()


@pytest.mark.parametrize("batch", [False, True], ids=["features", "batch_features"])
def test_sim_runs_the_built_parts_through_the_deployment_factory(batch: bool) -> None:
    config = _config(mode="sim")
    options = RunOptions(database_enabled=False, dry_run=True, telegram_config={"chat_id": "1"})
    strategy = _EnterOnSignal()
    callback = MagicMock()
    parts = (
        StrategyParts(strategy=strategy, batch_features=callback)
        if batch
        else StrategyParts(strategy=strategy, features=callback)
    )
    factories = {"vendor_plugin": MagicMock()}
    overrides = {"BTCUSDT": MagicMock()}
    built_from: list[RunConfig] = []
    trader = MagicMock()

    def build(run_config: RunConfig) -> StrategyParts:
        built_from.append(run_config)
        return parts

    def data_adapter_overrides(run_config: RunConfig) -> dict[str, object]:
        built_from.append(run_config)
        return overrides

    with (
        patch("librae.orchestration.cli.build_run", return_value=(config, options)),
        patch("librae.orchestration.live.build_live_trader", return_value=trader) as factory,
    ):
        run_strategy(
            "probe",
            "run.py",
            StrategySpec(
                build=build,
                adapter_factories=factories,
                data_adapter_overrides=data_adapter_overrides,
            ),
        )

    factory.assert_called_once_with(
        strategy,
        None if batch else callback,
        config=config,
        batch_feature_fn=callback if batch else None,
        database_enabled=False,
        telegram_config={"chat_id": "1"},
        notify=False,
        runtime_revision=None,
        adapter_factories=factories,
        data_adapter_overrides=overrides,
    )
    assert built_from == [config, config]
    trader.run.assert_called_once_with()


def test_a_backtest_needs_its_window() -> None:
    history = _History()

    with pytest.raises(ValueError, match="a backtest needs its window"):
        _run(_spec(history), _config(start=None, end=None), RunOptions(database_enabled=False))

    assert history.calls == []


def test_a_backtest_already_saved_under_its_key_is_not_run_again() -> None:
    history = _History()
    build = MagicMock()
    options = RunOptions(backtest_revision=_REVISION)

    lookup, save = _run(
        StrategySpec(build=build, history=history), _config(), options, existing_run="run-0"
    )

    lookup.assert_called_once()
    build.assert_not_called()
    assert history.calls == []
    save.assert_not_called()


def test_force_runs_without_looking_up_the_cache() -> None:
    options = RunOptions(backtest_revision=_REVISION, replace_existing=True)

    lookup, save = _run(_spec(_History()), _config(), options, existing_run="run-0")

    lookup.assert_not_called()
    assert save.call_args.kwargs["replace_existing"] is True


def test_a_backtest_reads_its_window_with_warmup_and_saves_it() -> None:
    history = _History()
    strategy = _EnterOnSignal()
    features = _RecordingFeatures()
    config = _config()

    _, save = _run(
        _spec(history, strategy=strategy, features=features),
        config,
        RunOptions(backtest_revision=_REVISION),
    )

    start = datetime(2024, 1, 2, tzinfo=UTC)
    end = datetime(2024, 1, 3, 23, 59, 59, 999999, tzinfo=UTC)
    assert history.calls == [("BTCUSDT", "H1", start, end, 5, "extended")]
    # Decided on every bar from start through the date-only end, not the bar after it.
    assert strategy.calls == list(pd.date_range(start, "2024-01-03T23:00Z", freq="h"))
    # Each bar's features came from the window sim reads.
    assert len(features.window_lengths) == len(strategy.calls)
    assert set(features.window_lengths) == {5}

    output, stored, saved_config = save.call_args.args
    assert saved_config is config
    assert save.call_args.kwargs == {
        "replace_existing": False,
        "backtest_revision": _REVISION,
        "store_bars": True,
        "data_gaps": None,
    }
    stored_ts = stored.index.get_level_values("datetime")
    assert stored_ts.min() == pd.Timestamp(start)
    assert stored_ts.max() == pd.Timestamp("2024-01-03T23:00Z")
    assert output.run_metadata.ended_at == pd.Timestamp("2024-01-03T23:00Z")
    signal_rows = stored["entry_signal"].fillna(0) != 0
    assert signal_rows.any()
    assert (
        stored.loc[signal_rows, "entry_signal"]
        .index.isin(
            pd.MultiIndex.from_arrays(
                [["BTCUSDT"] * len(strategy.calls), pd.DatetimeIndex(strategy.calls)]
            )
        )
        .all()
    )


def test_a_backtest_without_a_database_prints_and_saves_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, save = _run(_spec(_History()), _config(), RunOptions(database_enabled=False))

    save.assert_not_called()
    assert "trades=" in capsys.readouterr().out


def test_an_auxiliary_subscription_is_read_from_the_same_history() -> None:
    history = _History()
    config = _config(
        auxiliary_subscriptions=(AuxiliarySubscription(symbol="BTCUSDT", timeframe="D1"),),
        execution=ExecutionPolicy(warmup_periods=3),
    )

    _run(_spec(history), config, RunOptions(database_enabled=False))

    assert [(symbol, timeframe) for symbol, timeframe, *_ in history.calls] == [
        ("BTCUSDT", "H1"),
        ("BTCUSDT", "D1"),
    ]


def test_a_perpetual_without_funding_is_refused_before_it_trades_or_saves() -> None:
    """Holding a perpetual for free is a data gap, not a result to save."""
    strategy = _EnterOnSignal()
    config = _config(
        symbols=["XPERP"],
        data_source="test",
        instrument_overrides={
            "XPERP": {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "calendar_id": "24/7",
                "data_adapter": "test",
                "margin": dict(FULL_MARGIN_DECLARATION),
            }
        },
        cost_overrides={"multiplier": 1.0},
    )
    options = RunOptions(backtest_revision=_REVISION)

    with (
        patch("librae.orchestration.cli.build_run", return_value=(config, options)),
        patch("librae.orchestration.cli.check_existing_run", return_value=None),
        patch("librae.db.timescale_writer.save_strategy_results") as save,
        pytest.raises(ValueError, match="perpetual with no funding_rate observations"),
    ):
        run_strategy("probe", "run.py", _spec(_History(), strategy=strategy))

    assert strategy.calls == []
    save.assert_not_called()


def test_the_sessions_a_history_found_without_bars_are_saved_with_the_run() -> None:
    """Only those in the run's window count: the warmup before ``start`` is not the run."""

    def gappy(*args: object, **kwargs: object) -> pd.DataFrame:
        bars = _History()(*args, **kwargs)
        bars.attrs["data_gaps"] = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
        return bars

    _, save = _run(_spec(gappy), _config(), RunOptions(backtest_revision=_REVISION))

    assert save.call_args.kwargs["data_gaps"] == [
        {"symbol": "BTCUSDT", "date": "2024-01-02"},
        {"symbol": "BTCUSDT", "date": "2024-01-03"},
    ]


def test_a_history_that_reports_no_gaps_saves_none() -> None:
    _, save = _run(_spec(_History()), _config(), RunOptions(backtest_revision=_REVISION))

    assert save.call_args.kwargs["data_gaps"] is None


def test_a_history_that_reports_an_empty_list_saves_an_empty_list() -> None:
    def checked(*args: object, **kwargs: object) -> pd.DataFrame:
        bars = _History()(*args, **kwargs)
        bars.attrs["data_gaps"] = []
        return bars

    _, save = _run(_spec(checked), _config(), RunOptions(backtest_revision=_REVISION))

    assert save.call_args.kwargs["data_gaps"] == []


def test_gap_dates_are_kept_by_the_calendars_local_date_not_the_utc_one() -> None:
    from librae.orchestration.cli import _days_within

    days = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
    start = datetime(2024, 1, 1, 20, tzinfo=UTC)  # 04:00 on 2 January in Taipei
    end = datetime(2024, 1, 3, 10, tzinfo=UTC)

    assert _days_within(days, start, end, "XTAIFEX") == ["2024-01-02", "2024-01-03"]
    assert _days_within(days, start, end, None) == ["2024-01-01", "2024-01-02", "2024-01-03"]


def test_a_perpetual_with_funding_runs() -> None:
    """The refusal is about missing funding, not about perpetuals."""
    config = _config(
        symbols=["XPERP"],
        data_source="test",
        instrument_overrides={
            "XPERP": {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "calendar_id": "24/7",
                "data_adapter": "test",
                "margin": dict(FULL_MARGIN_DECLARATION),
            }
        },
        cost_overrides={"multiplier": 1.0},
    )

    def funded(*args: object, **kwargs: object) -> pd.DataFrame:
        bars = _History()(*args, **kwargs)
        settlements = pd.DataFrame({"ts": bars["ts"].iloc[::8], "funding_rate": 0.0001})
        return attach_funding_rate(bars, settlements, timeframe="H1")

    _, save = _run(
        StrategySpec(
            build=lambda config: StrategyParts(
                strategy=_EnterOnSignal(), features=_RecordingFeatures()
            ),
            history=funded,
        ),
        config,
        RunOptions(backtest_revision=_REVISION),
    )

    output = save.call_args.args[0]
    assert output.financing_cash_flows


def _ema_signal(bars: pd.DataFrame) -> pd.DataFrame:
    """A feature with unbounded memory, so its value depends on the window."""
    out = bars.copy()
    out["entry_signal"] = (out["close"] > out["close"].ewm(span=10).mean()).astype(float)
    return out


def test_a_backtest_reads_each_feature_from_the_window_sim_reads() -> None:
    history = _History()
    strategy = _EnterOnSignal()
    _, save = _run(
        StrategySpec(
            build=lambda config: StrategyParts(strategy=strategy, features=_ema_signal),
            history=history,
        ),
        _config(),
        RunOptions(backtest_revision=_REVISION),
    )

    _, _, start, end, history_periods, _ = history.calls[0]
    bars = history("BTCUSDT", "H1", start, end, history_periods=history_periods, session_mode="x")
    bars = bars.set_index("ts")
    windowed = {
        ts: _ema_signal(bars.loc[:ts].iloc[-5:])["entry_signal"].iloc[-1] for ts in strategy.calls
    }
    whole = _ema_signal(bars)["entry_signal"]
    stored = save.call_args.args[1].xs("BTCUSDT", level="symbol")["entry_signal"].fillna(0.0)

    assert {ts: stored.loc[ts] for ts in strategy.calls} == windowed
    assert windowed != {ts: whole.loc[ts] for ts in strategy.calls}


def test_a_backtest_runs_a_batch_feature_callback_on_the_same_window() -> None:
    windows: list[int] = []

    def batch_features(batch):
        out = {}
        for subscription in batch.active_primary_subscriptions:
            window = batch.market_data.history(subscription)
            windows.append(len(window))
            out[subscription] = _ema_signal(window)
        return out

    strategy = _EnterOnSignal()
    _, save = _run(
        StrategySpec(
            build=lambda config: StrategyParts(strategy=strategy, batch_features=batch_features),
            history=_History(),
        ),
        _config(),
        RunOptions(backtest_revision=_REVISION),
    )

    assert strategy.calls
    assert set(windows) == {5}
    assert (save.call_args.args[1]["entry_signal"].fillna(0) != 0).any()


def test_bars_of_a_symbol_not_yet_ready_are_saved_as_given() -> None:
    """Bars with no signal row keep their OHLCV; only signal columns are added."""

    class _ListedLater(_History):
        def __call__(self, symbol, timeframe, start, end, **kwargs):  # type: ignore[override]
            bars = super().__call__(symbol, timeframe, start, end, **kwargs)
            return bars.iloc[10:] if symbol == "LATE" else bars

    history = _ListedLater()
    config = _config(
        symbols=["BTCUSDT", "LATE"],
        instrument_overrides={
            "LATE": {
                "market": "crypto",
                "data_source": "binance_spot",
                "instrument_type": "spot",
                "data_adapter": "crypto",
                "currency": "USDT",
                "calendar_id": "24/7",
            }
        },
        symbol_cost_overrides={"LATE": {"multiplier": 1.0}},
    )
    strategy = _EnterOnSignal()

    _, save = _run(
        _spec(history, strategy=strategy), config, RunOptions(backtest_revision=_REVISION)
    )

    stored = save.call_args.args[1]
    start = pd.Timestamp("2024-01-02T00:00Z")
    assert min(strategy.calls) > start  # LATE was not ready at start
    for symbol in ("BTCUSDT", "LATE"):
        given = history(
            symbol, "H1", start, history.calls[0][3], history_periods=5, session_mode="x"
        ).set_index("ts")
        given = given[(given.index >= start) & (given.index <= history.calls[0][3])]
        saved = stored.xs(symbol, level="symbol")
        pd.testing.assert_frame_equal(
            saved[["open", "high", "low", "close", "volume"]],
            given[["open", "high", "low", "close", "volume"]],
            check_names=False,
            check_freq=False,
        )


def test_an_end_with_a_time_is_the_last_bar_start() -> None:
    history = _History()
    strategy = _EnterOnSignal()

    _run(
        _spec(history, strategy=strategy),
        _config(end="2024-01-02T13:00:00+08:00"),
        RunOptions(database_enabled=False),
    )

    assert history.calls[0][3] == datetime(2024, 1, 2, 5, tzinfo=UTC)
    assert max(strategy.calls) == pd.Timestamp("2024-01-02T05:00Z")


def test_a_start_after_the_end_is_refused_before_any_fetch() -> None:
    history = _History()

    with pytest.raises(ValueError, match="is after its end"):
        _run(
            _spec(history),
            _config(start="2024-01-05", end="2024-01-03"),
            RunOptions(database_enabled=False),
        )

    assert history.calls == []


@pytest.mark.parametrize(
    "returned,message",
    [
        (lambda bars, start: bars[bars["ts"] < start], "has no bar from 2024-01-02"),
        (lambda bars, start: bars.iloc[:0], "has no bar up to"),
        (lambda bars, start: bars.iloc[:0].astype({"ts": object}), "has no bar up to"),
        (lambda bars, start: bars.assign(ts=bars["ts"].where(bars.index != 3)), "NaT"),
    ],
    ids=["only-warmup", "empty", "empty-untyped", "nat"],
)
def test_history_without_a_usable_bar_in_the_window_is_refused(returned, message) -> None:
    def history(symbol, timeframe, start, end, **kwargs) -> pd.DataFrame:
        return returned(_History()(symbol, timeframe, start, end, **kwargs), pd.Timestamp(start))

    with pytest.raises(ValueError, match=message):
        _run(
            StrategySpec(
                build=lambda config: StrategyParts(
                    strategy=_EnterOnSignal(), features=_RecordingFeatures()
                ),
                history=history,
            ),
            _config(),
            RunOptions(database_enabled=False),
        )


def test_a_saved_backtest_without_a_revision_runs_without_a_cache_lookup() -> None:
    lookup, save = _run(_spec(_History()), _config(), RunOptions(database_enabled=True))

    lookup.assert_not_called()
    assert save.call_args.kwargs["backtest_revision"] is None
