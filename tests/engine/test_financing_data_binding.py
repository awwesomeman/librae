"""_bind_market_data_source() merges financing rates onto OHLCV bars:
funding for perpetuals, borrow interest for everything else."""

from __future__ import annotations

import logging
from typing import ClassVar

import pandas as pd
import pytest
from librae.config.symbols import SymbolInfo
from librae.core.run_config import ExecutionPolicy
from librae.live.engine import LiveTrader, _bind_market_data_source

from tests.ccxt_standin import build_crypto_adapter
from tests.conftest import FULL_MARGIN_DECLARATION, make_test_cfg
from tests.crypto_venue import NOW, PAGE, PagedVenue


def _instrument(instrument_type: str) -> SymbolInfo:
    return SymbolInfo(
        symbol="BTC-PERP",
        market="crypto",
        data_source="binance",
        instrument_type=instrument_type,
        multiplier=1.0,
        data_adapter="crypto",
        venue_symbol="BTC/USDT:USDT",
        currency="USDT",
    )


class _FakeCryptoAdapter:
    def __init__(self) -> None:
        self.funding_calls: list[tuple[str, int | None, int | None]] = []

    def fetch_ohlcv(self, symbol, timeframe, limit, *, drop_incomplete=False, **_kwargs):
        return pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-01-01T00:00:00Z", "2026-01-01T08:00:00Z"], utc=True),
                "open": [1.0, 2.0],
                "high": [1.0, 2.0],
                "low": [1.0, 2.0],
                "close": [1.0, 2.0],
                "volume": [10.0, 20.0],
            }
        )

    funding_ts = "2026-01-01T08:00:00Z"

    def fetch_funding_rate_history(self, symbol, limit=100, *, since=None):
        self.funding_calls.append((symbol, since, limit))
        funding = pd.DataFrame(
            {
                "ts": pd.to_datetime([self.funding_ts], utc=True),
                "funding_rate": [0.0001],
            }
        )
        return funding[funding["ts"] >= pd.Timestamp(since, unit="ms", tz="UTC")]


def test_perpetual_instrument_gets_funding_rate_merged_onto_bars():
    adapter = _FakeCryptoAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert bars["funding_rate"].isna().tolist() == [True, False]
    assert bars["funding_rate"].iloc[1] == 0.0001
    assert bars["funding_settled_at"].iloc[1] == pd.Timestamp("2026-01-01T08:00:00Z")
    # By time from the window's first bar; never the bar count.
    first_bar_ms = int(pd.Timestamp("2026-01-01T00:00:00Z").timestamp() * 1000)
    assert adapter.funding_calls == [("BTC/USDT:USDT", first_bar_ms, None)]


