from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from librae.core.run_config import (
    AccountConfig,
    AuxiliarySubscription,
    ExecutionPolicy,
    RiskPolicy,
    RunConfig,
    RuntimePolicy,
    strategy_version,
    version_settings,
)


def _config(**overrides: object) -> RunConfig:
    values: dict[str, object] = {
        "strategy_name": "test",
        "symbols": ["AAA", "BBB"],
        "timeframe": "H1",
        "market": "crypto",
        "data_source": "test",
        "account": AccountConfig(currency="USD", initial_cash=10_000.0),
        "mode": "backtest",
        "params": {"window": 20, "nested": {"enabled": True}},
    }
    values.update(overrides)
    return RunConfig(**values)


def test_config_detaches_and_freezes_nested_inputs() -> None:
    symbols = ["AAA", "BBB"]
    windows = [5, 20]
    params = {"window": 20, "windows": windows, "nested": {"enabled": True}}
    cfg = _config(symbols=symbols, params=params)
    original_hash = cfg.config_hash

    symbols.reverse()
    windows.append(60)
    params["window"] = 99
    params["nested"]["enabled"] = False

    assert cfg.symbols == ("AAA", "BBB")
    assert cfg.params == {
        "window": 20,
        "windows": (5, 20),
        "nested": {"enabled": True},
    }
    assert cfg.config_hash == original_hash
    with pytest.raises(TypeError, match="immutable"):
        cfg.params["window"] = 10
    with pytest.raises(TypeError, match="immutable"):
        cfg.params["nested"]["enabled"] = False


def test_equal_json_like_content_has_the_same_hash() -> None:
    first = _config(params={"b": [1, 2], "a": {"rate": 0.1}})
    reordered = _config(params={"a": {"rate": 0.1}, "b": (1, 2)})

    assert first.config_hash == reordered.config_hash


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (True, 1),
        (1, 1.0),
        (1.0, "0x1.0000000000000p+0"),
        (None, "null"),
    ],
)
def test_config_hash_preserves_scalar_type_distinctions(left: object, right: object) -> None:
    assert (
        _config(params={"value": left}).config_hash != _config(params={"value": right}).config_hash
    )


@pytest.mark.parametrize(
    "value",
    [
        np.array([1.0]),
        {1, 2},
        bytearray(b"mutable"),
        object(),
    ],
)
def test_config_rejects_non_canonical_mapping_values(value: object) -> None:
    with pytest.raises(TypeError, match="unsupported"):
        _config(params={"value": value})


def test_config_rejects_non_string_mapping_keys_and_non_finite_floats() -> None:
    with pytest.raises(TypeError, match="mapping keys must be strings"):
        _config(params={1: "value"})
    with pytest.raises(ValueError, match="finite"):
        _config(params={"value": float("nan")})


def test_config_rejects_non_mapping_top_level_values() -> None:
    with pytest.raises(TypeError, match="params must be a dictionary"):
        _config(params=[("window", 20)])


def test_config_hash_is_stable_across_processes() -> None:
    config = _config(params={"z": [1, 0.5, None], "a": {"enabled": True}})
    script = """
from librae.core.run_config import AccountConfig, RunConfig

config = RunConfig(
    strategy_name="test",
    symbols=["AAA", "BBB"],
    timeframe="H1",
    market="crypto",
    data_source="test",
    account=AccountConfig(currency="USD", initial_cash=10_000.0),
    mode="backtest",
    params={"a": {"enabled": True}, "z": [1, 0.5, None]},
)
print(config.config_hash)
"""
    environment = {**os.environ, "PYTHONHASHSEED": "random"}

    child_hash = subprocess.check_output(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        text=True,
    ).strip()

    assert child_hash == config.config_hash


def test_config_hash_preserves_primary_symbol_order_and_mode() -> None:
    backtest = _config()
    reordered = _config(symbols=["BBB", "AAA"])
    simulation = _config(mode="sim")

    assert backtest.config_hash != reordered.config_hash
    assert backtest.config_hash != simulation.config_hash


def test_market_data_session_mode_is_validated_and_part_of_cache_identity() -> None:
    extended = _config(session_mode="extended")
    regular = _config(session_mode="regular")

    assert extended.session_mode == "extended"
    # Extended was the implicit pre-contract behavior; preserve its durable
    # cache/checkpoint identity across upgrades.
    assert extended.config_hash == "19d994051956369c94ca5d21bf71a8f0"
    assert extended.config_hash != regular.config_hash
    with pytest.raises(ValueError, match="session_mode"):
        _config(session_mode="premarket")


