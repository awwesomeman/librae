"""Tests for symbol registry (per-symbol market/data_source/contract economics)."""

from __future__ import annotations

import pytest
from librae.config.symbols import (
    ALLOWED_INSTRUMENT_TYPES,
    AvailableSymbol,
    SymbolInfo,
    _build_registry,
    canonicalize_price_to_increment,
    get_symbol,
    load_symbol_registry,
    resolve_symbol,
)
from librae.core.run_config import AccountConfig, RunConfig
from librae.core.strategy import OrderIntent

from tests.conftest import FULL_MARGIN_DECLARATION


@pytest.fixture
def registry() -> dict[str, SymbolInfo]:
    return load_symbol_registry()


class TestLoadSymbolRegistry:
    def test_seeded_symbols_exist(self, registry):
        assert "BTCUSDT" in registry
        assert "TXFR1" in registry

    def test_btcusdt_fields(self, registry):
        btc = registry["BTCUSDT"]
        assert btc.market == "crypto"
        assert btc.data_source == "binance_spot"
        assert btc.instrument_type == "spot"
        assert btc.data_adapter == "crypto"
        assert btc.venue_symbol == "BTC/USDT"
        assert btc.currency == "USDT"
        assert btc.continuous_alias is False
        assert btc.multiplier == 1.0  # auto-defaulted — not declared in the registry
        assert btc.tick_size is None  # not overridden — CostModel falls back to market_config.py

        assert btc.calendar_id == "24/7"

    def test_txfr1_fields(self, registry):
        txf = registry["TXFR1"]
        assert txf.market == "tw_futures"
        assert txf.data_source == "shioaji"
        assert txf.instrument_type == "contract_monthly"
        assert txf.continuous_alias is True
        assert txf.multiplier == 200.0  # NOT market_config.py's tw_futures default (50, = MXF's)
        assert txf.tick_size == 1.0

        assert txf.calendar_id == "XTAIFEX"

    def test_symbol_info_is_frozen(self, registry):
        with pytest.raises(AttributeError):
            registry["BTCUSDT"].market = "tw_futures"


class TestAvailableSymbol:
    def test_exact_future_exposes_fetch_and_run_config_routing(self):
        symbol = AvailableSymbol(
            broker="ibkr",
            canonical_symbol="MNQ_202609",
            venue_symbol="MNQ",
            native_symbol="MNQU6",
            name="Micro E-mini Nasdaq-100",
            kind="future",
            asset_class="index",
            currency="USD",
            instrument_type="contract_quarterly",
            security_type="FUT",
            exchange="CME",
            contract_month="202609",
            delivery_month="202609",
            contract_rank=0,
            multiplier=2.0,
            tick_size=0.25,
            price_increment=0.25,
            min_notional=5.0,
        )

        assert symbol.market_data_kwargs() == {
            "continuous_alias": False,
            "contract_month": "202609",
            "security_type": "FUT",
            "exchange": "CME",
            "currency": "USD",
        }
        assert symbol.instrument_override() == {
            "broker": "ibkr",
            "data_adapter": "ibkr",
            "venue_symbol": "MNQ",
            "currency": "USD",
            "instrument_type": "contract_quarterly",
            "continuous_alias": False,
            "security_type": "FUT",
            "exchange": "CME",
            "contract_month": "202609",
            "price_increment": 0.25,
            "min_notional": 5.0,
        }
        assert symbol.cost_override() == {
            "multiplier": 2.0,
            "tick_size": 0.25,
        }


