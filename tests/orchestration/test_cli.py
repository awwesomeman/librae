"""Tests for CLI config merge logic (parse_with_config)."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
import pytest
from librae.core.run_config import AccountConfig, RunConfig
from librae.orchestration.cli import (
    RunOptions,
    _resolve_market_and_data_source,
    base_parser,
    build_run,
    check_existing_run,
    log_run_summary,
    parse_with_config,
    reset_realtime_state,
    run_dispatch,
    run_realtime_generic,
    setup_logging,
    with_dedup_check,
)


@pytest.fixture()
def _clear_argv(monkeypatch):
    """Strip pytest args so argparse sees a clean argv."""
    monkeypatch.setattr(sys, "argv", ["test"])


@pytest.fixture()
def config_yaml(tmp_path):
    """Write a temporary config YAML and return its path."""

    def _write(content: str) -> Path:
        p = tmp_path / "config.yaml"
        p.write_text(textwrap.dedent(content))
        return p

    return _write


@pytest.mark.usefixtures("_clear_argv")
class TestParseWithConfig:
    """parse_with_config: YAML defaults + CLI overrides + structured keys."""

    def test_no_config_uses_argparse_defaults(self):
        p = base_parser("test")
        ns = parse_with_config(p, config_path=None)
        assert ns.mode == "backtest"
        assert ns.poll_seconds is None  # no implicit default — must be set for sim/live
        assert ns.reconciliation_interval_seconds is None
        assert ns.market_data_workers is None

    def test_yaml_scalars_become_argparse_defaults(self, config_yaml):
        cfg = config_yaml("""\
            mode: sim
            poll-seconds: 30
            reconciliation-interval-seconds: 60
            market-data-workers: 2
        """)
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.mode == "sim"
        assert ns.poll_seconds == 30
        assert ns.reconciliation_interval_seconds == 60
        assert ns.market_data_workers == 2

    def test_cli_overrides_yaml(self, config_yaml, monkeypatch):
        cfg = config_yaml("""\
            mode: sim
            poll-seconds: 30
        """)
        monkeypatch.setattr(sys, "argv", ["test", "--mode", "live"])
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.mode == "live"  # CLI wins
        assert ns.poll_seconds == 30  # YAML default kept

    def test_structured_keys_attached_as_dict(self, config_yaml):
        cfg = config_yaml("""\
            mode: sim
            telegram:
              enabled: true
              notifications:
                signal: false
        """)
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.mode == "sim"
        assert isinstance(ns.telegram, dict)
        assert ns.telegram["enabled"] is True
        assert ns.telegram["notifications"]["signal"] is False

    def test_structured_keys_not_in_argparse(self, config_yaml):
        """Dict-valued YAML keys should not leak into argparse defaults."""
        cfg = config_yaml("""\
            telegram:
              enabled: true
        """)
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        # telegram is a setattr, not an argparse-registered arg
        assert ns.telegram == {"enabled": True}

    def test_missing_config_file_warns(self, tmp_path, caplog):
        p = base_parser("test")
        ns = parse_with_config(p, config_path=tmp_path / "nonexistent.yaml")
        assert ns.mode == "backtest"  # falls back to argparse default
        assert "Config file not found" in caplog.text

    def test_cli_config_flag_overrides_config_path(self, config_yaml, monkeypatch):
        """--config on CLI takes precedence over config_path argument."""
        default_cfg = config_yaml("""\
            mode: sim
        """)
        override = default_cfg.parent / "override.yaml"
        override.write_text("mode: live\n")

        monkeypatch.setattr(sys, "argv", ["test", "--config", str(override)])
        p = base_parser("test")
        ns = parse_with_config(p, config_path=default_cfg)
        assert ns.mode == "live"

    def test_multiple_structured_keys(self, config_yaml):
        cfg = config_yaml("""\
            strategy:
              name: test_strat
              timeframe: M5
            telegram:
              enabled: false
        """)
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.strategy == {"name": "test_strat", "timeframe": "M5"}
        assert ns.telegram == {"enabled": False}

    def test_empty_yaml(self, config_yaml):
        cfg = config_yaml("")
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.mode == "backtest"

    def test_hyphen_keys_converted_to_underscore(self, config_yaml):
        cfg = config_yaml("""\
            poll-seconds: 45
        """)
        p = base_parser("test")
        ns = parse_with_config(p, config_path=cfg)
        assert ns.poll_seconds == 45


class TestResolveMarketAndDataSource:
    """Regression tests: an unregistered symbol universe (e.g. a
    stock-picking strategy over tickers not in librae/config/symbols.py)
    must not silently fall back to market='crypto'/data_source='binance_spot'
    when config.yaml doesn't set them — the run would still complete, just
    with crypto's cost/margin assumptions silently applied to equities."""

    def test_registered_symbol_infers_market(self):
        market, data_source = _resolve_market_and_data_source(["MU"], None, None)
        assert (market, data_source) == ("us_equity", "ibkr")

    def test_unregistered_symbols_without_explicit_market_raises(self):
        with pytest.raises(ValueError, match="cannot be resolved"):
            _resolve_market_and_data_source(["AAPL", "MSFT"], None, None)

    def test_unregistered_symbols_with_explicit_market_is_used(self):
        market, data_source = _resolve_market_and_data_source(["AAPL", "MSFT"], "us_equity", "ibkr")
        assert (market, data_source) == ("us_equity", "ibkr")

    def test_mixed_registered_and_unregistered_requires_explicit_route(self):
        with pytest.raises(ValueError, match="AAPL"):
            _resolve_market_and_data_source(["MU", "AAPL"], None, None)

    def test_mixed_registered_symbols_resolve_to_multi(self):
        market, data_source = _resolve_market_and_data_source(["MU", "BTCUSDT"], None, None)
        assert (market, data_source) == ("multi", "multi")

    def test_per_symbol_route_resolves_mixed_unregistered_symbols(self):
        routes = {
            "AAPL": {"market": "us_equity", "data_source": "ibkr"},
            "BTC-USD": {"market": "crypto", "data_source": "binance_spot"},
        }
        market, data_source = _resolve_market_and_data_source(
            ["AAPL", "BTC-USD"], None, None, routes
        )
        assert (market, data_source) == ("multi", "multi")