def test_run_config_normalizes_and_validates_timeframe() -> None:
    canonical = _config(timeframe="H6")
    ccxt = _config(timeframe="6h")

    assert canonical.timeframe == "H6"
    assert ccxt.timeframe == "H6"
    assert canonical.config_hash == ccxt.config_hash
    for timeframe in ("M0", "H0", "0m", "0h"):
        with pytest.raises(ValueError, match="positive integer"):
            _config(timeframe=timeframe)


def test_run_requires_account_config() -> None:
    with pytest.raises(TypeError, match="AccountConfig"):
        _config(account={"currency": "USD", "initial_cash": 10_000.0})


def test_runtime_operational_settings_are_validated_but_do_not_change_config_hash() -> None:
    default = _config()
    tuned = _config(
        runtime=RuntimePolicy(
            reconciliation_interval_seconds=30,
            market_data_workers=4,
        )
    )

    assert tuned.runtime.reconciliation_interval_seconds == 30
    assert tuned.runtime.market_data_workers == 4
    assert tuned.config_hash == default.config_hash
    for field in ("reconciliation_interval_seconds", "market_data_workers"):
        with pytest.raises(ValueError, match=field):
            RuntimePolicy(**{field: 0})
        with pytest.raises(ValueError, match=field):
            RuntimePolicy(**{field: True})


def test_description_is_kept_but_does_not_change_config_hash() -> None:
    described = _config(description="Mean reversion on the spread.\nExits at zero.")

    assert described.description == "Mean reversion on the spread.\nExits at zero."
    assert _config().description is None
    assert described.config_hash == _config().config_hash
    with pytest.raises(TypeError, match="description"):
        _config(description={"summary": "nested"})


def test_display_timeframe_is_a_whole_multiple_of_the_timeframe_left_out_of_config_hash() -> None:
    shown = _config(timeframe="M5", display_timeframe="1h")

    assert shown.display_timeframe == "H1"
    assert _config().display_timeframe is None
    assert shown.config_hash == _config(timeframe="M5").config_hash
    assert _config(timeframe="M5", display_timeframe="M5").display_timeframe == "M5"
    for display, reason in (
        ("M1", "whole multiple"),
        ("M7", "whole multiple"),
        ("MN1", "minutes, hours, days or weeks"),
        ("", "non-empty"),
    ):
        with pytest.raises(ValueError, match=reason):
            _config(timeframe="M5", display_timeframe=display)
    with pytest.raises(ValueError):
        _config(display_timeframe="sometimes")


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_sim_and_live_run_on_bars_of_a_month_or_shorter(mode) -> None:
    live = {"broker": "binance"} if mode == "live" else {}
    assert _config(mode=mode, timeframe="MN1", **live).timeframe == "MN1"
    for timeframe in ("MN2", "W5", "D31"):
        with pytest.raises(ValueError, match="longer than one month"):
            _config(mode=mode, timeframe=timeframe, **live)
    assert _config(timeframe="MN3").timeframe == "MN3"


def test_execution_policy_is_validated_and_part_of_config_hash() -> None:
    unlimited = _config(execution=ExecutionPolicy(max_bar_volume_participation_rate=None))
    capped = _config(execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1))
    adv_capped = _config(
        timeframe="D1",
        execution=ExecutionPolicy(
            adv_lookback_sessions=20,
            max_adv_participation_rate=0.01,
        ),
    )
    timed_live_order = _config(
        execution=ExecutionPolicy(live_order_timeout_seconds=120),
    )
    delayed_rebalance = _config(
        execution=ExecutionPolicy(max_rebalance_delay_bars=2),
    )
    sliced_rebalance = _config(
        execution=ExecutionPolicy(
            max_rebalance_delay_bars=2,
            rebalance_residual_policy="defer_symbols",
        ),
    )
    short_warmup = _config(execution=ExecutionPolicy(warmup_periods=10))

    assert unlimited.config_hash != capped.config_hash
    assert capped.config_hash != adv_capped.config_hash
    assert capped.config_hash != timed_live_order.config_hash
    assert capped.config_hash != delayed_rebalance.config_hash
    assert delayed_rebalance.config_hash != sliced_rebalance.config_hash
    assert capped.config_hash != short_warmup.config_hash
    with pytest.raises(ValueError, match="must be in"):
        ExecutionPolicy(max_bar_volume_participation_rate=1.1)
    with pytest.raises(ValueError, match="positive integer"):
        ExecutionPolicy(adv_lookback_sessions=0, max_adv_participation_rate=0.01)
    with pytest.raises(ValueError, match="configured together"):
        ExecutionPolicy(adv_lookback_sessions=20)
    with pytest.raises(ValueError, match="live_order_timeout_seconds"):
        ExecutionPolicy(live_order_timeout_seconds=0)
    with pytest.raises(ValueError, match="live_order_timeout_seconds"):
        ExecutionPolicy(live_order_timeout_seconds=True)
    with pytest.raises(ValueError, match="max_rebalance_delay_bars"):
        ExecutionPolicy(max_rebalance_delay_bars=-1)
    with pytest.raises(ValueError, match="max_rebalance_delay_bars"):
        ExecutionPolicy(max_rebalance_delay_bars=True)
    with pytest.raises(ValueError, match="rebalance_residual_policy"):
        ExecutionPolicy(rebalance_residual_policy="retry")
    with pytest.raises(ValueError, match="requires positive"):
        ExecutionPolicy(rebalance_residual_policy="defer_all")
    with pytest.raises(ValueError, match="warmup_periods"):
        ExecutionPolicy(warmup_periods=0)
    with pytest.raises(ValueError, match="warmup_periods"):
        ExecutionPolicy(warmup_periods=True)
    intraday_adv = _config(
        execution=ExecutionPolicy(
            adv_lookback_sessions=20,
            max_adv_participation_rate=0.01,
        )
    )
    assert intraday_adv.execution.adv_lookback_sessions == 20
    with pytest.raises(TypeError, match="ExecutionPolicy"):
        _config(execution={"max_bar_volume_participation_rate": 0.1})