class TestInstrumentTypeValidation:
    def test_invalid_instrument_type_raises(self):
        with pytest.raises(ValueError, match="instrument_type"):
            SymbolInfo(
                symbol="X",
                market="crypto",
                data_source="binance_spot",
                instrument_type="bogus",
                multiplier=1.0,
                data_adapter="crypto",
                venue_symbol="X/USDT",
                currency="USDT",
                tick_size=0.01,
            )

    def test_all_allowed_types_construct_cleanly(self):
        for t in ALLOWED_INSTRUMENT_TYPES:
            SymbolInfo(
                symbol="X",
                market="crypto",
                data_source="binance_spot",
                instrument_type=t,
                multiplier=1.0,
                data_adapter="crypto",
                venue_symbol="X/USDT",
                currency="USDT",
                contract_month=(
                    "202609" if t.startswith("contract_") and t != "contract_perpetual" else None
                ),
                tick_size=0.01,
            )

    def test_dated_contract_requires_exact_month_or_continuous_alias(self):
        common = {
            "symbol": "ES_202609",
            "market": "us_futures",
            "data_source": "ibkr",
            "instrument_type": "contract_quarterly",
            "multiplier": 50.0,
            "data_adapter": "ibkr",
            "venue_symbol": "ES",
            "currency": "USD",
        }

        exact = SymbolInfo(**common, contract_month="202609")
        rolling = SymbolInfo(**(common | {"symbol": "ES_FRONT"}), continuous_alias=True)

        assert exact.contract_month == "202609"
        assert rolling.continuous_alias is True
        with pytest.raises(ValueError, match="exactly one"):
            SymbolInfo(**common)
        with pytest.raises(ValueError, match="exactly one"):
            SymbolInfo(**common, continuous_alias=True, contract_month="202609")

    @pytest.mark.parametrize("contract_month", ["20269", "202600", "202613", "SEP2026"])
    def test_invalid_contract_month_raises(self, contract_month):
        with pytest.raises(ValueError, match="YYYYMM"):
            SymbolInfo(
                symbol="ES_BAD",
                market="us_futures",
                data_source="ibkr",
                instrument_type="contract_quarterly",
                multiplier=50.0,
                data_adapter="ibkr",
                venue_symbol="ES",
                currency="USD",
                contract_month=contract_month,
            )

    def test_missing_instrument_type_raises(self):
        with pytest.raises(ValueError, match="instrument_type"):
            _build_registry(
                {
                    "BADSYM": {
                        "market": "crypto",
                        "data_source": "binance_spot",
                        "multiplier": 1.0,
                        "data_adapter": "crypto",
                        "currency": "USDT",
                    }
                }
            )


