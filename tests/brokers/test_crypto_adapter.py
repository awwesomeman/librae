"""Tests for CryptoAdapter.

All tests use mocks — no real API calls.
"""

from __future__ import annotations

import re
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from librae.brokers.crypto_adapter import CryptoAdapter, CryptoCredentials, _require_ccxt
from librae.config.symbols import SymbolInfo
from librae.core.cost_model import CostModel
from librae.core.margin import MarginSpec
from librae.live.executor import (
    BrokerUnavailableError,
    LiveExecutor,
    OrderBelowVenueMinimumError,
    OrderRejectedError,
    OrderRequest,
    PositionRequest,
)

from tests.ccxt_standin import PRECISION_MODES, build_crypto_adapter, errors
from tests.crypto_venue import BAR_MS, PAGE, PagedVenue

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _position_request(symbol: str) -> PositionRequest:
    return PositionRequest(
        symbol=symbol,
        venue_symbol=symbol,
        currency="USDT",
        multiplier=1.0,
    )


def test_missing_ccxt_names_install_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "ccxt", None)
    with pytest.raises(ImportError, match="crypto-live"):
        _require_ccxt()


@pytest.fixture
def mock_ccxt_exchange():
    """Return a mock CCXT exchange instance."""
    exchange = MagicMock()
    # Simulate fetch_ohlcv returning 3 candles (ts in ms)
    exchange.fetch_ohlcv.return_value = [
        [1_700_000_000_000, 35000.0, 35500.0, 34800.0, 35200.0, 100.5],
        [1_700_003_600_000, 35200.0, 35800.0, 35100.0, 35600.0, 120.3],
        [1_700_007_200_000, 35600.0, 36000.0, 35400.0, 35900.0, 95.7],
    ]
    exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "base": "BTC",
    }
    return exchange


@pytest.fixture
def readonly_adapter(mock_ccxt_exchange):
    """CryptoAdapter in read-only mode (no API key) with mocked exchange."""
    mock_ccxt_exchange.precisionMode = PRECISION_MODES["TICK_SIZE"]
    return build_crypto_adapter(mock_ccxt_exchange)


@pytest.fixture
def authed_adapter(mock_ccxt_exchange):
    """CryptoAdapter with API key (authenticated mode)."""
    return build_crypto_adapter(mock_ccxt_exchange, api_key="k", api_secret="s")


# ---------------------------------------------------------------------------
# Test 1: fetch_ohlcv returns correct DataFrame format
# ---------------------------------------------------------------------------


def test_fetch_ohlcv_dataframe_format(readonly_adapter, mock_ccxt_exchange):
    df = readonly_adapter.fetch_ohlcv("BTC/USDT", "1h", limit=3)

    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"]
    assert len(df) == 3

    assert pd.api.types.is_datetime64_any_dtype(df["ts"])
    assert df["ts"].dt.tz is not None
    assert str(df["ts"].dt.tz) == "UTC"

    for col in ["open", "high", "low", "close", "volume"]:
        assert pd.api.types.is_numeric_dtype(df[col])

    mock_ccxt_exchange.fetch_ohlcv.assert_called_once_with(
        "BTC/USDT", timeframe="1h", limit=3, since=None
    )


# ---------------------------------------------------------------------------
# Test 2: symbol passthrough (CCXT uses slash format natively)
# ---------------------------------------------------------------------------


def test_symbol_passthrough(readonly_adapter, mock_ccxt_exchange):
    readonly_adapter.fetch_ohlcv("BTC/USDT", "4h", limit=10)
    mock_ccxt_exchange.fetch_ohlcv.assert_called_once_with(
        "BTC/USDT", timeframe="4h", limit=10, since=None
    )

    mock_ccxt_exchange.fetch_ohlcv.reset_mock()
    readonly_adapter.fetch_ohlcv("ETH/USDT", "1d", limit=50)
    mock_ccxt_exchange.fetch_ohlcv.assert_called_once_with(
        "ETH/USDT", timeframe="1d", limit=50, since=None
    )


# ---------------------------------------------------------------------------
# Test 2b: fetch_funding_rate_history returns [ts, funding_rate]
# ---------------------------------------------------------------------------


def test_fetch_funding_rate_history_returns_ts_and_rate(readonly_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.fetch_funding_rate_history.return_value = [
        {"timestamp": 1_700_000_000_000, "fundingRate": 0.0001},
        {"timestamp": 1_700_028_800_000, "fundingRate": -0.0002},
    ]

    df = readonly_adapter.fetch_funding_rate_history("BTC/USDT:USDT", limit=2)

    assert list(df.columns) == ["ts", "funding_rate"]
    assert pd.api.types.is_datetime64_any_dtype(df["ts"])
    assert str(df["ts"].dt.tz) == "UTC"
    assert list(df["funding_rate"]) == [0.0001, -0.0002]
    mock_ccxt_exchange.fetch_funding_rate_history.assert_called_once_with(
        "BTC/USDT:USDT", since=None, limit=2
    )


def test_fetch_funding_rate_history_empty(readonly_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.fetch_funding_rate_history.return_value = []

    df = readonly_adapter.fetch_funding_rate_history("BTC/USDT:USDT")

    assert list(df.columns) == ["ts", "funding_rate"]
    assert df.empty


# ---------------------------------------------------------------------------
# History longer than one venue page
# ---------------------------------------------------------------------------


def _paged_adapter(venue: PagedVenue, exchange_id: str = "binanceusdm") -> CryptoAdapter:
    return build_crypto_adapter(venue, exchange_id)


def _ms(ts: pd.Series) -> list[int]:
    return [int(value.timestamp() * 1000) for value in ts]


def test_fetch_ohlcv_pages_back_from_the_newest_bar(monkeypatch, caplog):
    # A None entry makes any import of ccxt raise ImportError, with or without the SDK.
    monkeypatch.setitem(sys.modules, "ccxt", None)
    venue = PagedVenue(monkeypatch, 20_000)

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000)

    assert _ms(df["ts"]) == venue.bar_ts[-9000:]
    # Each page after the first ends just before the oldest bar already held.
    assert venue.ohlcv_calls == [(None, None, PAGE)] + [
        (None, venue.bar_ts[-PAGE * pages] - 1, PAGE) for pages in range(1, 9)
    ]
    assert "requested" not in caplog.text


def test_fetch_ohlcv_returns_the_newest_bars_across_an_outage_wider_than_a_page(monkeypatch):
    venue = PagedVenue(monkeypatch, 20_000)
    venue.bar_ts = venue.bar_ts[:-5000] + venue.bar_ts[-2000:]

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000)

    assert len(df) == 9000
    assert _ms(df["ts"]) == venue.bar_ts[-9000:]


def test_inverse_walk_steps_past_empty_pages_before_listing_and_in_outages(monkeypatch):
    # Listed 4000 bars ago with a 1500-bar outage; the walk starts five pages
    # before listing and every capped page before listing or inside the
    # outage comes back empty.
    venue = PagedVenue(monkeypatch, 4000, inverse=True)
    venue.bar_ts = venue.bar_ts[:500] + venue.bar_ts[2000:]
    since = venue.bar_ts[0] - 5 * PAGE * BAR_MS

    df = _paged_adapter(venue, "binancecoinm").fetch_ohlcv(
        "BTC/USD:BTC", "5m", limit=9000, since=since
    )

    assert _ms(df["ts"]) == venue.bar_ts
    # A whole page per empty step: five before listing, one in the outage,
    # one past the forming bar, plus four pages with bars.
    assert len(venue.ohlcv_calls) == 11


def test_non_binance_pages_send_no_page_limit(monkeypatch):
    venue = PagedVenue(monkeypatch, 20_000)
    adapter = _paged_adapter(venue, "bybit")

    bars = adapter.fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000)
    funding = adapter.fetch_funding_rate_history(
        "BTC/USDT:USDT", limit=None, since=venue.funding_ts[0]
    )

    assert _ms(bars["ts"]) == venue.bar_ts[-9000:]
    assert _ms(funding["ts"]) == venue.funding_ts
    assert {limit for _since, _until, limit in venue.ohlcv_calls} == {None}
    assert {limit for _since, limit in venue.funding_calls} == {None}


def test_fetch_ohlcv_within_one_page_is_a_single_request(monkeypatch):
    venue = PagedVenue(monkeypatch, 20_000)

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=PAGE)

    assert _ms(df["ts"]) == venue.bar_ts[-PAGE:]
    assert venue.ohlcv_calls == [(None, None, PAGE)]


def test_fetch_ohlcv_drops_the_forming_bar_after_assembling_pages(monkeypatch):
    venue = PagedVenue(monkeypatch, 20_000)

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000, drop_incomplete=True)

    assert _ms(df["ts"]) == venue.bar_ts[-9000:-1]