def test_execution_policy_preserves_existing_positional_argument_order() -> None:
    policy = ExecutionPolicy(0.2, 10, 0.03, 4, 90, 1_440)

    assert policy.max_bar_volume_participation_rate == 0.2
    assert policy.adv_lookback_sessions == 10
    assert policy.max_adv_participation_rate == 0.03
    assert policy.max_rebalance_delay_bars == 4
    assert policy.live_order_timeout_seconds == 90
    assert policy.warmup_periods == 1_440
    assert policy.rebalance_residual_policy == "discard"


def test_risk_policy_is_validated_and_part_of_config_hash() -> None:
    disabled = _config()
    limited = _config(risk=RiskPolicy(max_drawdown_rate=0.2))

    assert disabled.config_hash != limited.config_hash
    with pytest.raises(ValueError, match="max_position_weight"):
        RiskPolicy(max_position_weight=0)
    with pytest.raises(ValueError, match="max_limit_price_deviation_rate"):
        RiskPolicy(max_limit_price_deviation_rate=1.01)
    with pytest.raises(TypeError, match="RiskPolicy"):
        _config(risk={"max_drawdown_rate": 0.2})


@pytest.mark.parametrize("residual_policy", ["discard", "defer_symbols"])
def test_rebalance_delay_is_not_supported_by_sim(residual_policy: str) -> None:
    with pytest.raises(ValueError, match="only when mode='backtest'"):
        _config(
            mode="sim",
            execution=ExecutionPolicy(
                max_rebalance_delay_bars=1,
                rebalance_residual_policy=residual_policy,
            ),
        )


def test_live_accepts_bounded_target_delay_but_not_backtest_slicing_policy() -> None:
    config = _config(
        mode="live",
        execution=ExecutionPolicy(max_rebalance_delay_bars=1),
    )

    assert config.execution.max_rebalance_delay_bars == 1
    with pytest.raises(ValueError, match="rebalance_residual_policy"):
        _config(
            mode="live",
            execution=ExecutionPolicy(
                max_rebalance_delay_bars=1,
                rebalance_residual_policy="defer_symbols",
            ),
        )


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"symbols": "AAA"}, "symbols"),
        ({"symbols": ["AAA", 1]}, "symbols"),
        ({"strategy_name": 1}, "strategy_name"),
        ({"broker": ""}, "broker"),
        ({"calendar_id": ""}, "calendar_id"),
        ({"account": True}, "account"),
    ],
)
def test_run_config_rejects_ambiguous_scalar_types(override, message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        _config(**override)


@pytest.mark.parametrize("initial_cash", [0.0, -1.0, float("nan")])
def test_initial_cash_must_be_positive_and_finite(initial_cash: float) -> None:
    with pytest.raises(ValueError, match="initial_cash"):
        AccountConfig(currency="USD", initial_cash=initial_cash)


@pytest.mark.parametrize(
    "name", ["warmup_periods", "max_drawdown_rate", "poll_seconds", "timeframe", "description"]
)
def test_a_run_setting_under_params_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match=f"params \\['{name}'\\] name run settings"):
        _config(params={name: 1})