class TestFuturesSelectorAtRegistration:
    """One selector rule, enforced where the entry is written, not at first fetch."""

    @staticmethod
    def _future(**overrides) -> SymbolInfo:
        base = {
            "symbol": "ES",
            "market": "us_futures",
            "data_source": "ibkr",
            "instrument_type": "contract_quarterly",
            "multiplier": 50.0,
            "data_adapter": "ibkr",
            "venue_symbol": "ES",
            "currency": "USD",
            "security_type": "FUT",
            "exchange": "CME",
        }
        return SymbolInfo(**(base | overrides))

    def test_neither_selector_is_refused_with_an_actionable_message(self):
        with pytest.raises(ValueError) as excinfo:
            self._future()

        message = str(excinfo.value)
        assert "'ES' future requires exactly one of" in message
        assert "continuous_alias=True (the venue's rolling contract alias)" in message
        assert "contract_month='YYYYMM'" in message

    def test_each_selector_alone_registers(self):
        assert self._future(continuous_alias=True).continuous_alias is True
        assert self._future(contract_month="202612").contract_month == "202612"

    def test_both_selectors_together_stay_refused(self):
        with pytest.raises(ValueError, match="requires exactly one"):
            self._future(continuous_alias=True, contract_month="202612")

    @pytest.mark.parametrize(
        ("security_type", "instrument_type"),
        [
            ("FUT", "spot"),
            ("FUT", "contract_perpetual"),
            ("STK", "contract_quarterly"),
            ("STK", "contract_perpetual"),
        ],
    )
    def test_security_type_that_contradicts_instrument_type_is_refused(
        self, security_type, instrument_type
    ):
        # security_type picks the venue contract orders go to, instrument_type
        # drives accounting, shorting and margin; they must name one product.
        with pytest.raises(
            ValueError,
            match=rf"security_type={security_type!r} contradicts "
            rf"instrument_type={instrument_type!r}",
        ):
            self._future(
                security_type=security_type,
                instrument_type=instrument_type,
                continuous_alias=True,
            )

    def test_registered_stock_overridden_to_a_future_is_refused(self):
        config = RunConfig(
            strategy_name="x",
            symbols=["MU"],
            timeframe="1d",
            market="us_equity",
            data_source="ibkr",
            mode="backtest",
            account=AccountConfig(currency="USD", initial_cash=100_000.0),
            instrument_overrides={
                "MU": {"security_type": "FUT", "exchange": "CME", "continuous_alias": True}
            },
        )

        with pytest.raises(ValueError, match="security_type='FUT' contradicts"):
            resolve_symbol(config, "MU")

    def test_registered_stock_overridden_to_a_perpetual_says_to_use_another_key(self):
        config = RunConfig(
            strategy_name="x",
            symbols=["MU"],
            timeframe="1d",
            market="crypto",
            data_source="binance_perp",
            mode="backtest",
            account=AccountConfig(currency="USD", initial_cash=100_000.0),
            instrument_overrides={
                "MU": {
                    "data_source": "binance_perp",
                    "data_adapter": "crypto",
                    "instrument_type": "contract_perpetual",
                    "venue_symbol": "MUUSDT",
                }
            },
            symbol_cost_overrides={"MU": {"multiplier": 1.0}},
        )

        # The override cannot clear the registered security_type, so the error
        # must point at the workable fix rather than "set both".
        with pytest.raises(ValueError, match="key that product under its own symbol"):
            resolve_symbol(config, "MU")

    def test_run_configuration_refuses_the_route_before_any_fetch(self):
        config = RunConfig(
            strategy_name="x",
            symbols=["ES"],
            timeframe="1d",
            market="us_futures",
            data_source="ibkr",
            mode="backtest",
            account=AccountConfig(currency="USD", initial_cash=100_000.0),
            instrument_overrides={
                "ES": {
                    "data_adapter": "ibkr",
                    "venue_symbol": "ES",
                    "currency": "USD",
                    "instrument_type": "contract_quarterly",
                    "security_type": "FUT",
                    "exchange": "CME",
                }
            },
            symbol_cost_overrides={"ES": {"multiplier": 50.0}},
        )

        with pytest.raises(ValueError, match="requires exactly one"):
            resolve_symbol(config, "ES")

    def test_instruments_that_carry_no_selector_stay_valid(self, registry):
        # No perpetual ships in the registry; this is the shape CryptoAdapter
        # discovery emits for one (it never sets security_type).
        perpetual = SymbolInfo(
            symbol="BTCUSDT_PERP",
            market="crypto",
            data_source="binance_spot",
            instrument_type="contract_perpetual",
            multiplier=1.0,
            data_adapter="crypto",
            venue_symbol="BTC/USDT:USDT",
            currency="USDT",
        )

        assert perpetual.continuous_alias is False
        assert perpetual.contract_month is None
        assert registry["MU"].security_type == "STK"  # equity: not a futures route
        assert registry["TXFR1"].continuous_alias is True  # TAIFEX alias, no security_type