@pytest.mark.usefixtures("_clear_argv")
class TestBuildRun:
    def test_dry_run_options_cannot_enable_database(self):
        with pytest.raises(ValueError, match="database_enabled=False"):
            RunOptions(database_enabled=True, dry_run=True)

    def test_backtest_revision_is_normalized_from_yaml(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                backtest-revision: " strategy-a:data-2026-07-30 "
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )

        _, options = build_run("test_strat", str(tmp_path / "run.py"))

        assert options.backtest_revision == "strategy-a:data-2026-07-30"

    def test_runtime_revision_is_normalized_from_yaml(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                runtime-revision: " image-a "
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )

        _, options = build_run("test_strat", str(tmp_path / "run.py"))

        assert options.runtime_revision == "image-a"

    def test_empty_backtest_revision_is_rejected(self):
        with pytest.raises(ValueError, match="backtest_revision"):
            RunOptions(backtest_revision="  ")

    def test_empty_runtime_revision_is_rejected(self):
        with pytest.raises(ValueError, match="runtime_revision"):
            RunOptions(runtime_revision="  ")

    def test_live_requires_runtime_revision(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["test", "--mode", "live", "--poll-seconds", "60"],
        )

        with pytest.raises(ValueError, match="--runtime-revision is required"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_live_rejects_misleading_dry_run(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "test",
                "--mode",
                "live",
                "--poll-seconds",
                "60",
                "--runtime-revision",
                "revision-a",
                "--dry-run",
            ],
        )

        with pytest.raises(ValueError, match="use --mode sim"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_force_requires_backtest_revision(self):
        with pytest.raises(ValueError, match="requires backtest_revision"):
            RunOptions(replace_existing=True)

    def test_declared_source_that_disagrees_with_the_registry_is_refused(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: BTCUSDT
                  timeframe: 1h
                  data_source: binance_perp
                """
            )
        )

        with pytest.raises(ValueError, match=r"binance_perp.*BTCUSDT.*binance_spot"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_source_override_without_routing_fields_is_refused(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: BTCUSDT
                  timeframe: 1h
                  data_source: binance_perp
                  instrument_overrides:
                    BTCUSDT:
                      data_source: binance_perp
                """
            )
        )

        with pytest.raises(ValueError, match=r"instrument_type.*venue_symbol"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_deployment_options_stay_out_of_engine_config(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                telegram:
                  enabled: true
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["test", "--dry-run", "--force", "--backtest-revision", "revision-a"],
        )

        config, options = build_run("test_strat", str(tmp_path / "run.py"))

        assert not hasattr(config, "no_db")
        assert not hasattr(config, "telegram_config")
        assert options == RunOptions(
            database_enabled=False,
            dry_run=True,
            replace_existing=True,
            backtest_revision="revision-a",
            telegram_config={"enabled": True},
        )

    def test_strategy_description_reaches_the_run_config(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  description: |
                    Buys the open after a gap down.
                    Exits at the close.
                """
            )
        )

        config, _ = build_run("test_strat", str(tmp_path / "run.py"))

        assert config.description == "Buys the open after a gap down.\nExits at the close.\n"

    def test_execution_policy_defaults_and_explicit_unlimited(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                """
            )
        )

        capped, _ = build_run("test_strat", str(tmp_path / "run.py"))
        assert capped.execution.max_bar_volume_participation_rate == 0.1

        config_path.write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  execution:
                    max_bar_volume_participation_rate: null
                    max_rebalance_delay_bars: 2
                    rebalance_residual_policy: defer_symbols
                    live_order_timeout_seconds: 120
                    warmup_periods: 900
                """
            )
        )
        unlimited, _ = build_run("test_strat", str(tmp_path / "run.py"))
        assert unlimited.execution.max_bar_volume_participation_rate is None
        assert unlimited.execution.max_rebalance_delay_bars == 2
        assert unlimited.execution.rebalance_residual_policy == "defer_symbols"
        assert unlimited.execution.live_order_timeout_seconds == 120
        assert unlimited.execution.warmup_periods == 900

    def test_unknown_execution_setting_is_rejected(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  execution:
                    volume_limit: 0.1
                """
            )
        )

        with pytest.raises(ValueError, match=r"unknown strategy\.execution"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_legacy_symbol_override_name_is_rejected(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  symbol_overrides:
                    MU:
                      multiplier: 1.0
                """
            )
        )

        with pytest.raises(ValueError, match="symbol_cost_overrides"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_legacy_annual_period_name_is_rejected(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  perf:
                    annual_periods: 252
                """
            )
        )

        with pytest.raises(ValueError, match=r"strategy\.perf was removed"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_adv_execution_settings_are_typed(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: D1
                  execution:
                    adv_lookback_sessions: 20
                    max_adv_participation_rate: 0.01
                """
            )
        )

        config, _ = build_run("test_strat", str(tmp_path / "run.py"))

        assert config.execution.adv_lookback_sessions == 20
        assert config.execution.max_adv_participation_rate == pytest.approx(0.01)

    def test_risk_policy_is_typed_and_unknown_keys_are_rejected(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  risk:
                    max_position_weight: 0.25
                    max_drawdown_rate: 0.20
                    max_order_notional: 25000
                    max_limit_price_deviation_rate: 0.10
                """
            )
        )

        config, _ = build_run("test_strat", str(tmp_path / "run.py"))
        assert config.risk.max_position_weight == 0.25
        assert config.risk.max_drawdown_rate == 0.20
        assert config.risk.max_order_notional == 25_000
        assert config.risk.max_limit_price_deviation_rate == 0.10

        config_path.write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: MU
                  timeframe: 1d
                  risk:
                    drawdown_pct: 20
                """
            )
        )
        with pytest.raises(ValueError, match=r"unknown strategy\.risk"):
            build_run("test_strat", str(tmp_path / "run.py"))

    def test_preserves_per_symbol_cost_and_route_overrides(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbols: [AAPL]
                  timeframe: 1d
                  market: us_equity
                  data_source: ibkr
                  broker: ibkr
                  calendar_id: XNYS
                  session_mode: regular
                  symbol_cost_overrides:
                    AAPL:
                      multiplier: 1.0
                  instrument_overrides:
                    AAPL:
                      data_adapter: ibkr
                      currency: USD
                      security_type: STK
                """
            )
        )

        cfg, _ = build_run("test_strat", str(tmp_path / "run.py"))

        assert cfg.symbol_cost_overrides == {"AAPL": {"multiplier": 1.0}}
        assert cfg.broker == "ibkr"
        assert cfg.calendar_id == "XNYS"
        assert cfg.session_mode == "regular"
        assert cfg.instrument_overrides == {
            "AAPL": {
                "data_adapter": "ibkr",
                "currency": "USD",
                "security_type": "STK",
            }
        }

    def test_strategy_perf_is_rejected(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: TEST
                  timeframe: 1d
                  market: test
                  data_source: custom
                  account:
                    currency: USD
                    initial_cash: 100000
                  perf:
                    period_target_return: 0.0
                """
            )
        )

        with pytest.raises(ValueError, match=r"strategy\.perf was removed"):
            build_run("test_strat", str(tmp_path / "run.py"))


_WINDOW_CONFIG = """\
strategy:
  symbol: MU
  timeframe: 1d
  params:
    start: "2020-01-01"
    end: "2020-12-31"
    periods: 30
    lookback: 5
"""


class TestBacktestWindowFlags:
    """--start/--end replace the config's backtest window, for backtest only."""

    def _build(self, tmp_path, monkeypatch, *argv: str):
        (tmp_path / "config.yaml").write_text(_WINDOW_CONFIG)
        monkeypatch.setattr(sys, "argv", ["test", *argv])
        return build_run("test_strat", str(tmp_path / "run.py"))

    def test_flags_replace_the_configured_window_and_stay_out_of_params(
        self, tmp_path, monkeypatch
    ):
        config, _ = self._build(
            tmp_path, monkeypatch, "--start", "2024-01-01", "--end", "2024-06-30"
        )

        assert (config.start, config.end) == ("2024-01-01", "2024-06-30")
        assert config.params == {"lookback": 5}

    def test_the_window_changes_the_config_hash_but_not_the_version_settings(
        self, tmp_path, monkeypatch
    ):
        from librae.core.run_config import version_settings

        configured, _ = self._build(tmp_path, monkeypatch)
        flagged, _ = self._build(
            tmp_path, monkeypatch, "--start", "2024-01-01", "--end", "2024-06-30"
        )

        assert (configured.start, configured.end) == ("2020-01-01", "2020-12-31")
        assert flagged.config_hash != configured.config_hash
        assert version_settings(flagged) == version_settings(configured)

    @pytest.mark.parametrize("mode", ["sim", "live"])
    @pytest.mark.parametrize("flags", [("--start", "2024-01-01"), ("--end", "2024-06-30")])
    def test_sim_and_live_refuse_the_flags(self, tmp_path, monkeypatch, mode, flags):
        with pytest.raises(ValueError, match="apply to backtest only"):
            self._build(
                tmp_path,
                monkeypatch,
                "--mode",
                mode,
                "--poll-seconds",
                "60",
                "--runtime-revision",
                "image-a",
                *flags,
            )

    @pytest.mark.parametrize("flags", [("--start", "2024-01-01"), ("--end", "2024-06-30")])
    def test_one_flag_without_the_other_is_refused(self, tmp_path, monkeypatch, flags):
        with pytest.raises(ValueError, match="must be given together"):
            self._build(tmp_path, monkeypatch, *flags)

    def test_an_empty_or_reversed_window_is_refused(self, tmp_path, monkeypatch):
        with pytest.raises(ValueError, match="must be before"):
            self._build(tmp_path, monkeypatch, "--start", "2024-06-30", "--end", "2024-01-01")

    def test_a_value_that_is_not_iso_8601_is_refused(self, tmp_path, monkeypatch, capsys):
        with pytest.raises(SystemExit):
            self._build(tmp_path, monkeypatch, "--start", "June 2024", "--end", "2024-06-30")

        assert "not an ISO 8601 date or datetime" in capsys.readouterr().err


class TestAuxiliarySubscriptionsAndTheDatabase:
    """The backtest writer cannot store auxiliaries, so a saved backtest stops first."""

    def _build(self, tmp_path, monkeypatch, *argv: str):
        (tmp_path / "config.yaml").write_text(
            textwrap.dedent(
                """\
                strategy:
                  symbol: BTCUSDT
                  timeframe: 1h
                  auxiliary_subscriptions:
                    - symbol: BTCUSDT
                      timeframe: 1d
                """
            )
        )
        monkeypatch.setattr(sys, "argv", ["test", *argv])
        return build_run("test_strat", str(tmp_path / "run.py"))

    def test_a_saved_backtest_is_refused_before_it_runs(self, tmp_path, monkeypatch):
        with pytest.raises(ValueError, match="pass --no-db"):
            self._build(tmp_path, monkeypatch)

    @pytest.mark.parametrize("flag", ["--no-db", "--dry-run"])
    def test_an_unsaved_backtest_runs(self, tmp_path, monkeypatch, flag):
        config, options = self._build(tmp_path, monkeypatch, flag)

        assert config.auxiliary_subscriptions
        assert options.database_enabled is False

    def test_sim_is_not_affected(self, tmp_path, monkeypatch):
        config, _ = self._build(tmp_path, monkeypatch, "--mode", "sim", "--poll-seconds", "60")

        assert config.auxiliary_subscriptions


def _make_cfg(**overrides) -> RunConfig:
    defaults = dict(
        strategy_name="test_strat",
        symbols=["MU"],
        timeframe="1d",
        market="us_equity",
        data_source="ibkr",
        account=AccountConfig(currency="USD", initial_cash=100_000.0),
        mode="backtest",
    )
    defaults.update(overrides)
    return RunConfig(**defaults)


class TestCheckExistingRun:
    """check_existing_run must degrade to 'no dedup, just run it' whenever
    the DB isn't available — an unset TIMESCALE_DSN or an unreachable
    Postgres shouldn't crash a backtest that only wanted a dedup check."""

    @pytest.fixture(autouse=True)
    def _dsn(self, monkeypatch):
        monkeypatch.setenv("TIMESCALE_DSN", "postgresql://localhost:1/unused")

    def test_timescale_dsn_unset_returns_none(self, monkeypatch):
        monkeypatch.delenv("TIMESCALE_DSN", raising=False)
        monkeypatch.delitem(sys.modules, "db", raising=False)
        monkeypatch.delitem(sys.modules, "librae.db.timescale_reader", raising=False)

        assert check_existing_run(_make_cfg(), "revision-a") is None

    def test_missing_db_dependency_logs_install_hint(self, caplog):
        real_import = __import__

        def missing_db_dependency(name, *args, **kwargs):
            if name == "librae.db.timescale_reader":
                raise ModuleNotFoundError("No module named 'psycopg2'", name="psycopg2")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=missing_db_dependency):
            assert check_existing_run(_make_cfg(), "revision-a") is None

        assert "uv sync --extra db" in caplog.text
        assert "--no-db" in caplog.text

    def test_db_unreachable_skips_dedup_instead_of_raising(self, monkeypatch):
        monkeypatch.setenv("TIMESCALE_DSN", "postgresql://localhost:1/nonexistent")
        monkeypatch.delitem(sys.modules, "db", raising=False)
        monkeypatch.delitem(sys.modules, "librae.db.timescale_reader", raising=False)

        with patch(
            "librae.db.timescale_reader.get_run_by_backtest_cache_key",
            side_effect=psycopg2.OperationalError("connection refused"),
        ):
            assert check_existing_run(_make_cfg(), "revision-a") is None

    def test_a_reader_bug_is_not_mistaken_for_an_unreachable_database(self):
        with (
            patch(
                "librae.db.timescale_reader.get_run_by_backtest_cache_key",
                side_effect=TypeError("the JSON object must be str, not dict"),
            ),
            pytest.raises(TypeError),
        ):
            check_existing_run(_make_cfg(), "revision-a")

    def test_missing_revision_disables_cache_lookup(self):
        config = _make_cfg()
        with patch("builtins.__import__") as import_module:
            assert check_existing_run(config, None) is None

        import_module.assert_not_called()

    def test_existing_run_is_returned_without_metric_refresh(self):
        config = _make_cfg(
            account=AccountConfig(
                account_id="alpha",
                currency="USD",
                initial_cash=100_000.0,
            )
        )
        existing = {"run_id": "existing-run"}

        with (
            patch(
                "librae.db.timescale_reader.get_run_by_backtest_cache_key",
                return_value=existing,
            ) as get_cached_run,
            patch("librae.db.timescale_writer.refresh_performance") as refresh,
        ):
            assert check_existing_run(config, "revision-a") == "existing-run"

        get_cached_run.assert_called_once()
        refresh.assert_not_called()

    def test_changed_revision_uses_a_different_cache_key(self):
        config = _make_cfg()
        with patch(
            "librae.db.timescale_reader.get_run_by_backtest_cache_key",
            return_value=None,
        ) as get_cached_run:
            check_existing_run(config, "revision-a")
            check_existing_run(config, "revision-b")

        first_key = get_cached_run.call_args_list[0].args[0]
        second_key = get_cached_run.call_args_list[1].args[0]
        assert first_key != second_key

    def test_wrapper_runs_when_revision_is_missing(self):
        config = _make_cfg()
        options = RunOptions(database_enabled=True)
        run_backtest = MagicMock()

        with patch("librae.orchestration.cli.check_existing_run") as check_cache:
            with_dedup_check(run_backtest, options)(config)

        check_cache.assert_not_called()
        run_backtest.assert_called_once_with(config, options)

    def test_wrapper_skips_matching_revision(self):
        config = _make_cfg()
        options = RunOptions(database_enabled=True, backtest_revision="revision-a")
        run_backtest = MagicMock()

        with patch(
            "librae.orchestration.cli.check_existing_run",
            return_value="existing-run",
        ) as check_cache:
            with_dedup_check(run_backtest, options)(config)

        check_cache.assert_called_once_with(config, "revision-a")
        run_backtest.assert_not_called()

    def test_force_runs_without_preflight_cache_lookup(self):
        config = _make_cfg()
        options = RunOptions(
            database_enabled=True,
            replace_existing=True,
            backtest_revision="revision-a",
        )
        run_backtest = MagicMock()

        with patch("librae.orchestration.cli.check_existing_run") as check_cache:
            with_dedup_check(run_backtest, options)(config)

        check_cache.assert_not_called()
        run_backtest.assert_called_once_with(config, options)


