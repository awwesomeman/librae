"""The instrument's margin spec: per-contract schedules, declared terms, leverage.

Margin is a requirement the instrument sets: TAIFEX index futures carry
TAIFEX's per-contract schedule, any other contract declares its venue's
terms, a perpetual's leverage only tightens them, and a spot short takes its
market's short-sale terms. See docs/decisions/2026-12-05-account-level-margin.md.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.config.symbols import get_product, get_symbol, resolve_symbol
from librae.config.taifex_margin import _REVISIONS, taifex_index_margin
from librae.core.cost_model import CostModel
from librae.core.margin import (
    START_OF_TIME,
    MarginBracket,
    MarginSpec,
    MarginTerms,
    calc_account_margin,
    compare_brackets,
    initial_requirement,
)
from librae.core.run_config import AccountConfig, RunConfig
from librae.core.strategy import Context, OrderIntent, PositionState, Strategy
from librae.core.trading_calendar import (
    period_start,
    session_bounds,
    session_label,
    sessions_in_range,
)

from tests.conftest import make_test_cfg
from tests.margin_terms import BTC_BRACKETS, bracket

pytest.importorskip("exchange_calendars")

CALENDAR = "XTAIFEX"
TAIPEI = ZoneInfo("Asia/Taipei")


class _Script(Strategy):
    """Return the intents scripted for each decision index; each fills at the next open."""

    def __init__(self, script: dict[int, list[OrderIntent]]) -> None:
        self.script = script

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return list(self.script.get(ctx.period_index, []))


def _long(symbol: str, quantity: float) -> OrderIntent:
    return OrderIntent(action="long", symbol=symbol, quantity=quantity)


def _frame(symbol: str, stamps: pd.DatetimeIndex, prices: float | list[float]) -> pd.DataFrame:
    prices = prices if isinstance(prices, list) else [prices] * len(stamps)
    index = pd.MultiIndex.from_arrays(
        [[symbol] * len(stamps), stamps], names=["symbol", "datetime"]
    )
    return pd.DataFrame(
        {"open": prices, "high": prices, "low": prices, "close": prices, "volume": 1e6},
        index=index,
    )


def _d1(days: list[date]) -> pd.DatetimeIndex:
    """TAIFEX daily bars, each stamped at its session's first open, the night included."""
    return pd.DatetimeIndex([session_bounds(day, CALENDAR)[0] for day in days])


def _h1(days: list[date]) -> pd.DatetimeIndex:
    stamps: set[pd.Timestamp] = set()
    for day in days:
        first_open, final_close = session_bounds(day, CALENDAR)
        for ts in pd.date_range(first_open, final_close, freq="15min", inclusive="left"):
            try:
                if session_label(ts, CALENDAR) == day:
                    stamps.add(period_start(ts, "H1", CALENDAR))
            except ValueError:  # between the night and day segments
                continue
    return pd.DatetimeIndex(sorted(stamps))


def _registered(frame: pd.DataFrame, strategy: Strategy, balance: float) -> Backtest:
    symbol = frame.index.get_level_values("symbol")[0]
    return Backtest(
        frame,
        strategy,
        initial_balance=balance,
        currency="TWD",
        cost_model=replace(CostModel.zero(), multiplier=get_symbol(symbol).multiplier),
        data_source="shioaji",
    )


def _skip_reasons(result) -> list[str]:
    """Every skip reason, those coalesced into one event's related events included."""
    return [
        str(detail.get("reason"))
        for event in result.runtime_events
        if event.event_type == "decision_skipped"
        for detail in [event.detail, *event.detail.get("related_events", [])]
    ]


# ---------------------------------------------------------------------------
# TAIFEX per-contract schedule
# ---------------------------------------------------------------------------

# TX trading days around the 2026-08-12 revision: 636,000 initial before the
# close of 08-12's regular session, 701,000 from 08-13's night session on.
REVISION_DAYS = [date(2026, 8, day) for day in (10, 11, 12, 13, 14)]


@pytest.mark.parametrize(
    ("decided_on", "filled"),
    [(1, True), (2, False)],
    ids=["filled_on_08-12_under_636000", "filled_on_08-13_under_701000"],
)
def test_tx_per_contract_terms_switch_at_the_revision(decided_on: int, filled: bool) -> None:
    """One TX contract at 20,000 on 650,000: its initial margin is TAIFEX's
    amount for the bar it fills on, not a rate of its notional (300,000 at
    the old 0.075), so the same entry fits a day before the revision and is
    refused the day after."""
    frame = _frame("TXFR1", _d1(REVISION_DAYS), 20_000.0)
    result = _registered(frame, _Script({decided_on: [_long("TXFR1", 1)]}), 650_000.0).run()

    opens = [event for event in result.position_events if event.event_type == "open"]
    if filled:
        [opened] = opens
        assert opened.initial_margin == pytest.approx(636_000.0)
        assert opened.leverage == pytest.approx(20_000.0 * 200 / 636_000.0)
    else:
        assert opens == []
        assert _skip_reasons(result) == ["insufficient_margin"]