class TestMultiplierTickSizeValidation:
    def test_missing_multiplier_raises_for_contract_types(self):
        with pytest.raises(ValueError, match="multiplier"):
            _build_registry(
                {
                    "BADSYM": {
                        "market": "tw_futures",
                        "data_source": "shioaji",
                        "instrument_type": "contract_monthly",
                        "data_adapter": "shioaji",
                        "currency": "TWD",
                        "tick_size": 1.0,
                    }
                }
            )

    @pytest.mark.parametrize("key", ["commission_per_contract", "multipler"])
    def test_unknown_key_raises_instead_of_being_ignored(self, key):
        with pytest.raises(ValueError, match=rf"unknown keys \['{key}'\]"):
            _build_registry(
                {
                    "BADSYM": {
                        "market": "tw_futures",
                        "data_source": "shioaji",
                        "instrument_type": "contract_monthly",
                        "data_adapter": "shioaji",
                        "currency": "TWD",
                        "multiplier": 200.0,
                        key: 1.0,
                    }
                }
            )

    def test_missing_multiplier_defaults_to_one_for_spot(self):
        registry = _build_registry(
            {
                "GOODSYM": {
                    "market": "crypto",
                    "data_source": "binance_spot",
                    "instrument_type": "spot",
                    "data_adapter": "crypto",
                    "currency": "USDT",
                }
            }
        )
        assert registry["GOODSYM"].multiplier == 1.0

    def test_missing_tick_size_is_allowed(self):
        registry = _build_registry(
            {
                "GOODSYM": {
                    "market": "crypto",
                    "data_source": "binance_spot",
                    "instrument_type": "spot",
                    "multiplier": 1.0,
                    "data_adapter": "crypto",
                    "currency": "USDT",
                }
            }
        )
        assert registry["GOODSYM"].tick_size is None

    def test_an_entry_naming_a_product_inherits_its_specs(self):
        registry = _build_registry(
            {
                "TXF202612": {
                    "product": "TX",
                    "data_source": "shioaji",
                    "data_adapter": "shioaji",
                    "contract_month": "202612",
                }
            }
        )
        entry = registry["TXF202612"]
        assert (entry.product, entry.market, entry.multiplier, entry.calendar_id) == (
            "TX",
            "tw_futures",
            200.0,
            "XTAIFEX",
        )

    def test_an_entry_restating_its_products_spec_raises(self):
        with pytest.raises(ValueError, match=r"restates \['multiplier'\], which its product 'TX'"):
            _build_registry(
                {
                    "TXF202612": {
                        "product": "TX",
                        "data_source": "shioaji",
                        "data_adapter": "shioaji",
                        "contract_month": "202612",
                        "multiplier": 200.0,
                    }
                }
            )


class TestGetSymbol:
    def test_get_btcusdt(self):
        info = get_symbol("BTCUSDT")
        assert info.symbol == "BTCUSDT"
        assert info.market == "crypto"

    def test_get_missing_raises(self):
        with pytest.raises(KeyError, match="NONEXISTENT"):
            get_symbol("NONEXISTENT")