class TestRunDispatch:
    def test_reset_state_resets_and_skips_execution(self):
        config = _make_cfg(mode="sim")
        options = RunOptions(database_enabled=True, reset_state=True)
        run_backtest = MagicMock()
        run_realtime = MagicMock()

        with (
            patch("librae.orchestration.cli.build_run", return_value=(config, options)),
            patch("librae.orchestration.cli.reset_realtime_state") as reset,
        ):
            run_dispatch("test_strat", "run.py", run_backtest, run_realtime)

        reset.assert_called_once_with(config)
        run_backtest.assert_not_called()
        run_realtime.assert_not_called()

    def test_backtest_only_runner_rejects_realtime_mode_before_execution(self):
        config = _make_cfg(mode="sim")
        options = RunOptions(database_enabled=False)
        run_backtest = MagicMock()

        with (
            patch("librae.orchestration.cli.build_run", return_value=(config, options)),
            patch("librae.orchestration.cli.log_run_summary") as log_summary,
            pytest.raises(
                ValueError,
                match=r"does not support mode='sim'.*Use --mode backtest",
            ),
        ):
            run_dispatch("research_only", "run.py", run_backtest)

        run_backtest.assert_not_called()
        log_summary.assert_not_called()

    def test_backtest_only_runner_still_dispatches_backtest(self):
        config = _make_cfg()
        options = RunOptions(database_enabled=False)
        run_backtest = MagicMock()

        with (
            patch("librae.orchestration.cli.build_run", return_value=(config, options)),
            patch("librae.orchestration.cli.log_run_summary"),
        ):
            run_dispatch("research_only", "run.py", run_backtest)

        run_backtest.assert_called_once_with(config, options)

    def test_a_dry_run_builds_no_notifier(self):
        options = RunOptions(database_enabled=False, dry_run=True, telegram_config={"chat_id": "1"})

        with patch("librae.orchestration.live.build_live_trader") as build:
            run_realtime_generic(_make_cfg(mode="sim"), options, MagicMock(), MagicMock())

        assert build.call_args.kwargs["notify"] is False

    def test_generic_realtime_runner_uses_deployment_factory(self):
        config = _make_cfg(mode="sim")
        options = RunOptions(database_enabled=False)
        trader = MagicMock()
        strategy = MagicMock()
        feature_fn = MagicMock()

        with patch("librae.orchestration.live.build_live_trader", return_value=trader) as build:
            run_realtime_generic(config, options, strategy, feature_fn)

        build.assert_called_once_with(
            strategy,
            feature_fn,
            config=config,
            database_enabled=False,
            telegram_config=None,
            notify=True,
            runtime_revision=None,
            adapter_factories=None,
            data_adapter_overrides=None,
        )
        trader.run.assert_called_once_with()

    def test_generic_realtime_runner_forwards_adapter_injection(self):
        config = _make_cfg(mode="sim")
        options = RunOptions(database_enabled=False)
        trader = MagicMock()
        strategy = MagicMock()
        feature_fn = MagicMock()
        factories = {"vendor_plugin": MagicMock()}
        overrides = {"BTCUSDT": MagicMock()}

        with patch("librae.orchestration.live.build_live_trader", return_value=trader) as build:
            run_realtime_generic(
                config,
                options,
                strategy,
                feature_fn,
                adapter_factories=factories,
                data_adapter_overrides=overrides,
            )

        build.assert_called_once_with(
            strategy,
            feature_fn,
            config=config,
            database_enabled=False,
            telegram_config=None,
            notify=True,
            runtime_revision=None,
            adapter_factories=factories,
            data_adapter_overrides=overrides,
        )
        trader.run.assert_called_once_with()