def _versioned(**overrides: object) -> RunConfig:
    values: dict[str, object] = {
        "instrument_overrides": {"AAA": {"instrument_type": "contract_perpetual"}},
        "execution": ExecutionPolicy(warmup_periods=50),
        "risk": RiskPolicy(max_drawdown_rate=0.3),
    }
    values.update(overrides)
    return _config(**values)


@pytest.mark.parametrize(
    "environment",
    [
        {"mode": "sim"},
        {"mode": "live", "broker": "binance"},
        {"start": "2025-01-01", "end": "2025-06-30"},
        {"data_source": "other"},
        {"account": AccountConfig(currency="USDT", initial_cash=1_000.0, account_id="sub")},
        {"execution": ExecutionPolicy(warmup_periods=50, live_order_timeout_seconds=30)},
        {
            "instrument_overrides": {
                "AAA": {
                    "instrument_type": "contract_perpetual",
                    "broker": "binance",
                    "data_source": "test",
                    "data_adapter": "crypto",
                },
                "BBB": {"broker": "binance"},
            }
        },
    ],
)
def test_a_strategy_version_ignores_the_runs_environment(environment) -> None:
    base = _versioned()
    other = _versioned(**environment)

    assert other.config_hash != base.config_hash
    assert version_settings(other) == version_settings(base)
    assert strategy_version(other, "image-a") == strategy_version(base, "image-a")


@pytest.mark.parametrize(
    "setting",
    [
        {"params": {"window": 21, "nested": {"enabled": True}}},
        {"symbols": ["AAA"], "instrument_overrides": {"AAA": {"instrument_type": "spot"}}},
        {"timeframe": "H4"},
        {"execution": ExecutionPolicy(warmup_periods=60)},
        {"risk": RiskPolicy(max_drawdown_rate=0.2)},
        {"instrument_overrides": {"AAA": {"instrument_type": "spot"}}},
        {"session_mode": "regular", "calendar_id": "XNYS"},
    ],
)
def test_a_strategy_version_follows_the_strategys_settings(setting) -> None:
    assert strategy_version(_versioned(**setting), "image-a") != strategy_version(
        _versioned(), "image-a"
    )


def test_a_strategy_version_follows_the_code_revision() -> None:
    config = _versioned()

    assert strategy_version(config, "image-a") != strategy_version(config, "image-b")
    assert strategy_version(config, " image-a ") == strategy_version(config, "image-a")
    assert len(strategy_version(config, "image-a") or "") == 32


def test_a_run_without_a_code_revision_is_unversioned() -> None:
    assert strategy_version(_versioned(), None) is None
    with pytest.raises(ValueError, match="code_revision"):
        strategy_version(_versioned(), "  ")


def test_version_settings_are_the_strategys_settings_as_json() -> None:
    settings = version_settings(
        _versioned(
            mode="live",
            broker="binance",
            instrument_overrides={
                "AAA": {"instrument_type": "contract_perpetual", "broker": "binance"},
                "BBB": {"data_source": "test"},
            },
        )
    )

    assert json.loads(json.dumps(settings)) == settings
    assert not {"mode", "start", "end", "data_source", "broker", "account"} & set(settings)
    assert settings["instrument_overrides"] == {"AAA": {"instrument_type": "contract_perpetual"}}
    assert "live_order_timeout_seconds" not in settings["execution"]
    assert settings["execution"]["warmup_periods"] == 50
    assert settings["params"] == {"window": 20, "nested": {"enabled": True}}
    assert settings["symbols"] == ["AAA", "BBB"]
    assert settings["market"] == "crypto"


def test_config_hash_is_unchanged_by_the_strategy_version() -> None:
    """config_hash keys backtest caches and sim and live checkpoints."""
    config = RunConfig(
        strategy_name="probe",
        symbols=["BTC/USDT:USDT", "ETH/USDT:USDT"],
        timeframe="H1",
        market="crypto",
        data_source="binance",
        account=AccountConfig(currency="USDT", initial_cash=5000.0),
        mode="live",
        broker="binance",
        start="2026-01-01",
        params={"window": 20, "rate": 0.25, "names": ["a", "b"]},
        cost_overrides={"commission_rate": 0.0004},
        instrument_overrides={
            "BTC/USDT:USDT": {
                "instrument_type": "contract_perpetual",
                "venue_symbol": "BTCUSDT",
                "broker": "binance",
            }
        },
        optional_symbols=("ETH/USDT:USDT",),
        auxiliary_subscriptions=(AuxiliarySubscription(symbol="BTC/USDT:USDT", timeframe="D1"),),
        execution=ExecutionPolicy(live_order_timeout_seconds=30),
        risk=RiskPolicy(max_drawdown_rate=0.3),
    )

    assert config.config_hash == "2f38f1578ebd08fe8364962763fe9cbb"