class TestResolveSymbol:
    @staticmethod
    def _cfg(**overrides) -> RunConfig:
        values = {
            "strategy_name": "x",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "market": "us_equity",
            "data_source": "ibkr",
            "mode": "backtest",
        }
        values.update(overrides)
        symbol = values["symbols"][0]
        route = (values.get("instrument_overrides") or {}).get(symbol, {})
        currency = route.get("currency")
        if currency is None:
            try:
                currency = get_symbol(symbol).currency
            except KeyError:
                currency = "USD"
        values["account"] = AccountConfig(currency=currency, initial_cash=100_000.0)
        return RunConfig(**values)

    def test_registered_symbol_uses_venue_metadata(self):
        info = resolve_symbol(
            self._cfg(
                symbols=["BTCUSDT"],
                market="crypto",
                data_source="binance_spot",
            ),
            "BTCUSDT",
        )

        assert info.data_adapter == "crypto"
        assert info.venue_symbol == "BTC/USDT"
        assert info.currency == "USDT"

    def test_unregistered_symbol_uses_explicit_route(self):
        info = resolve_symbol(
            self._cfg(
                instrument_overrides={
                    "AAPL": {
                        "data_adapter": "ibkr",
                        "currency": "USD",
                        "instrument_type": "spot",
                        "security_type": "STK",
                        "exchange": "SMART",
                        "calendar_id": "XNYS",
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            ),
            "AAPL",
        )

        assert info.market == "us_equity"
        assert info.data_source == "ibkr"
        assert info.data_adapter == "ibkr"
        assert info.security_type == "STK"
        assert info.exchange == "SMART"
        assert info.calendar_id == "XNYS"

    def test_unregistered_symbol_accepts_external_adapter_name(self):
        info = resolve_symbol(
            self._cfg(
                data_source="vendor_feed",
                instrument_overrides={
                    "AAPL": {
                        "data_adapter": "vendor_plugin",
                        "currency": "USD",
                        "instrument_type": "spot",
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            ),
            "AAPL",
        )

        assert info.data_adapter == "vendor_plugin"

    def test_unregistered_symbol_falls_back_to_run_wide_calendar_id(self):
        info = resolve_symbol(
            self._cfg(
                calendar_id="XTAI",
                instrument_overrides={
                    "AAPL": {
                        "data_adapter": "ibkr",
                        "currency": "USD",
                        "instrument_type": "spot",
                        "security_type": "STK",
                        "exchange": "SMART",
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            ),
            "AAPL",
        )

        assert info.calendar_id == "XTAI"

    def test_per_symbol_calendar_id_wins_over_run_wide_default(self):
        info = resolve_symbol(
            self._cfg(
                calendar_id="XTAI",
                instrument_overrides={
                    "AAPL": {
                        "data_adapter": "ibkr",
                        "currency": "USD",
                        "instrument_type": "spot",
                        "security_type": "STK",
                        "exchange": "SMART",
                        "calendar_id": "XNYS",
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            ),
            "AAPL",
        )

        assert info.calendar_id == "XNYS"

    def test_instrument_override_replaces_registered_calendar(self):
        info = resolve_symbol(
            self._cfg(
                symbols=["BTCUSDT"],
                market="crypto",
                data_source="binance_spot",
                instrument_overrides={"BTCUSDT": {"calendar_id": "XNYS"}},
            ),
            "BTCUSDT",
        )

        assert info.calendar_id == "XNYS"

    def test_instrument_override_rejects_unknown_key_with_symbol(self):
        with pytest.raises(ValueError, match=r"AAPL.*price_incremnt"):
            self._cfg(
                instrument_overrides={
                    "AAPL": {"price_incremnt": 0.01},
                }
            )

    def test_instrument_override_rejects_non_string_field_name_cleanly(self):
        with pytest.raises(ValueError, match=r"AAPL.*123"):
            self._cfg(instrument_overrides={"AAPL": {123: "invalid"}})

    def test_instrument_override_rejects_non_mapping_route(self):
        with pytest.raises(TypeError, match=r"AAPL.*mapping"):
            RunConfig(
                strategy_name="x",
                symbols=["AAPL"],
                timeframe="1d",
                market="us_equity",
                data_source="ibkr",
                account=AccountConfig(currency="USD", initial_cash=10_000.0),
                mode="backtest",
                instrument_overrides={"AAPL": []},
            )

    def test_instrument_override_rejects_unconfigured_symbol(self):
        with pytest.raises(ValueError, match="unconfigured symbol 'GHOST'"):
            self._cfg(instrument_overrides={"GHOST": {"calendar_id": "XNYS"}})

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("price_increment", 0.0),
            ("price_increment", float("nan")),
            ("min_notional", True),
            ("quantity_step", "0.1"),
        ],
    )
    def test_instrument_override_rejects_invalid_execution_values(
        self,
        field_name,
        value,
    ):
        with pytest.raises(ValueError, match=field_name):
            self._cfg(instrument_overrides={"AAPL": {field_name: value}})

    def test_instrument_override_rejects_conflicting_contract_selection(self):
        with pytest.raises(ValueError, match="cannot set both"):
            self._cfg(
                instrument_overrides={
                    "AAPL": {
                        "continuous_alias": True,
                        "contract_month": "202609",
                    }
                }
            )

    def test_resolved_execution_constraints_stay_separate_from_cost_tick(self):
        info = resolve_symbol(
            self._cfg(
                instrument_overrides={
                    "AAPL": {
                        "instrument_type": "spot",
                        "currency": "USD",
                        "security_type": "STK",
                        "price_increment": 0.25,
                        "min_notional": 100.0,
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            ),
            "AAPL",
        )

        assert info.tick_size is None
        assert info.price_increment == 0.25
        assert info.min_notional == 100.0

    def test_exact_ibkr_future_keeps_canonical_symbol_and_explicit_month(self):
        info = resolve_symbol(
            self._cfg(
                symbols=["ES_202609"],
                market="us_futures",
                data_source="ibkr",
                instrument_overrides={
                    "ES_202609": {
                        "data_adapter": "ibkr",
                        "currency": "USD",
                        "instrument_type": "contract_quarterly",
                        "security_type": "FUT",
                        "exchange": "CME",
                        "venue_symbol": "ES",
                        "contract_month": "202609",
                        "margin": FULL_MARGIN_DECLARATION,
                    }
                },
                symbol_cost_overrides={"ES_202609": {"multiplier": 50.0}},
            ),
            "ES_202609",
        )

        assert info.symbol == "ES_202609"
        assert info.venue_symbol == "ES"
        assert info.contract_month == "202609"
        assert info.continuous_alias is False

    def test_unknown_data_source_requires_adapter_route(self):
        with pytest.raises(ValueError, match="No data adapter route"):
            resolve_symbol(
                self._cfg(
                    data_source="local",
                    symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
                ),
                "AAPL",
            )

    def test_unregistered_symbol_does_not_infer_product_type(self):
        with pytest.raises(ValueError, match="instrument_type"):
            resolve_symbol(
                self._cfg(
                    data_source="binance_spot",
                    symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
                ),
                "AAPL",
            )

    def test_unregistered_symbol_does_not_infer_currency_from_market(self):
        with pytest.raises(ValueError, match="currency"):
            resolve_symbol(
                self._cfg(
                    data_source="binance_spot",
                    symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
                    instrument_overrides={"AAPL": {"instrument_type": "spot"}},
                ),
                "AAPL",
            )

    def test_ibkr_route_requires_security_type(self):
        with pytest.raises(ValueError, match="security_type"):
            resolve_symbol(
                self._cfg(
                    symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
                    instrument_overrides={
                        "AAPL": {
                            "instrument_type": "spot",
                            "currency": "USD",
                        }
                    },
                ),
                "AAPL",
            )

    def test_ibkr_execution_route_requires_security_type_from_non_ibkr_data(self):
        with pytest.raises(ValueError, match="security_type"):
            resolve_symbol(
                self._cfg(
                    symbols=["BTCUSDT"],
                    market="crypto",
                    data_source="binance_spot",
                    broker="ibkr",
                ),
                "BTCUSDT",
            )


class TestDataSourceRoute:
    """A registered symbol keeps its registered order market unless the run
    says otherwise, so a source that disagrees with it must not pass quietly:
    a perpetual feed over spot routing trades spot and cannot short."""

    @staticmethod
    def _cfg(symbols=("BTCUSDT",), *, data_source, overrides=None, **extra) -> RunConfig:
        return RunConfig(
            strategy_name="x",
            symbols=list(symbols),
            timeframe="1h",
            market="crypto",
            data_source=data_source,
            mode="live",
            broker="binance",
            account=AccountConfig(currency="USDT", initial_cash=10_000.0),
            instrument_overrides=overrides,
            **extra,
        )

    def test_run_source_that_disagrees_with_the_registry_is_refused(self):
        with pytest.raises(ValueError, match=r"binance_perp.*BTCUSDT.*binance_spot"):
            self._cfg(data_source="binance_perp")

    def test_source_override_alone_is_refused_naming_the_routing_fields(self):
        with pytest.raises(ValueError, match=r"instrument_type.*venue_symbol"):
            self._cfg(
                data_source="binance_perp",
                overrides={"BTCUSDT": {"data_source": "binance_perp"}},
            )

    @pytest.mark.parametrize(
        ("route", "inherited"),
        [
            (
                {"data_source": "binance_perp", "instrument_type": "contract_perpetual"},
                "venue_symbol='BTC/USDT'",
            ),
            (
                {"data_source": "binance_perp", "venue_symbol": "BTC/USDT:USDT"},
                "instrument_type='spot'",
            ),
            ({"instrument_type": "contract_perpetual"}, "data_source='binance_spot'"),
            ({"venue_symbol": "BTC/USDT:USDT"}, "data_source='binance_spot'"),
            (
                {"instrument_type": "contract_perpetual", "venue_symbol": "BTC/USDT:USDT"},
                "data_source='binance_spot'",
            ),
            # Restating the registered source does not make the rest explicit.
            (
                {"data_source": "binance_spot", "instrument_type": "contract_perpetual"},
                "venue_symbol='BTC/USDT'",
            ),
        ],
    )
    def test_partial_route_change_is_refused_naming_what_it_inherits(self, route, inherited):
        with pytest.raises(ValueError, match=rf"inherits its registered [^;]*{inherited}"):
            self._cfg(data_source="multi", overrides={"BTCUSDT": route})

    def test_adapter_change_alone_is_refused_naming_the_inherited_source(self):
        # The adapter fetches the bars and data_source labels them, so moving
        # the fetch to another adapter under the registered label is refused.
        with pytest.raises(
            ValueError,
            match=r"data_adapter='ibkr' but inherits its registered data_source='binance_spot'",
        ):
            self._cfg(
                data_source="binance_spot",
                overrides={"BTCUSDT": {"data_adapter": "ibkr", "security_type": "STK"}},
            )

    def test_adapter_change_with_the_full_route_stated_is_accepted(self):
        config = self._cfg(
            data_source="binance_spot",
            overrides={
                "BTCUSDT": {
                    "data_adapter": "replay",
                    "data_source": "binance_spot",
                    "instrument_type": "spot",
                    "venue_symbol": "BTC/USDT",
                }
            },
        )

        assert resolve_symbol(config, "BTCUSDT").data_adapter == "replay"

    def test_symbol_cannot_take_multi_as_its_own_source(self):
        with pytest.raises(ValueError, match=r"\['data_source'\]='multi' names no source"):
            self._cfg(
                data_source="multi",
                overrides={
                    "BTCUSDT": {
                        "data_source": "multi",
                        "instrument_type": "spot",
                        "venue_symbol": "BTC/USDT",
                    }
                },
            )

    def test_full_route_override_trades_the_perpetual(self):
        config = self._cfg(
            data_source="binance_perp",
            overrides={
                "BTCUSDT": {
                    "data_source": "binance_perp",
                    "instrument_type": "contract_perpetual",
                    "venue_symbol": "BTC/USDT:USDT",
                    "margin": FULL_MARGIN_DECLARATION,
                }
            },
        )

        info = resolve_symbol(config, "BTCUSDT")

        assert info.data_source == "binance_perp"
        assert info.instrument_type == "contract_perpetual"
        assert info.venue_symbol == "BTC/USDT:USDT"
        assert info.can_short is True

    def test_restating_the_registered_source_needs_no_routing_fields(self):
        config = self._cfg(
            data_source="binance_spot",
            overrides={"BTCUSDT": {"data_source": "binance_spot"}},
        )

        assert resolve_symbol(config, "BTCUSDT").venue_symbol == "BTC/USDT"

    def test_mixed_run_declares_multi(self):
        config = self._cfg(
            ("BTCUSDT", "BTCUSDT_QUARTERLY"),
            data_source="multi",
            overrides={"BTCUSDT_QUARTERLY": {"margin": FULL_MARGIN_DECLARATION}},
        )

        assert resolve_symbol(config, "BTCUSDT_QUARTERLY").data_source == (
            "binance_futures_continuous"
        )

    def test_unregistered_symbol_still_reads_the_run_source(self):
        config = self._cfg(
            ("BTCUSDTPERP",),
            data_source="binance_perp",
            overrides={
                "BTCUSDTPERP": {
                    "instrument_type": "contract_perpetual",
                    "venue_symbol": "BTC/USDT:USDT",
                    "currency": "USDT",
                    "data_adapter": "crypto",
                    "margin": FULL_MARGIN_DECLARATION,
                }
            },
            symbol_cost_overrides={"BTCUSDTPERP": {"multiplier": 1.0}},
        )

        info = resolve_symbol(config, "BTCUSDTPERP")

        assert info.data_source == "binance_perp"
        assert info.instrument_type == "contract_perpetual"

    def test_unregistered_symbol_routes_its_own_source_in_a_mixed_run(self):
        config = self._cfg(
            ("BTCUSDT", "BTCUSDTPERP"),
            data_source="multi",
            overrides={
                "BTCUSDTPERP": {
                    "data_source": "binance_perp",
                    "instrument_type": "contract_perpetual",
                    "currency": "USDT",
                    "data_adapter": "crypto",
                    "margin": FULL_MARGIN_DECLARATION,
                }
            },
            symbol_cost_overrides={"BTCUSDTPERP": {"multiplier": 1.0}},
        )

        assert resolve_symbol(config, "BTCUSDTPERP").data_source == "binance_perp"

    def test_unregistered_symbol_without_a_source_in_a_mixed_run_is_refused(self):
        with pytest.raises(ValueError, match=r"instrument_overrides\['FOO'\]\['data_source'\]"):
            self._cfg(
                ("BTCUSDT", "FOO"),
                data_source="multi",
                overrides={
                    "FOO": {
                        "instrument_type": "spot",
                        "currency": "USDT",
                        "data_adapter": "crypto",
                    }
                },
            )

    def test_restating_the_registered_order_market_needs_no_source(self):
        config = self._cfg(
            data_source="binance_spot",
            overrides={"BTCUSDT": {"instrument_type": "spot", "venue_symbol": "BTC/USDT"}},
        )

        assert resolve_symbol(config, "BTCUSDT").data_source == "binance_spot"

    def test_order_market_override_with_a_stated_source_is_accepted(self):
        config = self._cfg(
            data_source="binance_spot",
            overrides={
                "BTCUSDT": {
                    "data_source": "binance_spot",
                    "instrument_type": "contract_perpetual",
                    "venue_symbol": "BTC/USDT:USDT",
                    "margin": FULL_MARGIN_DECLARATION,
                }
            },
        )

        info = resolve_symbol(config, "BTCUSDT")

        assert (info.data_source, info.instrument_type) == ("binance_spot", "contract_perpetual")


class TestExecutablePriceIncrement:
    @staticmethod
    def _instrument(price_increment: float | None, *, tick_size: float | None = None):
        return SymbolInfo(
            symbol="TEST",
            market="test",
            data_source="test",
            instrument_type="spot",
            multiplier=1.0,
            data_adapter="test",
            venue_symbol="TEST",
            currency="USD",
            tick_size=tick_size,
            price_increment=price_increment,
        )

    @pytest.mark.parametrize(
        ("increment", "price"),
        [
            (0.01, 100.13),
            (0.25, 100.25),
            (0.0001, 0.1234),
            (0.1, 0.1 + 0.2),
        ],
    )
    def test_accepts_equity_futures_crypto_and_float_boundaries(self, increment, price):
        instrument = self._instrument(increment)

        instrument.validate_order_prices(
            OrderIntent(
                action="long",
                limit_price=price,
                stop_price=price,
                take_profit_price=price,
            )
        )

    def test_canonicalizes_float_representation_to_declared_grid(self):
        assert canonicalize_price_to_increment(0.1 + 0.2, 0.1) == 0.3

    @pytest.mark.parametrize(
        "field_name",
        ["limit_price", "stop_price", "take_profit_price"],
    )
    def test_rejects_half_tick(self, field_name):
        instrument = self._instrument(0.25)

        with pytest.raises(ValueError, match=rf"{field_name}.*price_increment"):
            instrument.validate_order_prices(OrderIntent(action="long", **{field_name: 100.125}))

    def test_cost_tick_is_not_an_authoritative_price_grid(self):
        instrument = self._instrument(None, tick_size=0.25)

        instrument.validate_order_prices(OrderIntent(action="long", limit_price=100.13))