def test_spot_instrument_does_not_fetch_funding():
    adapter = _FakeCryptoAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("spot"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert "funding_rate" not in bars.columns
    assert adapter.funding_calls == []


class _JitteredFundingAdapter(_FakeCryptoAdapter):
    """Binance stamps fundingTime a few milliseconds past the settlement hour."""

    funding_ts = "2026-01-01T08:00:00.003Z"


class _EarlyJitteredFundingAdapter(_FakeCryptoAdapter):
    funding_ts = "2026-01-01T07:59:59.997Z"


def test_millisecond_jittered_funding_still_merges_onto_its_bar():
    adapter = _JitteredFundingAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert (
        bars["ts"].tolist()
        == pd.to_datetime(["2026-01-01T00:00:00Z", "2026-01-01T08:00:00Z"], utc=True).tolist()
    )
    assert bars["funding_rate"].isna().tolist() == [True, False]
    assert bars["funding_rate"].iloc[1] == 0.0001


def test_funding_settling_just_before_a_bar_is_paid_in_the_bar_it_falls_in():
    """The position held when the settlement happens pays it."""
    adapter = _EarlyJitteredFundingAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert bars["funding_rate"].isna().tolist() == [False, True]


def test_funding_settling_before_the_first_bar_is_left_out():
    class _BeforeFirstBarAdapter(_FakeCryptoAdapter):
        funding_ts = "2025-12-31T23:59:59.997Z"

    fetcher = _bind_market_data_source(_BeforeFirstBarAdapter(), _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert "funding_rate" not in bars.columns


def test_funding_inside_a_bar_is_paid_in_that_bar():
    class _MidBarFundingAdapter(_FakeCryptoAdapter):
        funding_ts = "2026-01-01T07:00:00Z"

    adapter = _MidBarFundingAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert bars["funding_rate"].isna().tolist() == [False, True]


# ---------------------------------------------------------------------------
# Borrow rate — a step function, not a discrete settlement
# ---------------------------------------------------------------------------


class _BorrowAdapter(_FakeCryptoAdapter):
    """Publishes one daily rate before the first bar, as Binance does."""

    borrow_ts: ClassVar[list[str]] = ["2025-12-31T00:00:00Z"]
    borrow_rates: ClassVar[list[float]] = [0.00024]

    def __init__(self) -> None:
        super().__init__()
        self.borrow_calls: list[tuple[str, int]] = []

    def fetch_borrow_rate_history(self, symbol, limit=None, *, since=None):
        self.borrow_calls.append((symbol, limit))
        return pd.DataFrame(
            {
                "ts": pd.to_datetime(self.borrow_ts, utc=True),
                "borrow_rate": self.borrow_rates,
                "rate_period_seconds": [86_400.0] * len(self.borrow_ts),
            }
        )


def test_borrow_rate_is_scaled_from_its_own_period_to_the_bar():
    adapter = _BorrowAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("spot"))

    bars = fetcher("BTC-SPOT", "8h", 2)

    # A 0.00024 daily rate over an 8h bar is a third of a day.
    assert bars["borrow_rate"].tolist() == [pytest.approx(0.00008), pytest.approx(0.00008)]
    # The bar limit is never forwarded: ccxt rejects anything above 93, and
    # only the newest bar accrues, so no warmup-sized window is needed.
    assert adapter.borrow_calls == [("BTC/USDT:USDT", None)]


def test_one_publication_charges_every_later_bar():
    """A borrow rate stays in force until the next publication, so it must
    carry forward — a nearest-match join would charge one bar and leave the
    rest free."""
    adapter = _BorrowAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("spot"))

    bars = fetcher("BTC-SPOT", "8h", 2)

    assert not bars["borrow_rate"].isna().any()


def test_a_rate_older_than_its_staleness_bound_is_not_carried_forward():
    """The bound is three *quoting* periods (Binance: 3 days), not three
    republications -- the venue tells us the former and not the latter."""

    class _StaleBorrowAdapter(_BorrowAdapter):
        borrow_ts: ClassVar[list[str]] = ["2025-12-01T00:00:00Z"]

    fetcher = _bind_market_data_source(_StaleBorrowAdapter(), _instrument("spot"))

    bars = fetcher("BTC-SPOT", "8h", 2)

    # Left NaN: the engine skips an unknown rate rather than reading it as free.
    assert bars["borrow_rate"].isna().all()


def test_perpetuals_get_funding_and_never_borrow():
    """Charging both would double-count a perpetual's holding cost."""
    adapter = _BorrowAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("contract_perpetual"))

    bars = fetcher("BTC-PERP", "8h", 2)

    assert "funding_rate" in bars.columns
    assert "borrow_rate" not in bars.columns
    assert adapter.borrow_calls == []


def test_spot_without_a_borrow_fetcher_is_left_alone():
    adapter = _FakeCryptoAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("spot"))

    bars = fetcher("BTC-SPOT", "8h", 2)

    assert "borrow_rate" not in bars.columns
    assert adapter.funding_calls == []


def test_a_realistic_bar_limit_is_never_forwarded_to_the_borrow_endpoint():
    """ccxt raises BadRequest above 93, and live bar limits are routinely
    500-1000 — forwarding one would fail every poll rather than undercharge."""
    adapter = _BorrowAdapter()
    fetcher = _bind_market_data_source(adapter, _instrument("spot"))

    fetcher("BTC-SPOT", "1h", 1000)

    assert adapter.borrow_calls == [("BTC/USDT:USDT", None)]