def _candles_at(monkeypatch, now: str, starts: list[str], timeframe: str) -> list[str]:
    """Fetch ``starts`` as the venue's newest candles at ``now``; return what survives."""
    monkeypatch.setattr(
        "librae.brokers.base.datetime",
        SimpleNamespace(now=lambda tz: pd.Timestamp(now).to_pydatetime()),
    )
    exchange = MagicMock()
    exchange.fetch_ohlcv.return_value = [
        [pd.Timestamp(start).value // 1_000_000, 1.0, 1.0, 1.0, 1.0, 1.0] for start in starts
    ]
    df = build_crypto_adapter(exchange).fetch_ohlcv(
        "BTC/USDT:USDT", timeframe, limit=len(starts), drop_incomplete=True
    )
    return [ts.isoformat() for ts in df["ts"]]


@pytest.mark.parametrize(
    ("now", "starts", "kept"),
    [
        pytest.param(
            "2026-09-21T00:12:30Z",
            ["2026-09-21T00:05Z", "2026-09-21T00:10Z"],
            ["2026-09-21T00:05:00+00:00"],
            id="forming candle",
        ),
        pytest.param(
            "2026-09-21T00:15:00.5Z",
            ["2026-09-21T00:05Z", "2026-09-21T00:10Z"],
            ["2026-09-21T00:05:00+00:00"],
            id="closed here, but the venue has no later candle yet",
        ),
        pytest.param(
            "2026-09-21T00:15:00.5Z",
            ["2026-09-21T00:10Z", "2026-09-21T00:15Z"],
            ["2026-09-21T00:10:00+00:00"],
            id="a later candle shows the one before it closed",
        ),
        pytest.param(
            "2026-09-21T00:20:00Z",
            ["2026-09-21T00:05Z", "2026-09-21T00:10Z"],
            ["2026-09-21T00:05:00+00:00", "2026-09-21T00:10:00+00:00"],
            id="no candle for a whole period after it",
        ),
    ],
)
def test_drop_incomplete_holds_back_the_venues_current_candle(monkeypatch, now, starts, kept):
    """A venue can still be filling a candle whose close has passed on this
    host: sims recorded such candles with less volume than the venue's final
    bar. Only a later candle, or a whole period without one, shows it closed."""
    assert _candles_at(monkeypatch, now, starts, "5m") == kept


@pytest.mark.parametrize(
    ("now", "kept"),
    [
        ("2026-11-01T00:00:01Z", ["2026-09-01T00:00:00+00:00"]),
        ("2026-12-01T00:00:00Z", ["2026-09-01T00:00:00+00:00", "2026-10-01T00:00:00+00:00"]),
    ],
)
def test_drop_incomplete_counts_a_monthly_period_in_calendar_months(monkeypatch, now, kept):
    assert _candles_at(monkeypatch, now, ["2026-09-01T00:00Z", "2026-10-01T00:00Z"], "1M") == kept


def test_fetch_ohlcv_warns_when_the_venue_has_less_history(monkeypatch, caplog):
    venue = PagedVenue(monkeypatch, 2500)

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000)

    assert _ms(df["ts"]) == venue.bar_ts
    assert len(venue.ohlcv_calls) == 4
    assert "returned 2500 bars (requested 9000)" in caplog.text


def test_fetch_ohlcv_pages_forward_from_since(monkeypatch):
    venue = PagedVenue(monkeypatch, 20_000)
    since = venue.bar_ts[100]

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=2500, since=since)

    assert _ms(df["ts"]) == venue.bar_ts[100:2600]
    assert [call[0] for call in venue.ohlcv_calls] == [
        since,
        venue.bar_ts[1099] + 1,
        venue.bar_ts[2099] + 1,
    ]


@pytest.mark.parametrize("from_since", [False, True])
def test_fetch_ohlcv_stops_when_the_venue_ignores_the_cursor(monkeypatch, from_since):
    venue = PagedVenue(monkeypatch, 20_000)
    newest = [[ts, 1.0, 1.0, 1.0, 1.0, 1.0] for ts in venue.bar_ts[-PAGE:]]
    venue.fetch_ohlcv = MagicMock(return_value=newest)
    since = venue.bar_ts[-9000] if from_since else None

    df = _paged_adapter(venue).fetch_ohlcv("BTC/USDT:USDT", "5m", limit=9000, since=since)

    assert _ms(df["ts"]) == venue.bar_ts[-PAGE:]
    assert venue.fetch_ohlcv.call_count == 2


def test_funding_since_walks_every_settlement_to_now_in_pages(monkeypatch):
    venue = PagedVenue(monkeypatch, 10, funding_days=400)
    since = venue.funding_ts[0] - 1

    df = _paged_adapter(venue).fetch_funding_rate_history("BTC/USDT:USDT", limit=None, since=since)

    assert _ms(df["ts"]) == venue.funding_ts
    assert len(venue.funding_ts) > PAGE
    assert venue.funding_calls == [
        (since, PAGE),
        (venue.funding_ts[PAGE - 1] + 1, PAGE),
        (venue.funding_ts[-1] + 1, PAGE),
    ]


def test_funding_since_keeps_its_limit_as_a_cap(monkeypatch):
    venue = PagedVenue(monkeypatch, 10, funding_days=400)

    df = _paged_adapter(venue).fetch_funding_rate_history(
        "BTC/USDT:USDT", limit=2, since=venue.funding_ts[5]
    )

    assert _ms(df["ts"]) == venue.funding_ts[5:7]
    assert venue.funding_calls == [(venue.funding_ts[5], 2)]


# ---------------------------------------------------------------------------
# Test 3: read-only mode raises NotImplementedError on place_order
# ---------------------------------------------------------------------------


def test_readonly_place_order_raises(readonly_adapter):
    signal = {
        "market": "CRYPTO",
        "symbol": "BTC/USDT",
        "side": "buy",
        "quantity": 0.01,
        "order_type": "market",
    }
    with pytest.raises(OrderRejectedError, match="read-only") as raised:
        readonly_adapter.place_order(signal)

    assert raised.value.account_fault is True
    assert isinstance(raised.value.__cause__, NotImplementedError)


def test_readonly_get_position_raises(readonly_adapter):
    with pytest.raises(NotImplementedError, match="read-only"):
        readonly_adapter.get_position(_position_request("BTC/USDT"))


def test_readonly_get_balance_raises(readonly_adapter):
    with pytest.raises(NotImplementedError, match="read-only"):
        readonly_adapter.get_balance("USDT")


# ---------------------------------------------------------------------------
# Test 3b: get_balance
# ---------------------------------------------------------------------------


def test_authed_get_balance_parses_free_used_total(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.fetch_balance.return_value = {
        "USDT": {"free": 900.0, "used": 100.0, "total": 1000.0},
        "info": {},
    }
    balance = authed_adapter.get_balance("USDT")
    assert balance == {"free": 900.0, "used": 100.0, "total": 1000.0}


def test_get_balance_missing_currency_returns_zeros(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.fetch_balance.return_value = {
        "BTC": {"free": 1.0, "used": 0.0, "total": 1.0}
    }
    balance = authed_adapter.get_balance("USDT")
    assert balance == {"free": 0.0, "used": 0.0, "total": 0.0}


def test_spot_position_uses_inventory_balance(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "base": "BTC",
    }
    mock_ccxt_exchange.fetch_balance.return_value = {
        "BTC": {"free": 0.7, "used": 0.3, "total": 1.0}
    }

    position = authed_adapter.get_position(_position_request("BTC/USDT"))

    assert position == {
        "symbol": "BTC/USDT",
        "size": 1.0,
        "avg_price": None,
        "unrealized_pnl": 0.0,
    }
    mock_ccxt_exchange.fetch_positions.assert_not_called()


def test_spot_position_rejects_incomplete_inventory_balance(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "base": "BTC",
    }
    mock_ccxt_exchange.fetch_balance.return_value = {"BTC": {"free": 0.7}}

    with pytest.raises(ValueError, match="missing total and free/used"):
        authed_adapter.get_position(_position_request("BTC/USDT"))


def test_derivative_short_position_has_negative_size(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT:USDT",
        "type": "swap",
        "spot": False,
    }
    mock_ccxt_exchange.fetch_positions.return_value = [
        {
            "symbol": "BTC/USDT:USDT",
            "contracts": 2.0,
            "side": "short",
            "entryPrice": 50_000.0,
        }
    ]

    position = authed_adapter.get_position(_position_request("BTC/USDT:USDT"))

    assert position["size"] == -2.0
    assert position["avg_price"] == 50_000.0


def test_exact_delivery_future_uses_ccxt_native_contract_symbol(
    authed_adapter,
    mock_ccxt_exchange,
):
    venue_symbol = "BTC/USDT:USDT-260925"
    mock_ccxt_exchange.market.return_value = {
        "symbol": venue_symbol,
        "type": "future",
        "spot": False,
        "expiry": pd.Timestamp("2026-09-25", tz="UTC").timestamp() * 1000,
    }
    mock_ccxt_exchange.fetch_positions.return_value = [
        {
            "symbol": venue_symbol,
            "contracts": 2.0,
            "side": "long",
            "entryPrice": 50_000.0,
        }
    ]
    request = PositionRequest(
        symbol="BTCUSDT_202609",
        venue_symbol=venue_symbol,
        currency="USDT",
        multiplier=1.0,
        contract_month="202609",
    )

    position = authed_adapter.get_position(request)

    assert position["symbol"] == "BTCUSDT_202609"
    mock_ccxt_exchange.market.assert_called_with(venue_symbol)
    mock_ccxt_exchange.fetch_positions.assert_called_once_with([venue_symbol])


def test_exact_delivery_future_rejects_ccxt_expiry_mismatch(
    authed_adapter,
    mock_ccxt_exchange,
):
    venue_symbol = "BTC/USDT:USDT-261225"
    mock_ccxt_exchange.market.return_value = {
        "symbol": venue_symbol,
        "type": "future",
        "future": True,
        "expiry": pd.Timestamp("2026-12-25", tz="UTC").timestamp() * 1000,
    }

    with pytest.raises(ValueError, match="contract month mismatch"):
        authed_adapter.get_position(
            PositionRequest(
                symbol="BTCUSDT_202609",
                venue_symbol=venue_symbol,
                currency="USDT",
                multiplier=1.0,
                contract_month="202609",
            )
        )


def test_crypto_adapter_rejects_ordering_continuous_alias(
    authed_adapter,
    mock_ccxt_exchange,
):
    with pytest.raises(ValueError, match="does not order continuous aliases"):
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "quantity": 1.0,
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "open",
                "continuous_alias": True,
            }
        )


