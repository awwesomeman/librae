"""Tests for market config (single-file, market-level).

multiplier/tick_size are deliberately NOT covered here — they're
per-symbol (see test_symbols.py), not market-level; MarketConfig doesn't
carry them (see librae/config/market_config.py's module docstring for why).
"""

from __future__ import annotations

import pytest
from librae.config.market_config import (
    MarketConfig,
    get_market,
    load_market_configs,
)


@pytest.fixture
def markets() -> dict[str, MarketConfig]:
    return load_market_configs()


class TestLoadMarketConfigs:
    def test_all_three_markets_exist(self, markets):
        assert "crypto" in markets
        assert "tw_futures" in markets
        assert "us_equity" in markets

    def test_crypto_fields(self, markets):
        crypto = markets["crypto"]
        assert crypto.commission_rate == 0.001
        assert crypto.short_sale_margin is None

    def test_tw_futures_fields(self, markets):
        tw = markets["tw_futures"]
        assert tw.min_commission == 0.0
        assert tw.tax_rate == 0.00002
        assert tw.short_sale_margin is None

    def test_us_equity_short_sale_terms_are_reg_t_and_finra(self, markets):
        terms = markets["us_equity"].short_sale_margin
        assert terms.basis == "rate"
        assert [(entry.initial, entry.maintenance) for entry in terms.terms] == [(0.5, 0.3)]

    def test_market_config_is_frozen(self, markets):
        with pytest.raises(AttributeError):
            markets["crypto"].commission_rate = 0.5


class TestGetMarket:
    def test_get_crypto(self):
        market = get_market("crypto")
        assert market.name == "crypto"
        assert market.commission_rate == 0.001

    def test_get_missing_raises(self):
        with pytest.raises(KeyError, match="NONEXISTENT"):
            get_market("NONEXISTENT")