def test_a_requirement_takes_the_terms_in_force_at_its_time() -> None:
    switch = datetime(2026, 1, 2, tzinfo=UTC)
    spec = MarginSpec(
        basis="per_contract",
        terms=(
            MarginTerms(
                effective_at=datetime(2026, 1, 1, tzinfo=UTC), initial=100.0, maintenance=80.0
            ),
            MarginTerms(effective_at=switch, initial=150.0, maintenance=120.0),
        ),
    )
    costs = replace(CostModel.zero(), multiplier=200.0)
    position = PositionState(
        symbol="F",
        side="short",
        entry_price=10.0,
        quantity=2.0,
        entry_at=switch,
        periods_held=0,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=4_000.0,
    )

    def account(at: datetime):
        return calc_account_margin(
            1_000.0,
            {"F": position},
            get_price=lambda _symbol, _position: 10.0,
            get_cost_model=lambda _symbol: costs,
            is_spot=lambda _symbol: False,
            get_margin=lambda _symbol: spec,
            at=at,
        )

    before = account(switch - timedelta(microseconds=1))
    assert (before.initial_margin, before.maintenance_margin) == (200.0, 160.0)
    at_switch = account(switch)
    assert (at_switch.initial_margin, at_switch.maintenance_margin) == (300.0, 240.0)
    with pytest.raises(ValueError, match="no margin terms cover"):
        account(datetime(2025, 12, 31, tzinfo=UTC))


def test_a_tx_bar_before_the_schedule_is_refused() -> None:
    """TX's schedule starts after 2004-09-30's regular session: a run with a
    bar of that day is refused, one starting the next day runs."""
    days = [date(2004, 9, 29), date(2004, 9, 30), date(2004, 10, 1), date(2004, 10, 4)]
    days += [date(2004, 10, 5)]
    with pytest.raises(ValueError, match=r"'TXFR1' has bars from .*margin terms take effect"):
        _registered(_frame("TXFR1", _d1(days), 6_000.0), _Script({}), 1e6).run()

    covered = [*days[2:], date(2004, 10, 6), date(2004, 10, 7)]
    _registered(_frame("TXFR1", _d1(covered), 6_000.0), _Script({}), 1e6).run()


def test_tmf_listing_terms_cover_its_first_night_session() -> None:
    """TMF listed for trading day 2024-07-29, whose night session opened
    2024-07-26 07:00 UTC: the listing amounts apply from that session, and a
    bar of an earlier trading day is refused."""
    listing_days = [date(2024, 7, 29), date(2024, 7, 30)]
    stamps = _h1(listing_days)
    assert stamps[0] == pd.Timestamp("2024-07-26 07:00Z")
    strategy = _Script({0: [_long("TMFR1", 1)]})
    result = _registered(_frame("TMFR1", stamps, 22_000.0), strategy, 100_000.0).run()

    [opened] = [event for event in result.position_events if event.event_type == "open"]
    assert opened.initial_margin == pytest.approx(12_050.0)

    with pytest.raises(ValueError, match="'TMFR1' has bars from 2024-07-23T07:00"):
        _registered(
            _frame("TMFR1", _h1([date(2024, 7, 26), *listing_days]), 22_000.0),
            _Script({}),
            100_000.0,
        ).run()


def test_the_taifex_table_follows_each_regular_close_in_order() -> None:
    """A revision takes effect at the regular close of its effective date, or,
    when that date is a closure, of the next trading day, so it governs from
    the session after on; TMF's listing amounts from its listing day's first
    session. Each product's terms ascend."""
    sessions = set(sessions_in_range(date(2004, 9, 1), date(2026, 12, 31), CALENDAR))
    postponed: dict[str, pd.Timestamp] = {}
    for product in ("TX", "MTX", "TMF"):
        rows = [row for row in _REVISIONS if row[1] == product]
        terms = taifex_index_margin(product).terms
        assert len(rows) == len(terms)
        for (day, _product, initial, maintenance, source), entry in zip(rows, terms, strict=True):
            effective = date.fromisoformat(day)
            assert (entry.initial, entry.maintenance) == (initial, maintenance)
            assert source.startswith("https://www.taifex.com.tw/")
            if (product, day) == ("TMF", "2024-07-29"):
                assert entry.effective_at == session_bounds(effective, CALENDAR)[0]
                continue
            trading_day = min(session for session in sessions if session >= effective)
            close = session_bounds(trading_day, CALENDAR, session_mode="regular")[1]
            assert entry.effective_at == close
            if trading_day != effective:
                postponed[day] = close
    # 台期結字第1130302147號: effective after 2024-10-31's regular session,
    # postponed past the next one when that day is closed, as it was.
    assert postponed == {"2024-10-31": pd.Timestamp("2024-11-01 05:45Z")}
    assert taifex_index_margin("TX").terms[0].effective_at == pd.Timestamp("2004-09-30 05:45Z")
    # The current amounts TAIFEX's margin page lists for its 2026/08/12 revision.
    latest = {
        product: (terms[-1].initial, terms[-1].maintenance)
        for product in ("TX", "MTX", "TMF")
        if (terms := taifex_index_margin(product).terms)
    }
    assert latest == {
        "TX": (701_000.0, 538_000.0),
        "MTX": (175_250.0, 134_500.0),
        "TMF": (35_050.0, 26_900.0),
    }
    for symbol, product in (("TXFR1", "TX"), ("MXFR2", "MTX"), ("TMFR1", "TMF")):
        assert get_product(product).margin is taifex_index_margin(product)
        config = RunConfig(
            strategy_name="x",
            symbols=[symbol],
            timeframe="D1",
            market="tw_futures",
            data_source="shioaji",
            account=AccountConfig(currency="TWD", initial_cash=1e6),
            mode="backtest",
        )
        assert resolve_symbol(config, symbol).margin is taifex_index_margin(product)