class TestResetRealtimeState:
    def test_rejects_backtest_mode(self):
        with pytest.raises(ValueError, match="applies to sim/live only"):
            reset_realtime_state(_make_cfg(mode="backtest"))

    def test_rejects_live_mode(self):
        """The live state key includes an execution identity, so a config hash
        cannot select between a paper and a production checkpoint."""
        with pytest.raises(ValueError, match="does not clear live checkpoints"):
            reset_realtime_state(_make_cfg(mode="live"))

    def test_noop_when_no_checkpoint_exists(self):
        config = _make_cfg(mode="sim")
        store = MagicMock()
        store.acquire_lease.return_value = True
        store.load.return_value = None

        with patch("librae.db.timescale_state.TimescaleLiveStateStore", return_value=store):
            reset_realtime_state(config)

        store.delete.assert_not_called()
        store.release_lease.assert_called_once_with(f"sim:{config.config_hash}")

    def test_deletes_checkpoint_when_found(self):
        from librae.live.state import LiveRuntimeState

        config = _make_cfg(mode="sim")
        state_key = f"sim:{config.config_hash}"
        store = MagicMock()
        store.acquire_lease.return_value = True
        store.load.return_value = LiveRuntimeState(
            state_key=state_key,
            run_id="run-1",
            config_hash=config.config_hash,
            mode="sim",
            account_id="default",
            cash=1_000.0,
        )

        with patch("librae.db.timescale_state.TimescaleLiveStateStore", return_value=store):
            reset_realtime_state(config)

        store.delete.assert_called_once_with(state_key)
        store.release_lease.assert_called_once_with(state_key)

    def test_deletes_a_checkpoint_this_build_cannot_parse(self):
        """The escape hatch must not depend on parsing what it clears — a
        state-schema bump is the very case that sends an operator here."""
        config = _make_cfg(mode="sim")
        state_key = f"sim:{config.config_hash}"
        store = MagicMock()
        store.acquire_lease.return_value = True
        store.load.side_effect = ValueError(
            "unsupported live runtime-state schema: expected 21, got 20"
        )

        with patch("librae.db.timescale_state.TimescaleLiveStateStore", return_value=store):
            reset_realtime_state(config)

        store.delete.assert_called_once_with(state_key)
        store.release_lease.assert_called_once_with(state_key)

    def test_raises_when_another_process_holds_the_lease(self):
        config = _make_cfg(mode="sim")
        store = MagicMock()
        store.acquire_lease.return_value = False

        with (
            patch("librae.db.timescale_state.TimescaleLiveStateStore", return_value=store),
            pytest.raises(RuntimeError, match="another sim/live process"),
        ):
            reset_realtime_state(config)

        store.load.assert_not_called()
        store.delete.assert_not_called()
        store.release_lease.assert_not_called()


class TestLogRunSummaryCodeRev:
    def test_explicit_runtime_revision_skips_git(self):
        with patch("librae.orchestration.cli._get_code_rev") as get_rev:
            log_run_summary(
                _make_cfg(),
                RunOptions(database_enabled=False, runtime_revision="sha256:abc123"),
            )

        get_rev.assert_not_called()

    def test_without_runtime_revision_falls_back_to_git(self):
        with patch("librae.orchestration.cli._get_code_rev", return_value="deadbee") as get_rev:
            log_run_summary(_make_cfg(), RunOptions(database_enabled=False))

        get_rev.assert_called_once()


class TestSetupLoggingRedactsSecrets:
    def test_every_root_handler_carries_the_redaction_filter(self, monkeypatch):
        import logging

        from librae.config.env import RedactSecrets

        root = logging.getLogger()
        # basicConfig is a no-op once root has handlers; start from none and
        # let monkeypatch restore pytest's own handlers and level afterwards.
        monkeypatch.setattr(root, "handlers", [])
        monkeypatch.setattr(root, "level", root.level)

        setup_logging()

        assert root.handlers
        for handler in root.handlers:
            assert any(isinstance(f, RedactSecrets) for f in handler.filters)