# ---------------------------------------------------------------------------
# A rate endpoint failing must not take the bars down with it
# ---------------------------------------------------------------------------


class _UnauthorizedBorrowAdapter(_FakeCryptoAdapter):
    """A signed borrow endpoint reached without credentials, as sim does."""

    def fetch_borrow_rate_history(self, symbol, limit=None, *, since=None):
        raise RuntimeError('binance requires "apiKey" credential')


def test_a_failing_borrow_endpoint_still_yields_bars(caplog):
    fetcher = _bind_market_data_source(_UnauthorizedBorrowAdapter(), _instrument("spot"))

    with caplog.at_level(logging.WARNING):
        bars = fetcher("BTC-SPOT", "8h", 2)

    # Bars are the primary product; the rate only enriches them. Letting the
    # error escape would reach _fetch_with_cache and freeze the symbol.
    assert len(bars) == 2
    assert "borrow_rate" not in bars.columns
    assert "will not be charged borrow" in caplog.text


def test_a_failing_rate_endpoint_warns_once_not_every_cycle(caplog):
    fetcher = _bind_market_data_source(_UnauthorizedBorrowAdapter(), _instrument("spot"))

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            fetcher("BTC-SPOT", "8h", 2)

    assert caplog.text.count("will not be charged borrow") == 1


class _UnreachableFundingAdapter(_FakeCryptoAdapter):
    def fetch_funding_rate_history(self, symbol, limit=100, *, since=None):
        raise RuntimeError("connection reset")


def test_a_failing_funding_endpoint_still_yields_bars(caplog):
    fetcher = _bind_market_data_source(
        _UnreachableFundingAdapter(), _instrument("contract_perpetual")
    )

    with caplog.at_level(logging.WARNING):
        bars = fetcher("BTC-PERP", "8h", 2)

    assert len(bars) == 2
    assert "funding_rate" not in bars.columns


# ---------------------------------------------------------------------------
# A warmup longer than one venue page, through the real crypto adapter
# ---------------------------------------------------------------------------


def test_long_perpetual_warmup_fills_and_carries_every_settlement(monkeypatch):
    venue = PagedVenue(monkeypatch, 40_000, funding_days=200)
    adapter = build_crypto_adapter(venue, "binanceusdm")
    config = make_test_cfg(
        symbols=["BTCUSDTPERP"],
        timeframe="M5",
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=9000),
        instrument_overrides={
            "BTCUSDTPERP": {
                "instrument_type": "contract_perpetual",
                "margin": FULL_MARGIN_DECLARATION,
                "venue_symbol": "BTC/USDT:USDT",
                "currency": "USDT",
                "calendar_id": "24/7",
            }
        },
        symbol_cost_overrides={"BTCUSDTPERP": {"multiplier": 1.0}},
    )
    trader = LiveTrader(
        lambda *_args, **_kwargs: [],
        lambda frame: frame,
        config=config,
        adapter=adapter,
        on_bar=None,
        on_position_event=None,
        on_ohlcv=None,
        on_heartbeat=None,
        on_signal_outcome=None,
        warmup_fetcher=None,
        clock=NOW.to_pydatetime,
    )

    bars = trader._fetch_with_cache("BTCUSDTPERP")

    assert trader.warmup_ready
    assert len(bars) == 9000
    first, last = bars["ts"].iloc[0], bars["ts"].iloc[-1]
    in_window = [
        ts
        for ts in pd.to_datetime(venue.funding_ts, unit="ms", utc=True)
        if first - pd.Timedelta("1min") <= ts <= last + pd.Timedelta("1min")
    ]
    assert len(in_window) > 90
    assert bars["funding_rate"].notna().sum() == len(in_window)
    assert all(limit == PAGE for _since, limit in venue.funding_calls)