def test_a_revision_effective_on_a_closure_applies_after_the_next_regular_session() -> None:
    """TX's 2024-10-31 revision (322,000 to 338,000) fell on a typhoon closure:
    trading day 2024-11-01, whose night session opened 2024-10-30, keeps the
    old amount throughout, and 2024-11-04's first session takes the new one."""
    stamps = _h1([date(2024, 11, 1), date(2024, 11, 4)])
    first_new = next(
        i for i, ts in enumerate(stamps) if session_label(ts, CALENDAR) == date(2024, 11, 4)
    )
    for decided_on, amount in ((first_new - 2, 322_000.0), (first_new - 1, 338_000.0)):
        result = _registered(
            _frame("TXFR1", stamps, 20_000.0),
            _Script({decided_on: [_long("TXFR1", 1)]}),
            1_000_000.0,
        ).run()
        [opened] = [event for event in result.position_events if event.event_type == "open"]
        assert opened.initial_margin == pytest.approx(amount)


# ---------------------------------------------------------------------------
# Declared terms
# ---------------------------------------------------------------------------


def _contract_config(
    symbol: str = "PERP", *, balance: float = 10_000.0, **route: object
) -> RunConfig:
    return make_test_cfg(
        mode="backtest",
        symbols=[symbol],
        account=AccountConfig(currency="USDT", initial_cash=balance),
        instrument_overrides={
            symbol: {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "calendar_id": "24/7",
                **route,
            }
        },
        symbol_cost_overrides={symbol: {"multiplier": 1.0, "commission_rate": 0.0}},
    )


def _perp_frame(n: int = 6, price: float = 100.0) -> pd.DataFrame:
    stamps = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
    frame = _frame("PERP", stamps, price)
    frame["funding_rate"] = 0.0
    frame["funding_settled_at"] = stamps
    return frame


_PERP_TERMS = {"basis": "rate", "initial": 0.01, "maintenance": 0.005}
# The same rates as one bracket that holds up to 50,000 of notional.
_PERP_BRACKET = {"basis": "rate", "brackets": [bracket(50_000.0, 100.0, 0.005, 0.0)]}


def test_an_unregistered_contract_must_declare_its_margin() -> None:
    config = _contract_config()

    with pytest.raises(ValueError, match=r"'PERP' is a contract_perpetual with no margin spec"):
        resolve_symbol(config, "PERP")
    with pytest.raises(ValueError, match=r"instrument_overrides\['PERP'\]\['margin'\]"):
        Backtest(_perp_frame(), _Script({}), config=config)


@pytest.mark.parametrize("where", ["cost_overrides", "symbol_cost_overrides"])
@pytest.mark.parametrize(
    "key",
    [
        "long_margin_rate",
        "short_margin_rate",
        "maintenance_margin_rate",
        "long_margin_mode",
        "short_margin_mode",
    ],
)
def test_margin_keys_in_cost_overrides_are_refused(where: str, key: str) -> None:
    value: object = "fixed" if key.endswith("mode") else 0.2
    costs = {"multiplier": 1.0, key: value}
    overrides = (
        {"cost_overrides": costs}
        if where == "cost_overrides"
        else {"symbol_cost_overrides": {"BTCUSDT": costs}}
    )

    with pytest.raises(ValueError, match="margin is not a cost") as raised:
        make_test_cfg(**overrides)
    assert "instrument_overrides[symbol]['margin']" in str(raised.value)
    assert "instrument_overrides[symbol]['leverage']" in str(raised.value)


def test_a_registered_spec_cannot_be_replaced() -> None:
    """A run may not loosen margin: TX's schedule is TAIFEX's, refused as the config is built."""
    with pytest.raises(ValueError, match="may not loosen margin"):
        RunConfig(
            strategy_name="x",
            symbols=["TXFR1"],
            timeframe="D1",
            market="tw_futures",
            data_source="shioaji",
            account=AccountConfig(currency="TWD", initial_cash=1e6),
            mode="backtest",
            instrument_overrides={"TXFR1": {"margin": {**_PERP_TERMS, "basis": "per_contract"}}},
        )


def test_leverage_only_tightens_a_rate_basis_spec() -> None:
    """At 1% initial margin 600 units at 100 need 600; at 5x they need 12,000,
    more than the 10,000 balance. Maintenance stays the spec's, and a leverage
    above the spec's maximum (1 / 0.01) would loosen it, so the config refuses it."""

    def run(leverage: float | None):
        route: dict[str, object] = {"margin": _PERP_TERMS}
        if leverage is not None:
            route["leverage"] = leverage
        config = _contract_config(**route)
        result = Backtest(_perp_frame(), _Script({0: [_long("PERP", 600.0)]}), config=config).run()
        return resolve_symbol(config, "PERP"), result

    loose, opened = run(None)
    assert [event.event_type for event in opened.position_events][:1] == ["open"]

    tight, refused = run(5.0)
    assert tight.leverage == 5.0
    assert [(entry.initial, entry.maintenance) for entry in tight.margin.terms] == [(0.2, 0.005)]
    assert not [event for event in refused.position_events if event.event_type == "open"]
    assert _skip_reasons(refused) == ["insufficient_margin"]

    assert loose.margin.terms[0].initial == 0.01
    at_maximum, _ = run(100.0)
    assert at_maximum.margin.terms == loose.margin.terms
    with pytest.raises(ValueError, match="exceeds the 100 the margin terms allow"):
        _contract_config(margin=_PERP_TERMS, leverage=200.0)