def test_zero_derivative_position_does_not_require_nonexistent_entry_facts(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT:USDT",
        "type": "swap",
        "spot": False,
    }
    mock_ccxt_exchange.fetch_positions.return_value = [
        {"symbol": "BTC/USDT:USDT", "contracts": 0.0, "side": None}
    ]

    position = authed_adapter.get_position(_position_request("BTC/USDT:USDT"))

    assert position == {
        "symbol": "BTC/USDT:USDT",
        "size": 0.0,
        "avg_price": 0.0,
        "unrealized_pnl": 0.0,
    }


@pytest.mark.parametrize(
    ("position", "message"),
    [
        ({"symbol": "BTC/USDT:USDT", "side": "long", "entryPrice": 50_000.0}, "contracts"),
        (
            {
                "symbol": "BTC/USDT:USDT",
                "contracts": 2.0,
                "side": "net",
                "entryPrice": 50_000.0,
            },
            "unsupported side",
        ),
        (
            {"symbol": "BTC/USDT:USDT", "contracts": 2.0, "side": "long"},
            "entryPrice",
        ),
    ],
)
def test_derivative_position_rejects_missing_or_ambiguous_facts(
    authed_adapter,
    mock_ccxt_exchange,
    position,
    message,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT:USDT",
        "type": "swap",
        "spot": False,
    }
    mock_ccxt_exchange.fetch_positions.return_value = [position]

    with pytest.raises(ValueError, match=message):
        authed_adapter.get_position(_position_request("BTC/USDT:USDT"))


# ---------------------------------------------------------------------------
# Test 4: authed adapter can call place_order
# ---------------------------------------------------------------------------


def test_prepare_order_applies_precision_and_limits(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "contractSize": 1.0,
        "limits": {
            "amount": {"min": 0.001, "max": 10.0},
            "price": {"min": 1.0, "max": None},
            "cost": {"min": 10.0, "max": None},
        },
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "0.123"
    mock_ccxt_exchange.price_to_precision.return_value = "100.12"

    prepared = authed_adapter.prepare_order(
        {
            "symbol": "BTC/USDT",
            "side": "buy",
            "quantity": 0.12345,
            "order_type": "limit",
            "time_in_force": "day",
            "price": 100.123,
            "position_effect": "open",
        }
    )

    assert prepared["quantity"] == 0.123
    assert prepared["price"] == 100.12


def test_live_executor_accepts_ccxt_owned_decimal_price_normalization(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"
    mock_ccxt_exchange.price_to_precision.return_value = "100.12"
    instrument = SymbolInfo(
        symbol="BTCUSDT",
        market="crypto",
        data_source="binance",
        instrument_type="spot",
        multiplier=1.0,
        data_adapter="crypto",
        venue_symbol="BTC/USDT",
        currency="USDT",
    )
    executor = LiveExecutor(
        CostModel.zero(),
        simulation=False,
        order_adapter=authed_adapter,
        instruments={"BTCUSDT": instrument},
    )

    prepared = executor.prepare_order(
        OrderRequest(
            client_order_id="crypto-limit-1",
            symbol="BTCUSDT",
            venue_symbol="BTC/USDT",
            side="buy",
            quantity=1.0,
            order_type="limit",
            limit_price=100.123,
            submitted_at=pd.Timestamp("2026-09-08T00:00:00Z").to_pydatetime(),
        ),
        reference_price=100.0,
    )

    assert prepared.limit_price == 100.12


def test_live_executor_rejects_ccxt_change_to_authoritative_price(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"
    mock_ccxt_exchange.price_to_precision.return_value = "100.11"
    instrument = SymbolInfo(
        symbol="BTCUSDT",
        market="crypto",
        data_source="binance",
        instrument_type="spot",
        multiplier=1.0,
        data_adapter="crypto",
        venue_symbol="BTC/USDT",
        currency="USDT",
        price_increment=0.01,
    )
    executor = LiveExecutor(
        CostModel.zero(),
        simulation=False,
        order_adapter=authed_adapter,
        instruments={"BTCUSDT": instrument},
    )

    with pytest.raises(ValueError, match="authoritative"):
        executor.prepare_order(
            OrderRequest(
                client_order_id="crypto-limit-2",
                symbol="BTCUSDT",
                venue_symbol="BTC/USDT",
                side="buy",
                quantity=1.0,
                order_type="limit",
                limit_price=100.12,
                submitted_at=pd.Timestamp("2026-09-08T00:00:00Z").to_pydatetime(),
            ),
            reference_price=100.0,
        )


def test_live_executor_accepts_equivalent_ccxt_fixed_increment_representation(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"
    mock_ccxt_exchange.price_to_precision.return_value = "0.3"
    instrument = SymbolInfo(
        symbol="BTCUSDT",
        market="crypto",
        data_source="binance",
        instrument_type="spot",
        multiplier=1.0,
        data_adapter="crypto",
        venue_symbol="BTC/USDT",
        currency="USDT",
        price_increment=0.1,
    )
    executor = LiveExecutor(
        CostModel.zero(),
        simulation=False,
        order_adapter=authed_adapter,
        instruments={"BTCUSDT": instrument},
    )

    prepared = executor.prepare_order(
        OrderRequest(
            client_order_id="crypto-limit-float-boundary",
            symbol="BTCUSDT",
            venue_symbol="BTC/USDT",
            side="buy",
            quantity=1.0,
            order_type="limit",
            limit_price=0.1 + 0.2,
            submitted_at=pd.Timestamp("2026-09-08T00:00:00Z").to_pydatetime(),
        ),
        reference_price=0.3,
    )

    assert prepared.limit_price == 0.3


def test_prepare_order_rejects_raw_market_id_route(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
    }

    with pytest.raises(ValueError, match="CCXT unified symbol 'BTC/USDT'"):
        authed_adapter.prepare_order(
            {
                "symbol": "BTCUSDT",
                "side": "buy",
                "quantity": 1.0,
                "order_type": "market",
                "time_in_force": "day",
                "position_effect": "open",
            }
        )


def test_prepare_order_rejects_spot_short_open(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "0.1"

    with pytest.raises(ValueError, match="cannot open a short"):
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT",
                "side": "sell",
                "quantity": 0.1,
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "open",
                "reference_price": 50_000.0,
            }
        )


@pytest.mark.parametrize(
    ("limits", "quantity"),
    [
        ({"amount": {"min": 0.001, "max": None}}, "0.0001"),
        ({"cost": {"min": 10.0, "max": None}}, "0.0001"),
    ],
    ids=["amount", "notional"],
)
def test_prepare_order_types_a_below_minimum_rejection(
    authed_adapter, mock_ccxt_exchange, limits, quantity
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": limits,
    }
    mock_ccxt_exchange.amount_to_precision.return_value = quantity

    with pytest.raises(OrderBelowVenueMinimumError, match="below minimum"):
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT",
                "side": "sell",
                "quantity": float(quantity),
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "close",
                "reference_price": 50_000.0,
            }
        )


@pytest.mark.parametrize(
    "limits",
    [{"amount": {"min": None, "max": 0.01}}, {"cost": {"min": None, "max": 10.0}}],
    ids=["amount", "notional"],
)
def test_prepare_order_keeps_a_maximum_rejection_untyped(
    authed_adapter, mock_ccxt_exchange, limits
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": limits,
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"

    with pytest.raises(ValueError, match="exceeds maximum") as raised:
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT",
                "side": "sell",
                "quantity": 1.0,
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "close",
                "reference_price": 50_000.0,
            }
        )
    assert not isinstance(raised.value, OrderBelowVenueMinimumError)