@pytest.mark.parametrize(
    ("route", "message"),
    [
        ({"margin": {**_PERP_TERMS, "basis": "per_contract"}, "leverage": 5}, "per-contract"),
        ({"instrument_type": "spot", "leverage": 5}, "spot"),
        ({"margin": _PERP_TERMS, "leverage": 0.5}, "at least 1"),
    ],
)
def test_leverage_is_refused_where_it_cannot_apply(route: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        config = _contract_config(**route)
        resolve_symbol(config, "PERP")


def test_an_entry_past_the_bracket_cap_is_refused() -> None:
    """The one bracket holds up to 50,000 of notional: 400 at 100 fits, adding
    200 more would pass the cap and is refused whole."""
    config = _contract_config(margin=_PERP_BRACKET)
    result = Backtest(
        _perp_frame(),
        _Script({0: [_long("PERP", 400.0)], 1: [_long("PERP", 200.0)]}),
        config=config,
    ).run()

    assert [event.event_type for event in result.position_events][:1] == ["open"]
    assert "add" not in [event.event_type for event in result.position_events]
    assert _skip_reasons(result) == ["margin_bracket_exceeded"]


# ---------------------------------------------------------------------------
# Notional brackets
# ---------------------------------------------------------------------------


def _maintenance(spec: MarginSpec, quantity: float, price: float) -> float:
    """Maintenance margin of one long of ``quantity`` at ``price``."""
    position = PositionState(
        symbol="PERP",
        side="long",
        entry_price=price,
        quantity=quantity,
        entry_at=START_OF_TIME,
        periods_held=0,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=price * quantity,
    )
    return calc_account_margin(
        0.0,
        {"PERP": position},
        get_price=lambda _symbol, _position: price,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: False,
        get_margin=lambda _symbol: spec,
        at=START_OF_TIME,
    ).maintenance_margin


def test_maintenance_follows_the_bracket_of_the_position_s_notional() -> None:
    """Binance's maintenance is the notional times its bracket's rate less that
    bracket's amount: 10 BTC at 26,000 hold 1,300 and 3,500,032.458 of notional
    71,200.81144 (its examples), a 10,000 position 40 (0.4%, not the 10% of the
    bracket 5x reaches), and the amounts keep it continuous at every cap."""
    spec = MarginSpec.declared(BTC_BRACKETS)
    brackets: list[dict[str, float]] = BTC_BRACKETS["brackets"]  # type: ignore[assignment]

    assert _maintenance(spec, 10.0, 26_000.0) == pytest.approx(1_300.0)
    assert _maintenance(spec, 1.0, 3_500_032.458) == pytest.approx(71_200.81144)
    assert _maintenance(spec, 0.1, 100_000.0) == pytest.approx(40.0)
    for below, above in pairwise(brackets):
        cap = below["notional_cap"]
        held = cap * below["maintenance"] - below["maintenance_amount"]
        assert cap * above["maintenance"] - above["maintenance_amount"] == pytest.approx(held)
        for notional in (cap * (1 - 1e-9), cap, cap * (1 + 1e-9)):
            assert _maintenance(spec, 1.0, notional) == pytest.approx(held)
    # A position grown past the last cap by price stays on the last bracket.
    assert _maintenance(spec, 1.0, 6e8) == pytest.approx(6e8 * 0.5 - 100_016_300)


@pytest.mark.parametrize(
    ("leverage", "opened", "added", "refused"),
    [
        (None, 0.5, 0.1, True),
        (50.0, 10.0, 0.5, True),
        (20.0, 10.0, 0.5, False),
    ],
    ids=["125x_up_to_50000", "50x_up_to_1000000", "20x_up_to_10000000"],
)
def test_an_entry_is_refused_only_past_the_cap_its_leverage_allows(
    leverage: float | None, opened: float, added: float, refused: bool
) -> None:
    """At 100,000 a BTC position may grow to the cap of the last bracket whose
    maximum leverage reaches the run's: the first bracket's highest without a
    setting. At 125x and at 50x the open lands on that cap, so the add passes
    it and is refused whole; at 20x the same add is admitted."""
    route: dict[str, object] = {"margin": BTC_BRACKETS}
    if leverage is not None:
        route["leverage"] = leverage
    result = Backtest(
        _perp_frame(price=100_000.0),
        _Script({0: [_long("PERP", opened)], 1: [_long("PERP", added)]}),
        config=_contract_config(balance=100_000.0, **route),
    ).run()

    fills = [(event.event_type, event.fill_quantity) for event in result.position_events]
    assert fills[0] == ("open", opened)
    assert (fills[1] == ("add", added)) is not refused
    assert _skip_reasons(result) == (["margin_bracket_exceeded"] if refused else [])


@pytest.mark.parametrize(
    ("leverage", "cap"),
    [
        (None, 50_000),
        (125.0, 50_000),
        (100.0, 250_000),
        (50.0, 1_000_000),
        (20.0, 10_000_000),
        (7.0, 20_000_000),
        (5.0, 50_000_000),
        (1.0, 500_000_000),
    ],
)
def test_a_leverage_s_cap_is_the_last_bracket_whose_maximum_reaches_it(
    leverage: float | None, cap: float
) -> None:
    """7x lies between the 10x and 5x brackets, so it reaches the 10x one."""
    spec = MarginSpec.declared(BTC_BRACKETS)
    if leverage is not None:
        spec = spec.with_leverage(leverage)

    assert spec.terms[0].notional_cap() == cap


def test_an_initial_rate_validation_admits_has_a_cap() -> None:
    """Validation admits an initial rate a hair below the first bracket's; the
    cap still finds that bracket, the two judged by one inequality (at 107x
    the two forms disagree in floating point)."""
    first = MarginBracket(
        notional_cap=100_000.0, max_leverage=107.0, maintenance=0.005, maintenance_amount=0.0
    )
    terms = MarginTerms(
        effective_at=START_OF_TIME,
        initial=first.initial * (1 - 1e-9),
        maintenance=0.005,
        brackets=(first,),
    )

    assert terms.notional_cap() == 100_000.0


# A venue's first two brackets, as live preflight reads them.
_VENUE = (
    MarginBracket(**bracket(50_000, 125, 0.004, 0)),
    MarginBracket(**bracket(600_000, 100, 0.005, 50)),
)


def _declared_terms(*brackets: dict[str, float], leverage: float | None = None) -> MarginTerms:
    spec = MarginSpec.declared({"basis": "rate", "brackets": list(brackets)})
    return (spec if leverage is None else spec.with_leverage(leverage)).terms[0]


def test_brackets_are_compared_at_the_venue_s_caps_too() -> None:
    """A declared cap one below the venue's leaves a one-unit stretch where the
    declared second bracket meets the venue's first."""
    terms = _declared_terms(
        bracket(49_999, 125, 0.004, 0), bracket(600_000, 100, 0.005, 49.999), leverage=100
    )

    comparison = compare_brackets(terms, _VENUE)

    assert comparison.looser == ()
    assert (
        "brackets[1].max_leverage 100 between 49999 and 50000 of notional is below the 125 of "
        "venue bracket 1"
    ) in comparison.stricter


def test_maintenance_stricter_early_does_not_offset_looser_later() -> None:
    """Declared maintenance crosses the venue's inside one stretch: above it at
    50,000 of notional, below it at 600,000."""
    terms = _declared_terms(
        bracket(30_000, 125, 0.004, 0), bracket(600_000, 100, 0.0046, 18), leverage=100
    )

    comparison = compare_brackets(terms, _VENUE)

    assert len(comparison.looser) == 1
    assert comparison.looser[0].startswith(
        "brackets[1] holds 2742 of maintenance margin at 600000 of notional, below the 2950"
    )
    assert any(
        entry.startswith("brackets[1] holds 212 of maintenance margin at 50000 of notional, above")
        for entry in comparison.stricter
    )


@pytest.mark.parametrize(
    ("declared", "leverage", "message"),
    [
        pytest.param(
            (
                bracket(50_000, 125, 0.004, 0),
                bracket(600_000, 100, 0.005, 50),
                bracket(1_000_000, 100, 0.005, 50),
            ),
            100,
            "brackets[2].notional_cap lets an entry reach 1000000 of notional at leverage 100, "
            "above the 600000",
            id="past the venue's last cap",
        ),
        pytest.param(
            (bracket(50_000, 150, 0.004, 0),),
            None,
            "brackets[0].notional_cap lets an entry reach 50000 of notional at leverage 150, "
            "above the 0",
            id="no venue bracket reaches the leverage",
        ),
    ],
)
def test_a_cap_the_venue_does_not_allow_is_looser(
    declared: tuple[dict[str, float], ...], leverage: float | None, message: str
) -> None:
    comparison = compare_brackets(_declared_terms(*declared, leverage=leverage), _VENUE)

    assert comparison.looser[0].startswith(message)


@pytest.mark.parametrize(
    ("terms", "venue", "message"),
    [
        pytest.param(
            MarginTerms(effective_at=START_OF_TIME, initial=0.01, maintenance=0.005),
            _VENUE,
            "needs terms with brackets",
            id="flat terms",
        ),
        pytest.param(_declared_terms(bracket(50_000, 125, 0.004, 0)), (), "venue's", id="empty"),
        pytest.param(
            _declared_terms(bracket(50_000, 125, 0.004, 0)),
            (_VENUE[0], MarginBracket(**bracket(40_000, 100, 0.005, 50))),
            "venue bracket 2: notional caps must ascend strictly",
            id="caps descend",
        ),
        pytest.param(
            _declared_terms(bracket(50_000, 125, 0.004, 0)),
            (
                MarginBracket(**bracket(50_000, 100, 0.004, 0)),
                MarginBracket(**bracket(600_000, 125, 0.005, 50)),
            ),
            "venue bracket 2: max_leverage must not rise",
            id="max leverage rises",
        ),
    ],
)
def test_venue_brackets_that_are_no_table_are_refused(
    terms: MarginTerms, venue: tuple[MarginBracket, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        compare_brackets(terms, venue)


@pytest.mark.parametrize(("quantity", "placed"), [(10.0, True), (10.5, False)])
def test_live_planning_holds_an_entry_to_its_leverage_s_cap(quantity: float, placed: bool) -> None:
    """Live plans an order on the same admission: at 50x a BTC position may
    reach 1,000,000, so 10 at 100,000 goes out and 10.5 is never sent."""
    from tests.engine.live_factories import _HoldStrategy, _test_cfg, make_live_trader
    from tests.engine.test_live_runner import _broker_report, _mock_order_adapter

    adapter = _mock_order_adapter()
    adapter.place_order.side_effect = lambda signal: _broker_report(
        order_id=signal["client_order_id"], quantity=signal["quantity"], average=100_000.0
    )
    config = _test_cfg(
        mode="live",
        symbols=["PERP"],
        instrument_overrides={
            "PERP": {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "margin": BTC_BRACKETS,
                "leverage": 50,
            }
        },
    )
    bar_start = datetime(2026, 1, 1, tzinfo=UTC)
    events: list = []
    runner = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=config,
        clock=lambda: bar_start + timedelta(hours=1, seconds=5),
        cost_model=CostModel.zero(),
        on_runtime_event=events.append,
    )
    runner._cash = 100_000.0
    runner._last_prices = {"PERP": 100_000.0}
    runner._last_bar_ts = {"PERP": bar_start}

    runner._execute_live_decision(
        [_long("PERP", quantity)], {"PERP": {"close": 100_000.0, "volume": 1e4}}, bar_start
    )

    assert adapter.place_order.call_count == (1 if placed else 0)
    reasons = [event.detail.get("reason") for event in events]
    assert ("margin_bracket_exceeded" in reasons) is not placed


# ---------------------------------------------------------------------------
# Spot short-sale terms
# ---------------------------------------------------------------------------


def test_a_us_equity_short_is_called_at_finra_maintenance() -> None:
    """A short of 100 at 100 on 10,000 holds Reg T's 50% initial margin. At
    160 equity (4,000) is below FINRA's 30% maintenance (4,800): a call."""
    config = make_test_cfg(
        mode="backtest",
        symbols=["XYZ"],
        market="us_equity",
        data_source="test",
        account=AccountConfig(currency="USD", initial_cash=10_000.0),
        instrument_overrides={
            "XYZ": {
                "instrument_type": "spot",
                "currency": "USD",
                "calendar_id": "24/7",
                "data_adapter": "test",
            }
        },
        symbol_cost_overrides={
            "XYZ": {"multiplier": 1.0, "commission_rate": 0.0, "slippage_ticks": 0.0}
        },
    )
    stamps = pd.date_range("2026-01-01", periods=6, freq="h", tz="UTC")
    frame = _frame("XYZ", stamps, [100.0, 100.0, 160.0, 160.0, 160.0, 160.0])
    strategy = _Script({0: [OrderIntent(action="short", symbol="XYZ", quantity=100.0)]})
    result = Backtest(frame, strategy, config=config).run()

    [call] = [event for event in result.runtime_events if event.event_type == "margin_call"]
    assert call.detail["equity"] == pytest.approx(4_000.0)
    assert call.detail["maintenance_margin"] == pytest.approx(4_800.0)


# ---------------------------------------------------------------------------
# MarginSpec values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "message"),
    [
        ({"basis": "rate", "initial": 0.1}, "missing"),
        ({"basis": "rate", "initial": 0.1, "maintenance": 0.2}, "between 0 and"),
        ({"basis": "rate", "initial": 0.0, "maintenance": 0.0}, "positive"),
        ({"basis": "notional", "initial": 0.1, "maintenance": 0.05}, "basis"),
        ({**_PERP_BRACKET, "basis": "per_contract"}, "rate basis only"),
        ({**_PERP_TERMS, "max_notional": 50_000.0}, "unknown keys"),
        ({**_PERP_BRACKET, "initial": 0.01}, "the first bracket sets them"),
        ({"basis": "rate", "brackets": []}, "non-empty list"),
        (
            {"basis": "rate", "brackets": [{**bracket(1e5, 100, 0.005, 0), "cum": 0}]},
            "unknown keys",
        ),
        (
            {"basis": "rate", "brackets": [bracket(1e5, 100, 0.005, 0), bracket(5e4, 50, 0.01, 0)]},
            "ascend",
        ),
        (
            {"basis": "rate", "brackets": [bracket(1e5, 50, 0.005, 0), bracket(2e5, 100, 0.01, 0)]},
            "max_leverage must not rise",
        ),
        (
            {"basis": "rate", "brackets": [bracket(1e5, 100, 0.01, 0), bracket(2e5, 50, 0.005, 0)]},
            "must not fall",
        ),
        ({"basis": "rate", "brackets": [bracket(1e5, 100, 0.02, 0)]}, "between 0 and"),
        # Maintenance must start at zero and not jump at 100,000: 500 there
        # under either bracket needs an amount of 500, not 400.
        ({"basis": "rate", "brackets": [bracket(1e5, 100, 0.005, 10)]}, "jump at 0"),
        ({"basis": "rate", "brackets": [bracket(1e5, 100, 0.005, 1e-7)]}, "jump at 0"),
        (
            {
                "basis": "rate",
                "brackets": [bracket(1e5, 100, 0.005, 0), bracket(2e5, 50, 0.01, 400)],
            },
            "jump at 100000 of notional; 500 keeps it continuous",
        ),
        ({"basis": "rate", "initial": 0.1, "maintenance": 0.05, "rate": 1}, "unknown keys"),
    ],
)
def test_a_declared_spec_is_validated(declared: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        MarginSpec.declared(declared)


def test_a_declared_spec_is_constant_and_terms_ascend() -> None:
    spec = MarginSpec.declared({"basis": "rate", "initial": 0.1, "maintenance": 0.05})
    assert [entry.effective_at for entry in spec.terms] == [START_OF_TIME]

    first = MarginTerms(effective_at=datetime(2026, 1, 2, tzinfo=UTC), initial=2.0, maintenance=1.0)
    earlier = replace(first, effective_at=datetime(2026, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError, match="ascend"):
        MarginSpec(basis="per_contract", terms=(first, earlier))
    with pytest.raises(ValueError, match="timezone-aware"):
        MarginTerms(effective_at=datetime(2026, 1, 1), initial=2.0, maintenance=1.0)


def test_a_spot_long_requires_its_value_whatever_the_terms() -> None:
    spec = MarginSpec.declared({"basis": "rate", "initial": 0.5, "maintenance": 0.3})
    costs = CostModel.zero()
    at = datetime(2026, 1, 1, tzinfo=UTC)

    assert initial_requirement("long", 10.0, 100.0, costs, spec, spot=True, at=at) == 1_000.0
    assert initial_requirement("short", 10.0, 100.0, costs, spec, spot=True, at=at) == 500.0


# ---------------------------------------------------------------------------
# When terms are looked up
# ---------------------------------------------------------------------------


class _BuyTxOnce(Strategy):
    def __init__(self) -> None:
        self.bought = False

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if self.bought or "TXFR1" not in ctx.bars:
            return []
        self.bought = True
        return [_long("TXFR1", 1)]


@pytest.mark.parametrize("alongside", [False, True], ids=["alone", "with_a_24_7_symbol"])
def test_an_equity_point_takes_each_position_s_terms_at_its_own_bar_start(
    alongside: bool,
) -> None:
    """One TX contract bought on 700,000 falls to 19,100 on 2026-08-12's last
    regular bar (04:45 UTC), leaving 520,000: above that bar's maintenance
    (488,000) and below the 538,000 the revision sets from the 07:00 night
    session on. The call comes on the night bar, whether or not a 24/7 symbol
    makes the run decide in availability order, where that 04:45 bar's equity
    point falls at 05:45, the revision's instant."""
    from librae.core.market_data import MarketDataSubscription

    stamps = _h1([date(2026, 8, 11), date(2026, 8, 12), date(2026, 8, 13)])
    drop = stamps.get_loc(pd.Timestamp("2026-08-12 04:45Z"))
    prices = [20_000.0 if i < drop else 19_100.0 for i in range(len(stamps))]
    data = _frame("TXFR1", stamps, prices)
    subscriptions = [
        MarketDataSubscription(
            symbol="TXFR1",
            timeframe="H1",
            calendar_id=CALENDAR,
            session_mode="extended",
            data_source="shioaji",
            instrument_type="contract_monthly",
        )
    ]
    overrides: dict[str, dict[str, object]] = {}
    if alongside:
        hours = pd.date_range(stamps[0], stamps[-1], freq="h")
        data = pd.concat([data, _frame("COIN", hours, 100.0)]).sort_index()
        subscriptions.append(
            MarketDataSubscription(
                symbol="COIN",
                timeframe="H1",
                calendar_id="24/7",
                session_mode="extended",
                data_source="fixture",
                instrument_type="spot",
            )
        )
        overrides["COIN"] = {"instrument_type": "spot", "currency": "TWD", "calendar_id": "24/7"}
    result = Backtest(
        data,
        _BuyTxOnce(),
        initial_balance=700_000.0,
        currency="TWD",
        cost_model=replace(CostModel.zero(), multiplier=200.0),
        primary_subscriptions=tuple(subscriptions),
        instrument_overrides=overrides,
    ).run()

    calls = [event for event in result.runtime_events if event.event_type == "margin_call"]
    assert calls, "the revision's maintenance calls the account"
    assert pd.Timestamp(calls[0].ts) >= pd.Timestamp("2026-08-12 07:00Z")
    assert calls[0].detail["maintenance_margin"] == pytest.approx(538_000.0)


def _live_tx(balance: float):
    """A live TXFR1 run whose latest bar started 2026-08-12 04:45 UTC, the last
    regular bar before that day's revision (636,000 to 701,000), polled just
    after it closed."""
    from tests.engine.live_factories import _HoldStrategy, _test_cfg, make_live_trader
    from tests.engine.test_live_runner import _broker_report, _mock_order_adapter

    adapter = _mock_order_adapter()
    adapter.get_balance.return_value = {"free": balance, "used": 0.0, "total": balance}
    adapter.place_order.side_effect = lambda signal: _broker_report(
        order_id=signal["client_order_id"], quantity=signal["quantity"], average=20_000.0
    )
    config = _test_cfg(mode="live", symbols=["TXFR1"], market="tw_futures", data_source="shioaji")
    runner = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=config,
        clock=lambda: datetime(2026, 8, 12, 5, 45, 5, tzinfo=UTC),
        cost_model=replace(CostModel.zero(), multiplier=200.0),
    )
    runner._cash = balance
    runner._last_prices = {"TXFR1": 20_000.0}
    runner._last_bar_ts = {"TXFR1": datetime(2026, 8, 12, 4, 45, tzinfo=UTC)}
    return runner, adapter


@pytest.mark.parametrize(
    "event_key",
    [datetime(2026, 8, 12, 4, 45, tzinfo=UTC), datetime(2026, 8, 12, 5, 45, tzinfo=UTC)],
    ids=["one_grid_bar_start", "several_grids_availability"],
)
def test_live_plans_and_checks_free_balance_at_the_symbol_s_latest_bar_start(
    event_key: datetime,
) -> None:
    """A live event is keyed by its bar start on one grid and by its
    availability on several; either way one TX contract on 650,000 is planned
    and funded under the 636,000 its latest bar started under, as the
    decision's ctx.account showed, not the revision's 701,000."""
    runner, adapter = _live_tx(650_000.0)

    runner._execute_live_decision(
        [_long("TXFR1", 1)], {"TXFR1": {"close": 20_000.0, "volume": 1e4}}, event_key
    )

    assert adapter.place_order.call_count == 1
    assert runner._positions["TXFR1"].quantity == 1.0


def test_live_free_balance_check_takes_the_symbol_s_latest_bar_start() -> None:
    from librae.live.executor import OrderRequest

    runner, _adapter = _live_tx(1_000_000.0)
    request = OrderRequest(
        client_order_id="c-1",
        symbol="TXFR1",
        side="buy",
        quantity=1.0,
        order_type="market",
        submitted_at=datetime(2026, 8, 12, 5, 45, tzinfo=UTC),
        continuous_alias=True,
    )

    assert runner._margin_needed_by(request) == pytest.approx(636_000.0)


def test_a_fully_paid_spot_long_is_not_held_to_the_short_sale_bracket() -> None:
    """A spot symbol's declared terms, bracket included, govern its shorts: a
    long of 5,000 is paid in full and fills although it passes the 1,000 cap."""
    stamps = pd.date_range("2026-01-01", periods=6, freq="h", tz="UTC")
    terms = {"basis": "rate", "brackets": [bracket(1_000.0, 2.0, 0.3, 0.0)]}
    result = Backtest(
        _frame("XYZ", stamps, 100.0),
        _Script({0: [_long("XYZ", 50.0)]}),
        cost_model=CostModel.zero(),
        currency="USD",
        initial_balance=10_000.0,
        instrument_overrides={
            "XYZ": {"instrument_type": "spot", "currency": "USD", "margin": terms}
        },
    ).run()

    assert [event.event_type for event in result.position_events][:1] == ["open"]
    assert "margin_bracket_exceeded" not in _skip_reasons(result)


def test_a_rebalance_addition_past_the_bracket_is_cancelled_not_deferred() -> None:
    """A 100,000 target on a 50,000 bracket is refused on every bar, so a
    deferring rebalance cancels it at once instead of retrying it until its
    delay runs out."""
    from librae.core.run_config import ExecutionPolicy
    from librae.core.strategy import PortfolioWeights

    class _Target(Strategy):
        def on_bar(self, ctx: Context):
            return PortfolioWeights({"PERP": 10.0}) if ctx.period_index == 0 else []

    config = replace(
        _contract_config(margin=_PERP_BRACKET),
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None,
            max_rebalance_delay_bars=2,
            rebalance_residual_policy="defer_symbols",
        ),
    )
    result = Backtest(_perp_frame(), _Target(), config=config).run()

    assert not [event for event in result.position_events if event.event_type == "open"]
    reasons = _skip_reasons(result)
    assert reasons.count("margin_bracket_exceeded") == 1
    assert "rebalance_constrained_by_margin_bracket" in reasons


def _hourly(symbol_starts: list[datetime], close: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": pd.DatetimeIndex(symbol_starts),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1e6,
        }
    )


def test_a_held_symbol_whose_fill_cycle_never_committed_is_still_valued() -> None:
    """B filled on its 01:00 bar, but that cycle stopped before committing the
    bar (its features failed): the next event, A's alone, still values B, at
    the bar it executed on."""
    from tests.engine.live_factories import _test_cfg, make_live_runner

    start = datetime(2026, 1, 1, tzinfo=UTC)
    runner = make_live_runner(config=_test_cfg(mode="sim", symbols=["A", "B"]))
    runner._positions["B"] = PositionState(
        symbol="B",
        side="long",
        entry_price=100.0,
        quantity=1.0,
        entry_at=start + timedelta(hours=1),
        periods_held=0,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=100.0,
    )
    runner._cash -= 100.0
    runner._last_prices["B"] = 100.0
    runner._last_execution_bar_ts["B"] = start + timedelta(hours=1)
    runner._last_bar_ts = {"A": start + timedelta(hours=1)}

    bars = [start + timedelta(hours=hour) for hour in range(3)]
    runner._process_cycle({"A": _hourly(bars)}, bars[-1])

    assert runner._terms_times()["B"] == start + timedelta(hours=1)
    assert runner._positions["B"].quantity == 1.0