def test_prepare_order_keeps_a_price_below_the_band_untyped(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {"price": {"min": 10.0, "max": None}},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"
    mock_ccxt_exchange.price_to_precision.return_value = "5"

    with pytest.raises(ValueError, match=r"price 5\.0 is below minimum") as raised:
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT",
                "side": "sell",
                "quantity": 1.0,
                "order_type": "limit",
                "price": 5.0,
                "time_in_force": "day",
                "position_effect": "close",
            }
        )
    assert not isinstance(raised.value, OrderBelowVenueMinimumError)


_DUST_SIGNAL = {
    "symbol": "BTC/USDT",
    "side": "sell",
    "quantity": 0.0004,
    "order_type": "market",
    "time_in_force": "ioc",
    "position_effect": "close",
    "reference_price": 50_000.0,
}


def test_prepare_order_types_an_amount_rounding_to_zero(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.amount_to_precision.return_value = "0"

    with pytest.raises(OrderBelowVenueMinimumError, match="rounds to zero"):
        authed_adapter.prepare_order(dict(_DUST_SIGNAL))


def test_prepare_order_types_ccxts_zero_precision_refusal(authed_adapter, mock_ccxt_exchange):
    # ccxt's amount_to_precision raises exactly InvalidOrder when the amount
    # truncates to zero instead of returning "0".
    mock_ccxt_exchange.amount_to_precision.side_effect = errors.InvalidOrder(
        "binance amount of BTC/USDT must be greater than minimum amount precision of 0.001"
    )

    with pytest.raises(OrderBelowVenueMinimumError, match="minimum amount precision"):
        authed_adapter.prepare_order(dict(_DUST_SIGNAL))


def test_prepare_order_keeps_other_precision_errors_untyped(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.amount_to_precision.side_effect = errors.ContractUnavailable("delisted")

    with pytest.raises(errors.ContractUnavailable):
        authed_adapter.prepare_order(dict(_DUST_SIGNAL))


def test_live_executor_keeps_the_below_minimum_type(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT",
        "type": "spot",
        "spot": True,
        "limits": {"cost": {"min": 10.0, "max": None}},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "0.0001"
    executor = LiveExecutor(CostModel.zero(), simulation=False, order_adapter=authed_adapter)

    with pytest.raises(OrderBelowVenueMinimumError, match="BTCUSDT order preparation failed"):
        executor.prepare_order(
            OrderRequest(
                client_order_id="dust-1",
                symbol="BTCUSDT",
                venue_symbol="BTC/USDT",
                side="sell",
                quantity=0.0001,
                order_type="market",
                submitted_at=pd.Timestamp("2025-01-01", tz="UTC").to_pydatetime(),
                position_effect="close",
            ),
            reference_price=50_000.0,
        )


def test_prepare_order_requires_derivative_contract_size(
    authed_adapter,
    mock_ccxt_exchange,
):
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT:USDT",
        "type": "swap",
        "contract": True,
        "spot": False,
        "limits": {},
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "1"

    with pytest.raises(ValueError, match="contractSize"):
        authed_adapter.prepare_order(
            {
                "symbol": "BTC/USDT:USDT",
                "side": "sell",
                "quantity": 1.0,
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "open",
                "reference_price": 50_000.0,
            }
        )


def test_authed_adapter_place_order(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}
    signal = {
        "symbol": "BTC/USDT",
        "side": "buy",
        "quantity": 0.01,
        "order_type": "market",
        "time_in_force": "ioc",
        "position_effect": "open",
    }
    result = authed_adapter.place_order(signal)
    assert result["id"] == "ord_1"
    mock_ccxt_exchange.create_order.assert_called_once()


@pytest.mark.parametrize(
    ("time_in_force", "expected"),
    [("day", "GTC"), ("gtc", "GTC"), ("ioc", "IOC"), ("fok", "FOK")],
)
def test_place_order_maps_time_in_force(
    authed_adapter, mock_ccxt_exchange, time_in_force, expected
):
    """'day' has no ccxt equivalent on a 24/7 market, so it maps to GTC."""
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}
    authed_adapter.place_order(
        {
            "symbol": "BTC/USDT",
            "side": "buy",
            "quantity": 0.01,
            "order_type": "limit",
            "price": 50_000.0,
            "time_in_force": time_in_force,
            "position_effect": "open",
        }
    )
    assert mock_ccxt_exchange.create_order.call_args.kwargs["params"]["timeInForce"] == expected


def test_market_order_sends_no_time_in_force(authed_adapter, mock_ccxt_exchange):
    """Binance rejects timeInForce on a MARKET order; the order is IOC by
    construction, so there is nothing to send."""
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}

    authed_adapter.place_order(
        {
            "symbol": "BTC/USDT",
            "side": "buy",
            "quantity": 0.01,
            "order_type": "market",
            "time_in_force": "ioc",
            "position_effect": "open",
        }
    )

    assert "timeInForce" not in mock_ccxt_exchange.create_order.call_args.kwargs["params"]


@pytest.mark.parametrize("time_in_force", ["day", "gtc", "fok"])
def test_market_order_refuses_a_lifetime_the_venue_cannot_express(
    authed_adapter, mock_ccxt_exchange, time_in_force
):
    with pytest.raises(OrderRejectedError, match="binance does not support") as raised:
        authed_adapter.place_order(
            {
                "symbol": "BTC/USDT",
                "side": "buy",
                "quantity": 0.01,
                "order_type": "market",
                "time_in_force": time_in_force,
                "position_effect": "open",
            }
        )

    assert isinstance(raised.value.__cause__, ValueError)
    mock_ccxt_exchange.create_order.assert_not_called()


def test_place_order_forwards_client_order_id(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}
    signal = {
        "symbol": "BTC/USDT",
        "side": "buy",
        "quantity": 0.01,
        "order_type": "market",
        "time_in_force": "ioc",
        "position_effect": "open",
        "client_order_id": "strat-BTCUSDT-open-20260101T000000",
    }
    authed_adapter.place_order(signal)
    assert (
        mock_ccxt_exchange.create_order.call_args.kwargs["params"]["clientOrderId"]
        == "strat-BTCUSDT-open-20260101T000000"
    )


def test_place_order_without_client_order_id_omits_param(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}
    signal = {
        "symbol": "BTC/USDT",
        "side": "buy",
        "quantity": 0.01,
        "order_type": "market",
        "time_in_force": "ioc",
        "position_effect": "open",
    }
    authed_adapter.place_order(signal)
    assert "clientOrderId" not in mock_ccxt_exchange.create_order.call_args.kwargs["params"]


_SWAP = {"symbol": "BTC/USDT:USDT", "type": "swap", "swap": True, "contract": True}
_DELIVERY = {
    "symbol": "BTC/USDT:USDT-260925",
    "type": "future",
    "future": True,
    "contract": True,
    "expiry": pd.Timestamp("2026-09-25", tz="UTC").timestamp() * 1000,
}
_SPOT = {"symbol": "BTC/USDT", "type": "spot", "spot": True}


@pytest.mark.parametrize(
    ("market", "contract_month", "position_effect", "reduce_only"),
    [
        (_SWAP, None, "close", True),
        (_SWAP, None, "reduce", True),
        (_SWAP, None, "open", False),
        (_SWAP, None, "add", False),
        (_DELIVERY, "202609", "close", True),
        (_DELIVERY, "202609", "reduce", True),
        (_DELIVERY, "202609", "open", False),
        (_SPOT, None, "close", False),
        (_SPOT, None, "reduce", False),
    ],
)
def test_place_order_sends_contract_exits_reduce_only(
    authed_adapter, mock_ccxt_exchange, market, contract_month, position_effect, reduce_only
):
    """A stale local book must not let a derivative exit open opposite exposure."""
    mock_ccxt_exchange.market.return_value = market
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}
    signal = {
        "symbol": market["symbol"],
        "side": "sell",
        "quantity": 0.01,
        "order_type": "market",
        "time_in_force": "ioc",
        "position_effect": position_effect,
    }
    if contract_month is not None:
        signal["contract_month"] = contract_month

    authed_adapter.place_order(signal)

    params = mock_ccxt_exchange.create_order.call_args.kwargs["params"]
    if reduce_only:
        assert params["reduceOnly"] is True
    else:
        assert "reduceOnly" not in params


def test_place_order_backfills_missing_fee_from_trades(authed_adapter, mock_ccxt_exchange):
    # binanceusdm's create_order()/fetchOrder() never include fee, unlike
    # spot; commission is only available per-fill via fetch_my_trades().
    mock_ccxt_exchange.market.return_value = {
        "symbol": "BTC/USDT:USDT",
        "type": "swap",
        "swap": True,
    }
    mock_ccxt_exchange.create_order.return_value = {
        "id": "ord_1",
        "status": "closed",
        "filled": 0.01,
    }
    mock_ccxt_exchange.has = {"fetchMyTrades": True}
    mock_ccxt_exchange.fetch_my_trades.return_value = [
        {"order": "ord_1", "fee": {"currency": "USDT", "cost": 0.05}},
    ]

    result = authed_adapter.place_order(
        {
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "quantity": 0.01,
            "order_type": "market",
            "time_in_force": "ioc",
            "position_effect": "open",
        }
    )

    assert result["fees"] == [{"currency": "USDT", "cost": 0.05}]
    mock_ccxt_exchange.fetch_my_trades.assert_called_once_with(
        "BTC/USDT:USDT", params={"orderId": "ord_1"}
    )


def test_place_order_skips_backfill_when_fee_already_present(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {
        "id": "ord_1",
        "status": "closed",
        "filled": 0.01,
        "fee": {"currency": "USDT", "cost": 0.05},
    }
    mock_ccxt_exchange.has = {"fetchMyTrades": True}

    authed_adapter.place_order(
        {
            "symbol": "BTC/USDT",
            "side": "buy",
            "quantity": 0.01,
            "order_type": "market",
            "time_in_force": "ioc",
            "position_effect": "open",
        }
    )

    mock_ccxt_exchange.fetch_my_trades.assert_not_called()


def test_place_order_skips_backfill_when_unfilled(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open", "filled": 0}
    mock_ccxt_exchange.has = {"fetchMyTrades": True}

    authed_adapter.place_order(
        {
            "symbol": "BTC/USDT",
            "side": "buy",
            "quantity": 0.01,
            "order_type": "market",
            "time_in_force": "ioc",
            "position_effect": "open",
        }
    )

    mock_ccxt_exchange.fetch_my_trades.assert_not_called()


_MARKET_BUY = {
    "symbol": "BTC/USDT",
    "side": "buy",
    "quantity": 0.01,
    "order_type": "market",
    "time_in_force": "ioc",
    "position_effect": "open",
}


@pytest.mark.parametrize(
    ("error_name", "account_fault"),
    [
        ("InvalidOrder", False),
        ("OrderImmediatelyFillable", False),
        ("OrderNotFillable", False),
        ("ContractUnavailable", False),
        ("InsufficientFunds", False),
        ("BadRequest", False),
        ("BadSymbol", False),
        ("OperationRejected", False),
        ("MarketClosed", False),
        ("NotSupported", False),
        ("ArgumentsRequired", False),
        ("AuthenticationError", True),
        ("AccountSuspended", True),
        ("PermissionDenied", True),
        ("AccountNotEnabled", True),
        ("RestrictedLocation", True),
        ("ManualInteractionNeeded", True),
        ("InvalidNonce", True),
    ],
)
def test_place_order_classifies_definite_venue_refusals(
    authed_adapter, mock_ccxt_exchange, error_name, account_fault
):
    original = getattr(errors, error_name)(
        'binance {"code":-2022,"msg":"ReduceOnly Order is rejected."}'
    )
    mock_ccxt_exchange.create_order.side_effect = original

    with pytest.raises(OrderRejectedError) as raised:
        authed_adapter.place_order(dict(_MARKET_BUY))

    assert raised.value.__cause__ is original
    assert "ReduceOnly Order is rejected." in str(raised.value)
    assert raised.value.account_fault is account_fault


@pytest.mark.parametrize(
    "error_name",
    [
        # The outcome is unknown: the request may have reached the venue.
        "NetworkError",
        "RequestTimeout",
        "ExchangeNotAvailable",
        "OperationFailed",
        "BadResponse",
        "ExchangeError",
        # Not a refusal to create this order.
        "OrderNotFound",
        "OrderNotCached",
        # An order with this client id may already exist; lookup resolves it.
        "DuplicateOrderId",
        # Subclasses of a mapped class that are not placement refusals.
        "ChecksumError",
        "NoChange",
    ],
)
def test_place_order_leaves_unknown_outcomes_unclassified(
    authed_adapter, mock_ccxt_exchange, error_name
):
    mock_ccxt_exchange.create_order.side_effect = getattr(errors, error_name)("?")

    with pytest.raises(getattr(errors, error_name)) as raised:
        authed_adapter.place_order(dict(_MARKET_BUY))

    assert not isinstance(raised.value, OrderRejectedError)


def _raise(error: Exception):
    def raise_error(*_args, **_kwargs):
        raise error

    return raise_error


@pytest.mark.parametrize(
    ("step", "account_fault"),
    [
        ("load_markets:NetworkError", False),
        ("load_markets:AuthenticationError", True),
        ("market:BadSymbol", False),
        ("signal", False),
        ("contract", False),
    ],
)
def test_place_order_refuses_every_failure_before_sending(
    authed_adapter, mock_ccxt_exchange, step, account_fault
):
    signal = dict(_MARKET_BUY)
    if step == "signal":
        signal["quantity"] = -1.0
    elif step == "contract":
        signal["contract_month"] = "202612"
    else:
        method, error_name = step.split(":")
        error = getattr(errors, error_name)("x")
        getattr(mock_ccxt_exchange, method).side_effect = _raise(error)

    with pytest.raises(OrderRejectedError, match="BTC/USDT not sent") as raised:
        authed_adapter.place_order(signal)

    assert raised.value.__cause__ is not None
    assert raised.value.account_fault is account_fault
    mock_ccxt_exchange.create_order.assert_not_called()


def test_place_order_does_not_classify_a_failure_after_creation(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "closed", "filled": 1}
    mock_ccxt_exchange.has = {"fetchMyTrades": True}
    mock_ccxt_exchange.fetch_my_trades.side_effect = errors.BadRequest("bad fee lookup")

    with pytest.raises(errors.BadRequest) as raised:
        authed_adapter.place_order(dict(_MARKET_BUY))

    assert not isinstance(raised.value, OrderRejectedError)


def test_find_order_uses_client_id_across_order_history(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.has = {"fetchOrders": True}
    mock_ccxt_exchange.fetch_orders.return_value = [
        {"id": "other", "clientOrderId": "other"},
        {"id": "ord_1", "clientOrderId": "strategy-1"},
    ]

    result = authed_adapter.find_order("strategy-1", "BTC/USDT")

    assert result == {"id": "ord_1", "clientOrderId": "strategy-1"}
    mock_ccxt_exchange.fetch_orders.assert_called_once_with("BTC/USDT")


_CLASSIFIED_READS = {
    "get_position": ("fetch_balance", lambda a: a.get_position(_position_request("BTC/USDT"))),
    "list_open_orders": ("fetch_open_orders", lambda a: a.list_open_orders("BTC/USDT")),
    "get_balance": ("fetch_balance", lambda a: a.get_balance("USDT")),
    "get_order": ("fetch_order", lambda a: a.get_order("ord_1", "BTC/USDT")),
    "find_order": ("fetch_orders", lambda a: a.find_order("strategy-1", "BTC/USDT")),
}


@pytest.mark.parametrize("read", sorted(_CLASSIFIED_READS))
@pytest.mark.parametrize(
    "error_name",
    [
        "NetworkError",
        "RequestTimeout",
        "ExchangeNotAvailable",
        "OnMaintenance",
        "DDoSProtection",
        "RateLimitExceeded",
    ],
)
def test_reconciliation_and_status_reads_classify_network_errors_as_unavailable(
    authed_adapter, mock_ccxt_exchange, read, error_name
):
    method, call = _CLASSIFIED_READS[read]
    original = getattr(errors, error_name)("venue down")
    getattr(mock_ccxt_exchange, method).side_effect = original

    with pytest.raises(BrokerUnavailableError) as raised:
        call(authed_adapter)

    assert raised.value.__cause__ is original


@pytest.mark.parametrize("read", sorted(_CLASSIFIED_READS))
@pytest.mark.parametrize(
    "error_name",
    [
        "AuthenticationError",
        "PermissionDenied",
        "ExchangeError",
        "BadResponse",
        # NetworkError subclasses where the venue answered or the client is at fault.
        "InvalidNonce",
        "ChecksumError",
    ],
)
def test_reconciliation_and_status_reads_leave_non_network_errors_unclassified(
    authed_adapter, mock_ccxt_exchange, read, error_name
):
    method, call = _CLASSIFIED_READS[read]
    getattr(mock_ccxt_exchange, method).side_effect = getattr(errors, error_name)("refused")

    with pytest.raises(getattr(errors, error_name)) as raised:
        call(authed_adapter)

    assert not isinstance(raised.value, BrokerUnavailableError)


def test_a_read_after_a_sent_cancel_keeps_its_network_error(authed_adapter, mock_ccxt_exchange):
    """The cancel went out, so the call had an effect and must not read as unavailable."""
    mock_ccxt_exchange.has = {"cancelOrder": True, "fetchOrder": True}
    original = errors.RequestTimeout("slow")
    mock_ccxt_exchange.fetch_order.side_effect = original

    with pytest.raises(errors.RequestTimeout) as raised:
        authed_adapter.cancel_order("ord_1", "BTC/USDT")

    assert raised.value is original
    mock_ccxt_exchange.cancel_order.assert_called_once_with("ord_1", "BTC/USDT")


_CLASSIFYING_CALLS = {
    "read": ("fetch_balance", lambda a: a.get_balance("USDT")),
    "prepare_order": ("amount_to_precision", lambda a: a.prepare_order(dict(_DUST_SIGNAL))),
    "place_order": ("create_order", lambda a: a.place_order(dict(_MARKET_BUY))),
}


@pytest.mark.parametrize("call", sorted(_CLASSIFYING_CALLS))
def test_non_ccxt_errors_pass_through_unchanged(authed_adapter, mock_ccxt_exchange, call):
    method, invoke = _CLASSIFYING_CALLS[call]
    original = RuntimeError("boom")
    getattr(mock_ccxt_exchange, method).side_effect = original

    with pytest.raises(RuntimeError) as raised:
        invoke(authed_adapter)

    assert raised.value is original


@pytest.mark.parametrize("call", sorted(_CLASSIFYING_CALLS))
def test_successful_calls_never_import_ccxt(authed_adapter, mock_ccxt_exchange, monkeypatch, call):
    # A None entry makes any import of ccxt raise ImportError, with or without the SDK.
    monkeypatch.setitem(sys.modules, "ccxt", None)
    mock_ccxt_exchange.fetch_balance.return_value = {
        "USDT": {"free": 1.0, "used": 0.0, "total": 1.0}
    }
    mock_ccxt_exchange.amount_to_precision.return_value = "0.001"
    mock_ccxt_exchange.create_order.return_value = {"id": "ord_1", "status": "open"}

    _CLASSIFYING_CALLS[call][1](authed_adapter)

    assert sys.modules["ccxt"] is None


def test_cancel_order_returns_refreshed_cumulative_state(authed_adapter, mock_ccxt_exchange):
    mock_ccxt_exchange.has = {"cancelOrder": True, "fetchOrder": True}
    mock_ccxt_exchange.fetch_order.return_value = {
        "id": "ord_1",
        "status": "canceled",
        "filled": 0.5,
    }

    result = authed_adapter.cancel_order("ord_1", "BTC/USDT")

    mock_ccxt_exchange.cancel_order.assert_called_once_with("ord_1", "BTC/USDT")
    mock_ccxt_exchange.fetch_order.assert_called_once_with("ord_1", "BTC/USDT")
    assert result["filled"] == 0.5


# ---------------------------------------------------------------------------
# Test 5: sandbox mode — set_sandbox_mode and the binance URL patch
# ---------------------------------------------------------------------------


def _build_adapter_via_init(exchange_id: str, mock_exchange: MagicMock, **kwargs) -> CryptoAdapter:
    return build_crypto_adapter(
        mock_exchange, exchange_id, api_key="k", api_secret="s", sandbox=True, **kwargs
    )


def test_sandbox_enables_ccxt_sandbox_mode():
    mock_exchange = MagicMock()
    mock_exchange.urls = {"api": {"public": "https://testnet.binance.vision/api/v3"}}
    _build_adapter_via_init("binance", mock_exchange)
    mock_exchange.set_sandbox_mode.assert_called_once_with(True)


def test_execution_identity_distinguishes_sandbox_without_exposing_api_key():
    mock_exchange = MagicMock()
    mock_exchange.has = {}
    mock_exchange.options = {}
    mock_exchange.urls = {"api": {}}

    identity = _build_adapter_via_init("binance", mock_exchange).execution_identity()

    assert identity.broker == "binance"
    assert identity.environment == "sandbox"
    assert identity.endpoint == "binance"
    assert "k" not in identity.account_fingerprint


def test_sandbox_patches_deprecated_binance_testnet_url():
    """Regression: ccxt's set_sandbox_mode() for binance still points to the
    deprecated testnet.binance.vision (ccxt/ccxt#27266, open as of 2026-07).
    Binance migrated Spot Testnet ("Demo Trading") to demo-api.binance.com;
    the old host no longer accepts authenticated requests."""
    mock_exchange = MagicMock()
    mock_exchange.has = {}
    mock_exchange.options = {}
    mock_exchange.urls = {
        "api": {
            "public": "https://testnet.binance.vision/api/v3",
            "private": "https://testnet.binance.vision/api/v3",
        }
    }
    _build_adapter_via_init("binance", mock_exchange)
    assert mock_exchange.urls["api"]["public"] == "https://demo-api.binance.com/api/v3"
    assert mock_exchange.urls["api"]["private"] == "https://demo-api.binance.com/api/v3"


def test_sandbox_patches_deprecated_binanceusdm_futures_testnet_url():
    """binanceusdm's set_sandbox_mode() still points at the deprecated
    testnet.binancefuture.com; Binance moved USDS-Margined Futures Testnet
    to demo-fapi.binance.com. Also confirms the sandbox patch applies to
    binanceusdm, not just the exact exchange_id "binance"."""
    mock_exchange = MagicMock()
    mock_exchange.has = {}
    mock_exchange.options = {}
    mock_exchange.urls = {
        "api": {
            "fapiPublic": "https://testnet.binancefuture.com/fapi/v1",
            "fapiPrivate": "https://testnet.binancefuture.com/fapi/v1",
        }
    }
    _build_adapter_via_init("binanceusdm", mock_exchange)
    assert mock_exchange.urls["api"]["fapiPublic"] == "https://demo-fapi.binance.com/fapi/v1"
    assert mock_exchange.urls["api"]["fapiPrivate"] == "https://demo-fapi.binance.com/fapi/v1"


def test_sandbox_patches_binance_sapi_url_and_disables_fetch_currencies():
    """binanceusdm's create_order()/fetch_balance()/fetch_positions() all
    call load_markets(), which fetches currency config from a SAPI endpoint
    that 404s on the demo domain — a demo account has no real capital to
    configure. Redirect sapi* URLs and disable fetchCurrencies so
    load_markets() never hits that endpoint."""
    mock_exchange = MagicMock()
    mock_exchange.has = {}
    mock_exchange.options = {}
    mock_exchange.urls = {
        "api": {
            "sapi": "https://api.binance.com/sapi/v1",
            "sapiV3": "https://api.binance.com/sapi/v3",
            "fapiPublic": "https://testnet.binancefuture.com/fapi/v1",
        }
    }
    _build_adapter_via_init("binanceusdm", mock_exchange)
    assert mock_exchange.urls["api"]["sapi"] == "https://demo-api.binance.com/sapi/v1"
    assert mock_exchange.urls["api"]["sapiV3"] == "https://demo-api.binance.com/sapi/v3"
    assert mock_exchange.has["fetchCurrencies"] is False
    assert mock_exchange.options["fetchCurrencies"] is False


def test_sandbox_patch_not_applied_to_non_binance_exchange():
    mock_exchange = MagicMock()
    mock_exchange.urls = {"api": {"public": "https://testnet.example.com/api/v3"}}
    _build_adapter_via_init("okx", mock_exchange)
    assert mock_exchange.urls["api"]["public"] == "https://testnet.example.com/api/v3"


class TestCredentialPairing:
    """Half a key pair means a typo'd env var name, not a read-only run."""

    def test_key_without_secret_raises(self):
        with pytest.raises(ValueError, match="api_key and api_secret"):
            CryptoCredentials(api_key="k")

    def test_secret_without_key_raises(self):
        with pytest.raises(ValueError, match="api_key and api_secret"):
            CryptoCredentials(api_secret="s")

    def test_both_empty_is_read_only_not_an_error(self):
        assert CryptoCredentials().api_key == ""

    def test_from_env_rejects_a_half_configured_prefix(self, monkeypatch):
        monkeypatch.setenv("BINANCE_API_KEY", "k")
        monkeypatch.delenv("BINANCE_API_SECRET", raising=False)

        with pytest.raises(ValueError, match="api_key and api_secret"):
            CryptoCredentials.from_env("BINANCE")


SPOT_MARKET = {"symbol": "BTC/USDT", "type": "spot", "spot": True}
PERP_MARKET = {"symbol": "BTC/USDT:USDT", "type": "swap", "swap": True, "contract": True}


class TestVerifyVenueSetup:
    """A live start is refused when the venue contradicts what the engine assumes."""

    @staticmethod
    def _instrument(
        instrument_type: str, venue_symbol: str, *, leverage: float | None = None
    ) -> SymbolInfo:
        margin = MarginSpec.declared({"basis": "rate", "initial": 0.01, "maintenance": 0.005})
        return SymbolInfo(
            symbol="BTC",
            market="crypto",
            data_source="binance",
            instrument_type=instrument_type,
            multiplier=1.0,
            data_adapter="crypto",
            venue_symbol=venue_symbol,
            currency="USDT",
            margin=None if instrument_type == "spot" else margin,
            leverage=leverage,
        )

    def _adapter(
        self,
        market: dict,
        *,
        hedged: object = False,
        reports_mode: bool = True,
        margin_mode: str | None = None,
        leverage: int | None = None,
    ):
        exchange = MagicMock()
        exchange.market.return_value = market
        exchange.has = {
            "fetchPositionMode": reports_mode,
            "fetchMarginMode": margin_mode is not None,
            "fetchLeverage": leverage is not None,
        }
        exchange.fetch_position_mode.return_value = {"info": {}, "hedged": hedged}
        exchange.fetch_margin_mode.return_value = {"info": {}, "marginMode": margin_mode}
        exchange.fetch_leverage.return_value = {
            "info": {},
            "marginMode": margin_mode,
            "longLeverage": leverage,
            "shortLeverage": leverage,
        }
        return build_crypto_adapter(exchange, api_key="k", api_secret="s"), exchange

    def test_an_isolated_margin_contract_is_refused(self):
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="isolated")

        with pytest.raises(ValueError, match=r"margin mode 'isolated' for BTC/USDT:USDT.*cross"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )
        exchange.fetch_margin_mode.assert_called_once_with("BTC/USDT:USDT")

    def test_a_venue_leverage_other_than_the_configured_one_is_refused(self):
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="cross", leverage=20)

        with pytest.raises(ValueError, match=r"leverage \[20\], but the run configures 5"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT", leverage=5.0)}
            )
        exchange.fetch_leverage.assert_called_once_with("BTC/USDT:USDT")

    def test_a_cross_margin_contract_at_its_configured_leverage_passes(self):
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="cross", leverage=5)

        adapter.verify_venue_setup(
            {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT", leverage=5.0)}
        )

        exchange.fetch_margin_mode.assert_called_once_with("BTC/USDT:USDT")
        exchange.fetch_leverage.assert_called_once_with("BTC/USDT:USDT")

    @pytest.mark.parametrize("venue_leverage", [100, 125])
    def test_without_a_configured_leverage_the_venue_may_not_ask_more_margin(self, venue_leverage):
        """The spec's 1% initial rate admits entries the venue holds at 100x or
        more; at 20x the venue would refuse them."""
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="cross", leverage=venue_leverage)

        adapter.verify_venue_setup({"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")})

        exchange.fetch_leverage.assert_called_once_with("BTC/USDT:USDT")

    def test_without_a_configured_leverage_a_stricter_venue_is_refused(self):
        adapter, _ = self._adapter(PERP_MARKET, margin_mode="cross", leverage=20)

        with pytest.raises(ValueError, match=r"leverage \[20\].*at least 100"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

    @pytest.mark.parametrize("reported", [0, -5, float("nan"), "20", True, None])
    @pytest.mark.parametrize("configured", [None, 5.0])
    def test_a_leverage_the_venue_reports_that_is_no_positive_number_is_refused(
        self, reported, configured
    ):
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="cross", leverage=20)
        exchange.fetch_leverage.return_value = {
            "longLeverage": reported,
            "shortLeverage": reported,
        }

        with pytest.raises(ValueError, match="not a positive number"):
            adapter.verify_venue_setup(
                {
                    "BTC": self._instrument(
                        "contract_perpetual", "BTC/USDT:USDT", leverage=configured
                    )
                }
            )

    def test_an_unreported_margin_mode_is_refused(self):
        adapter, exchange = self._adapter(PERP_MARKET, margin_mode="cross")
        exchange.fetch_margin_mode.return_value = None

        with pytest.raises(ValueError, match="margin mode None"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

    def test_venue_without_margin_mode_starts_and_warns(self, caplog):
        adapter, exchange = self._adapter(PERP_MARKET)

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

        exchange.fetch_margin_mode.assert_not_called()
        assert "margin mode" in caplog.text

    def test_declared_spot_listed_as_contract_is_refused(self):
        adapter, _ = self._adapter(PERP_MARKET)

        with pytest.raises(ValueError, match=r"BTC is declared 'spot'.*contract market"):
            adapter.verify_venue_setup({"BTC": self._instrument("spot", "BTC/USDT:USDT")})

    def test_declared_contract_listed_as_spot_is_refused(self):
        adapter, _ = self._adapter(SPOT_MARKET)

        with pytest.raises(ValueError, match=r"BTC is declared 'contract_perpetual'.*spot market"):
            adapter.verify_venue_setup({"BTC": self._instrument("contract_perpetual", "BTC/USDT")})

    def test_hedge_mode_account_is_refused(self):
        adapter, exchange = self._adapter(PERP_MARKET, hedged=True)

        with pytest.raises(ValueError, match=r"hedge.*BTC/USDT:USDT.*one-way"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )
        exchange.fetch_position_mode.assert_called_once_with("BTC/USDT:USDT")

    def test_unreported_position_mode_is_refused(self):
        adapter, _ = self._adapter(PERP_MARKET, hedged=None)

        with pytest.raises(ValueError, match="did not report"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

    def test_one_way_contract_account_passes(self):
        adapter, exchange = self._adapter(PERP_MARKET, hedged=False)

        adapter.verify_venue_setup({"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")})

        exchange.fetch_position_mode.assert_called_once_with("BTC/USDT:USDT")

    def test_spot_run_does_not_read_position_mode(self):
        adapter, exchange = self._adapter(SPOT_MARKET)

        adapter.verify_venue_setup({"BTC": self._instrument("spot", "BTC/USDT")})

        exchange.fetch_position_mode.assert_not_called()

    def test_venue_without_position_mode_starts_as_before_and_warns(self, caplog):
        adapter, exchange = self._adapter(PERP_MARKET, reports_mode=False)

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

        exchange.fetch_position_mode.assert_not_called()
        assert "position mode" in caplog.text

    def test_a_failed_position_mode_read_names_the_symbol(self):
        adapter, exchange = self._adapter(PERP_MARKET)
        exchange.fetch_position_mode.side_effect = errors.RequestTimeout("timed out")

        with pytest.raises(errors.RequestTimeout) as raised:
            adapter.verify_venue_setup(
                {"BTC": self._instrument("contract_perpetual", "BTC/USDT:USDT")}
            )

        assert "BTC/USDT:USDT" in raised.value.__notes__[0]


LINEAR_PERP_MARKET = {**PERP_MARKET, "linear": True, "inverse": False}
# A Binance-shaped USDⓈ-M table (illustrative figures, not Binance's current
# one): floor, cap, max leverage, maintenance rate and amount, each amount
# keeping maintenance continuous at its floor.
VENUE_TIERS = (
    (0, 50_000, 125, 0.004, 0),
    (50_000, 600_000, 100, 0.005, 50),
    (600_000, 3_000_000, 75, 0.0065, 950),
    (3_000_000, 12_000_000, 50, 0.01, 11_450),
    (12_000_000, 70_000_000, 25, 0.02, 131_450),
    (70_000_000, 100_000_000, 20, 0.025, 481_450),
    (100_000_000, 230_000_000, 10, 0.05, 2_981_450),
    (230_000_000, 480_000_000, 5, 0.1, 14_481_450),
)


def _with_row(rows: tuple, index: int, row: tuple) -> tuple:
    return (*rows[:index], row, *rows[index + 1 :])


def _ccxt_tiers(rows: tuple) -> list[dict]:
    """``rows`` as ccxt 4.5.66 ``binance.parse_market_leverage_tiers`` returns them."""
    return [
        {
            "tier": float(number),
            "symbol": "BTC/USDT:USDT",
            "currency": "USDT",
            "minNotional": float(floor),
            "maxNotional": float(cap),
            "maintenanceMarginRate": rate,
            "maxLeverage": float(leverage),
            "info": {
                "bracket": number,
                "initialLeverage": leverage,
                "notionalCap": cap,
                "notionalFloor": floor,
                "maintMarginRatio": rate,
                "cum": float(amount),
            },
        }
        for number, (floor, cap, leverage, rate, amount) in enumerate(rows, start=1)
    ]


class TestVerifyVenueBrackets:
    """A live start is refused when declared brackets are looser than the venue's."""

    @staticmethod
    def _instrument(rows: tuple = VENUE_TIERS, *, leverage: float | None = 5.0) -> SymbolInfo:
        margin = MarginSpec.declared(
            {
                "basis": "rate",
                "brackets": [
                    {
                        "notional_cap": cap,
                        "max_leverage": max_leverage,
                        "maintenance": rate,
                        "maintenance_amount": amount,
                    }
                    for _floor, cap, max_leverage, rate, amount in rows
                ],
            }
        )
        return SymbolInfo(
            symbol="BTCPERP",
            market="crypto",
            data_source="binance",
            instrument_type="contract_perpetual",
            multiplier=1.0,
            data_adapter="crypto",
            venue_symbol="BTC/USDT:USDT",
            currency="USDT",
            margin=margin if leverage is None else margin.with_leverage(leverage),
            leverage=leverage,
        )

    @staticmethod
    def _adapter(
        tiers: tuple = VENUE_TIERS,
        *,
        exchange_id: str = "binanceusdm",
        market: dict = LINEAR_PERP_MARKET,
        reports_tiers: bool = True,
        leverage: int = 5,
    ):
        exchange = MagicMock()
        exchange.market.return_value = market
        exchange.has = {
            "fetchPositionMode": True,
            "fetchMarginMode": True,
            "fetchLeverage": True,
            "fetchLeverageTiers": reports_tiers,
        }
        exchange.fetch_position_mode.return_value = {"info": {}, "hedged": False}
        exchange.fetch_margin_mode.return_value = {"info": {}, "marginMode": "cross"}
        exchange.fetch_leverage.return_value = {
            "info": {},
            "marginMode": "cross",
            "longLeverage": leverage,
            "shortLeverage": leverage,
        }
        exchange.fetch_leverage_tiers.return_value = {"BTC/USDT:USDT": _ccxt_tiers(tiers)}
        return build_crypto_adapter(exchange, exchange_id, api_key="k", api_secret="s"), exchange

    def test_tiers_matching_the_declaration_pass_without_a_warning(self, caplog):
        adapter, exchange = self._adapter()

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup({"BTCPERP": self._instrument()})

        exchange.fetch_leverage_tiers.assert_called_once_with(["BTC/USDT:USDT"])
        assert "bracket" not in caplog.text

    @pytest.mark.parametrize(
        ("declared", "venue", "message"),
        [
            pytest.param(
                _with_row(VENUE_TIERS, 7, (230_000_000, 480_000_000, 5, 0.09, 12_181_450)),
                VENUE_TIERS,
                r"brackets\[7\] holds 31018550 of maintenance margin at 480000000 .* 33518550",
                id="lower maintenance rate",
            ),
            pytest.param(
                VENUE_TIERS,
                _with_row(VENUE_TIERS, 1, (50_000, 600_000, 100, 0.005, 40)),
                r"brackets\[1\] holds 200 of maintenance margin at 50000 .* 210",
                id="lower than the venue's own amount",
            ),
            pytest.param(
                _with_row(VENUE_TIERS, 7, (230_000_000, 500_000_000, 5, 0.1, 14_481_450)),
                VENUE_TIERS,
                r"brackets\[7\]\.notional_cap .* 500000000 of notional at leverage 5, above the 480000000",
                id="higher cap",
            ),
            pytest.param(
                _with_row(VENUE_TIERS, 3, (3_000_000, 12_000_000, 75, 0.01, 11_450)),
                VENUE_TIERS,
                r"brackets\[3\]\.max_leverage 75 .* 50",
                id="higher max leverage",
            ),
        ],
    )
    def test_a_declaration_looser_than_the_venue_is_refused(self, declared, venue, message):
        adapter, _ = self._adapter(venue)

        with pytest.raises(ValueError, match=rf"BTCPERP \(BTC/USDT:USDT\).*{message}"):
            adapter.verify_venue_setup({"BTCPERP": self._instrument(declared)})

    def test_differences_past_the_cap_the_leverage_allows_are_not_compared(self, caplog):
        """At 20x no entry passes 100,000,000 of notional; the declared last
        bracket's lower rate starts at 230,000,000."""
        declared = _with_row(VENUE_TIERS, 7, (230_000_000, 480_000_000, 5, 0.09, 12_181_450))
        adapter, exchange = self._adapter(leverage=20)

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup({"BTCPERP": self._instrument(declared, leverage=20.0)})

        exchange.fetch_leverage_tiers.assert_called_once()
        assert "bracket" not in caplog.text

    @pytest.mark.parametrize(
        ("declared", "message"),
        [
            pytest.param(
                _with_row(VENUE_TIERS, 7, (230_000_000, 480_000_000, 5, 0.11, 16_781_450)),
                r"brackets\[7\] holds 36018550 of maintenance margin at 480000000 .* 33518550",
                id="higher maintenance rate",
            ),
            pytest.param(VENUE_TIERS[:7], r"brackets\[6\]\.notional_cap", id="lower cap"),
            pytest.param(
                _with_row(VENUE_TIERS, 0, (0, 50_000, 100, 0.004, 0)),
                r"brackets\[0\]\.max_leverage 100 .* 125",
                id="lower max leverage",
            ),
        ],
    )
    def test_a_declaration_stricter_than_the_venue_starts_and_warns(
        self, declared, message, caplog
    ):
        adapter, exchange = self._adapter()

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup({"BTCPERP": self._instrument(declared)})

        exchange.fetch_leverage_tiers.assert_called_once()
        assert re.search(rf"BTCPERP \(BTC/USDT:USDT\).*stricter.*{message}", caplog.text)

    @pytest.mark.parametrize(
        ("exchange_id", "market", "reports_tiers", "reason"),
        [
            pytest.param(
                "binanceusdm",
                LINEAR_PERP_MARKET,
                False,
                "binanceusdm does not report leverage tiers through ccxt",
                id="no tiers",
            ),
            pytest.param(
                "okx",
                LINEAR_PERP_MARKET,
                True,
                "for Binance's linear contracts only",
                id="tiers of another venue",
            ),
            pytest.param(
                "binancecoinm",
                {**PERP_MARKET, "linear": False, "inverse": True},
                True,
                "for Binance's linear contracts only",
                id="quantity tiers of an inverse contract",
            ),
        ],
    )
    def test_a_venue_whose_tiers_cannot_be_compared_starts_and_warns(
        self, exchange_id, market, reports_tiers, reason, caplog
    ):
        adapter, exchange = self._adapter(
            exchange_id=exchange_id, market=market, reports_tiers=reports_tiers
        )

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup({"BTCPERP": self._instrument()})

        exchange.fetch_leverage_tiers.assert_not_called()
        assert re.search(r"brackets of \['BTC/USDT:USDT'\] were not verified", caplog.text)
        assert reason in caplog.text

    @pytest.mark.parametrize(("venue_leverage", "refused"), [(125, True), (100, False)])
    def test_without_a_configured_leverage_the_venue_s_leverage_must_reach_the_engine_s_cap(
        self, venue_leverage, refused
    ):
        """Declared at most 100x, the engine admits up to 600,000 of notional;
        Binance held at 125x admits only its first bracket's 50,000."""
        declared = _with_row(VENUE_TIERS, 0, (0, 50_000, 100, 0.004, 0))
        adapter, _ = self._adapter(leverage=venue_leverage)
        instrument = self._instrument(declared, leverage=None)

        if refused:
            with pytest.raises(
                ValueError,
                match=r"leverage \[125\], where it admits 50000 of notional, below the 600000 "
                r"the engine admits at leverage 100",
            ):
                adapter.verify_venue_setup({"BTCPERP": instrument})
        else:
            adapter.verify_venue_setup({"BTCPERP": instrument})

    @pytest.mark.parametrize(
        "margin",
        [
            pytest.param({"basis": "rate", "initial": 0.01, "maintenance": 0.005}, id="flat"),
            pytest.param(
                {"basis": "per_contract", "initial": 35_050.0, "maintenance": 26_900.0},
                id="per contract",
            ),
        ],
    )
    def test_contracts_without_brackets_are_not_compared(self, margin, caplog):
        adapter, exchange = self._adapter(leverage=100)
        instrument = replace(self._instrument(), margin=MarginSpec.declared(margin), leverage=None)

        with caplog.at_level("WARNING"):
            adapter.verify_venue_setup({"BTCPERP": instrument})

        exchange.fetch_leverage_tiers.assert_not_called()
        assert "bracket" not in caplog.text

    @pytest.mark.parametrize(
        ("reported", "message"),
        [
            pytest.param({}, "reported no leverage tiers for BTC/USDT:USDT", id="none"),
            pytest.param(
                {"BTC/USDT:USDT": [{**tier, "info": {}} for tier in _ccxt_tiers(VENUE_TIERS)]},
                "bracket 1: MarginBracket.maintenance_amount must be a finite number",
                id="no amount",
            ),
            pytest.param(
                {"BTC/USDT:USDT": _ccxt_tiers((VENUE_TIERS[0], *VENUE_TIERS[2:]))},
                "bracket 2: floor 600000 is not the 50000 the previous bracket ends at",
                id="gap",
            ),
            pytest.param(
                {
                    "BTC/USDT:USDT": _ccxt_tiers(
                        (
                            (0, 50_000, 125, 0.004, 0),
                            (50_000, 40_000, 100, 0.005, 50),
                            (40_000, 600_000, 100, 0.005, 50),
                        )
                    )
                },
                "bracket 2: cap 40000 is not above its floor 50000",
                id="backwards cap",
            ),
            pytest.param(
                {
                    "BTC/USDT:USDT": _ccxt_tiers(
                        _with_row(VENUE_TIERS, 1, (50_000, 600_000, 150, 0.005, 50))
                    )
                },
                "bracket 2: max leverage 150 is above the previous bracket's 125",
                id="rising max leverage",
            ),
            pytest.param({"BTC/USDT:USDT": "tiers"}, "reported no leverage tiers", id="no list"),
        ],
    )
    def test_tiers_that_are_no_bracket_table_are_refused(self, reported, message):
        adapter, exchange = self._adapter()
        exchange.fetch_leverage_tiers.return_value = reported

        with pytest.raises(ValueError, match=message):
            adapter.verify_venue_setup({"BTCPERP": self._instrument()})

    def test_a_failed_tier_read_names_the_symbol(self):
        adapter, exchange = self._adapter()
        exchange.fetch_leverage_tiers.side_effect = errors.RequestTimeout("timed out")

        with pytest.raises(errors.RequestTimeout) as raised:
            adapter.verify_venue_setup({"BTCPERP": self._instrument()})

        assert "BTC/USDT:USDT" in raised.value.__notes__[0]
