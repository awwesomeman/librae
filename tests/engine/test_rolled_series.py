"""The TAIFEX roll schedule, the splice that follows it, and the point-in-time adjustment."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from librae import adjust_to_held_contract, roll_offset, splice_contract_bars
from librae.config.symbols import get_product
from librae.core.rolled_series import on_switch_session
from librae.core.taifex import taifex_roll_session
from librae.core.trading_calendar import (
    period_start,
    previous_session,
    session_bounds,
    session_label,
    sessions_in_range,
)
from librae.testing import validate_feature_causality

pytest.importorskip("exchange_calendars")

CALENDAR = "XTAIFEX"


@pytest.mark.parametrize(
    ("contract_month", "roll_session", "following_month"),
    [
        # the Tuesday before settlement on the third Wednesday
        ("202410", date(2024, 10, 15), "202411"),
        ("202409", date(2024, 9, 16), "202410"),  # Tuesday 09-17 closed (Mid-Autumn Festival)
        ("202102", date(2021, 2, 5), "202103"),  # the new-year closure precedes 02-17
        ("202301", date(2023, 1, 17), "202302"),  # settlement deferred past the closure to 01-30
        ("202602", date(2026, 2, 11), "202603"),  # settlement deferred to 02-23
        ("202612", date(2026, 12, 15), "202701"),  # across a year end
    ],
)
def test_a_month_rolls_on_the_session_before_its_final_settlement(
    contract_month: str, roll_session: date, following_month: str
) -> None:
    assert taifex_roll_session(contract_month) == roll_session
    product = get_product("TX")
    before = sessions_in_range(roll_session - timedelta(days=20), roll_session, CALENDAR)[-2]
    assert product.rolled_contract(before) == f"TX{contract_month}"
    assert product.rolled_contract(roll_session) == f"TX{following_month}"


def test_the_schedule_reaches_the_calendar_start() -> None:
    assert get_product("TX").rolled_contract(date(2000, 1, 4)) == "TX200001"


def test_the_deferred_months_hold_the_next_contract_through_the_closure() -> None:
    product = get_product("MTX")
    # Settlement of 202301 deferred to 01-30, so 202302 is held from 01-17 on
    # and through the settlement session itself.
    assert product.rolled_contract(date(2023, 1, 30)) == "MTX202302"
    assert product.rolled_contract(date(2023, 2, 13)) == "MTX202302"
    assert product.rolled_contract(date(2023, 2, 14)) == "MTX202303"


def test_the_schedule_refuses_a_day_that_is_not_a_session() -> None:
    with pytest.raises(ValueError, match="not a XTAIFEX session"):
        get_product("TX").rolled_contract(date(2026, 11, 21))  # a Saturday


# The 202611 contract rolls on 2026-11-17 and settles on 11-18.
SESSIONS = sessions_in_range(date(2026, 11, 12), date(2026, 11, 20), CALENDAR)
ROLL_SESSION = date(2026, 11, 17)


def _contract(stamps: pd.DatetimeIndex, level: float) -> pd.DataFrame:
    opens = level + np.arange(len(stamps), dtype=float)
    return pd.DataFrame(
        {"open": opens, "high": opens + 5, "low": opens - 5, "close": opens + 1, "volume": 10.0},
        index=pd.DatetimeIndex(stamps, name="datetime"),
    )


def _d1(session_mode: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(
        [
            period_start(
                pd.Timestamp(f"{day} 09:00", tz="Asia/Taipei"),
                "D1",
                CALENDAR,
                session_mode=session_mode,
            )
            for day in SESSIONS
        ]
    )


def _h1() -> pd.DatetimeIndex:
    stamps: set[pd.Timestamp] = set()
    for day in SESSIONS:
        first_open, final_close = session_bounds(day, CALENDAR)
        for ts in pd.date_range(first_open, final_close, freq="15min", inclusive="left"):
            try:
                if session_label(ts, CALENDAR) == day:
                    stamps.add(period_start(ts, "H1", CALENDAR))
            except ValueError:  # between the night and day segments
                continue
    return pd.DatetimeIndex(sorted(stamps))


@pytest.mark.parametrize(
    "stamps",
    [_d1("extended"), _d1("regular"), _d1("overnight"), _h1()],
    ids=["D1-extended", "D1-regular", "D1-overnight", "H1"],
)
def test_the_series_switches_at_the_first_bar_of_the_roll_session(
    stamps: pd.DatetimeIndex,
) -> None:
    expiring, following = _contract(stamps, 20_000.0), _contract(stamps, 20_100.0)

    spliced = splice_contract_bars({"TX202611": expiring, "TX202612": following}, "TX")

    switch = min(ts for ts in stamps if session_label(ts, CALENDAR) == ROLL_SESSION)
    held = spliced["contract"]
    assert (held[held.index < switch] == "TX202611").all()
    assert (held[held.index >= switch] == "TX202612").all()
    assert spliced.index.equals(stamps)
    pd.testing.assert_series_equal(
        spliced["open"],
        expiring["open"].where(stamps < switch, following["open"]),
        check_names=False,
    )
    previous_open = spliced["previous_contract_open"]
    assert previous_open.notna().sum() == 1
    assert previous_open[switch] == expiring.at[switch, "open"]


def test_the_splice_ignores_contracts_the_schedule_does_not_hold_there() -> None:
    stamps = _d1("extended")
    spliced = splice_contract_bars(
        {f"TX2026{month}": _contract(stamps, 20_000.0) for month in ("10", "11", "12")}, "TX"
    )
    assert list(dict.fromkeys(spliced["contract"])) == ["TX202611", "TX202612"]


def test_the_splice_refuses_a_contract_missing_between_its_first_and_last_bar() -> None:
    stamps = sessions_in_range(date(2026, 10, 12), date(2026, 11, 20), CALENDAR)
    d1 = pd.DatetimeIndex([session_bounds(day, CALENDAR)[0] for day in stamps])
    with pytest.raises(ValueError, match=r"holds \['TX202611'\]"):
        splice_contract_bars({"TX202610": _contract(d1, 1.0), "TX202612": _contract(d1, 2.0)}, "TX")


def test_the_splice_refuses_an_expiring_contract_without_a_bar_at_the_switch() -> None:
    stamps = _d1("extended")
    switch = stamps[SESSIONS.index(ROLL_SESSION)]
    expiring = _contract(stamps, 20_000.0).drop(index=switch)
    with pytest.raises(ValueError, match="TX202611 has no positive open"):
        splice_contract_bars({"TX202611": expiring, "TX202612": _contract(stamps, 1.0)}, "TX")


@pytest.mark.parametrize(
    ("contract", "frame", "message"),
    [
        ("MTX202611", _contract(_d1("extended"), 1.0), "not named"),
        ("TX2026-11", _contract(_d1("extended"), 1.0), "not named"),
        ("TX202611", _contract(_d1("extended"), 1.0).tz_localize(None), "timezone-aware"),
        ("TX202611", _contract(_d1("extended"), 1.0).drop(columns="open"), "'open'"),
        ("TX202611", _contract(_d1("extended"), 1.0).assign(contract="TX202612"), "another"),
    ],
)
def test_the_splice_refuses_a_malformed_frame(
    contract: str, frame: pd.DataFrame, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        splice_contract_bars({contract: frame}, "TX")


# Three rolls, 202609 to 202612, in daily bars with a spread at every switch.
LONG_SESSIONS = sessions_in_range(date(2026, 9, 1), date(2026, 12, 10), CALENDAR)
LONG_STAMPS = pd.DatetimeIndex([session_bounds(day, CALENDAR)[0] for day in LONG_SESSIONS])
ROLLED = splice_contract_bars(
    {
        f"TX2026{month:02d}": _contract(LONG_STAMPS, 20_000.0 + 70.0 * (month - 9))
        for month in range(9, 13)
    },
    "TX",
)


def test_the_offset_sums_the_spreads_of_the_switches_so_far() -> None:
    offset = roll_offset(ROLLED)
    assert list(dict.fromkeys(ROLLED["contract"])) == [
        f"TX2026{m}" for m in ("09", "10", "11", "12")
    ]
    assert offset.iloc[0] == 0.0
    assert offset.iloc[-1] == pytest.approx(3 * 70.0)
    # The forward-adjusted series moves as the rolled position does: no spread.
    forward = ROLLED["open"] - offset
    assert (forward.diff().dropna() == 1.0).all()


def test_the_adjustment_to_the_held_contract_uses_no_later_bar() -> None:
    offset = roll_offset(ROLLED)  # over the whole sample, later bars included
    for t in range(0, len(ROLLED), 7):
        as_of_t = adjust_to_held_contract(ROLLED.iloc[: t + 1])
        expected = ROLLED["close"].iloc[: t + 1] + offset.iloc[t] - offset.iloc[: t + 1]
        pd.testing.assert_series_equal(as_of_t["close"], expected, check_names=False)
        # The held contract's own prices are true at the decision bar.
        assert as_of_t["close"].iloc[-1] == ROLLED["close"].iloc[t]
    # Adjusting the whole sample instead carries the later rolls back.
    t = len(ROLLED) // 2
    whole = adjust_to_held_contract(ROLLED)
    assert not np.allclose(
        whole["close"].iloc[: t + 1], adjust_to_held_contract(ROLLED.iloc[: t + 1])["close"]
    )


def test_the_adjustment_does_not_depend_on_where_the_window_starts() -> None:
    end = len(ROLLED) - 5
    full = adjust_to_held_contract(ROLLED.iloc[: end + 1])
    switches = np.flatnonzero(ROLLED["previous_contract_open"].notna())
    assert len(switches) == 3
    for start in (1, 17, 30, 51, *switches, *(switches + 1)):
        window = adjust_to_held_contract(ROLLED.iloc[start : end + 1])
        pd.testing.assert_frame_equal(window, full.iloc[start:])


def test_forward_adjustment_is_causal_and_whole_sample_back_adjustment_is_not() -> None:
    def forward(bars: pd.DataFrame) -> pd.DataFrame:
        return (bars["close"] - roll_offset(bars)).to_frame("forward")

    def whole_sample(bars: pd.DataFrame) -> pd.DataFrame:
        return adjust_to_held_contract(bars)[["close"]]

    validate_feature_causality(forward, ROLLED)
    with pytest.raises(ValueError, match="differ from the full-history output"):
        validate_feature_causality(whole_sample, ROLLED)


@pytest.mark.parametrize(
    "broken",
    [
        ROLLED.assign(previous_contract_open=np.nan),
        ROLLED.assign(previous_contract_open=ROLLED["previous_contract_open"].fillna(1.0)),
        ROLLED.assign(previous_contract_open=ROLLED["previous_contract_open"] * -1),
        ROLLED.drop(columns="contract"),
    ],
    ids=["missing", "on every bar", "negative", "no contract"],
)
def test_the_adjustment_refuses_inconsistent_roll_columns(broken: pd.DataFrame) -> None:
    with pytest.raises(ValueError):
        roll_offset(broken)


def test_the_splice_refuses_a_new_contract_missing_its_roll_session() -> None:
    stamps = _d1("extended")
    switch = stamps[SESSIONS.index(ROLL_SESSION)]
    following = _contract(stamps, 20_100.0).drop(index=switch)
    with pytest.raises(ValueError, match="2026-11-17"):
        splice_contract_bars({"TX202611": _contract(stamps, 20_000.0), "TX202612": following}, "TX")


def test_the_splice_refuses_a_new_contract_missing_the_first_bars_of_its_roll_session() -> None:
    stamps = _h1()
    night = [
        ts
        for ts in stamps
        if session_label(ts, CALENDAR) == ROLL_SESSION
        and ts < session_bounds(ROLL_SESSION, CALENDAR, session_mode="regular")[0]
    ]
    following = _contract(stamps, 20_100.0).drop(index=night)
    with pytest.raises(ValueError, match="TX202611 has bars"):
        splice_contract_bars({"TX202611": _contract(stamps, 20_000.0), "TX202612": following}, "TX")


def test_the_splice_refuses_a_new_contract_without_an_open_at_the_switch() -> None:
    stamps = _d1("extended")
    switch = stamps[SESSIONS.index(ROLL_SESSION)]
    following = _contract(stamps, 20_100.0)
    following.loc[switch, "open"] = np.nan
    with pytest.raises(ValueError, match="TX202612 has no positive open"):
        splice_contract_bars({"TX202611": _contract(stamps, 20_000.0), "TX202612": following}, "TX")


@pytest.mark.parametrize(
    "broken",
    [
        ROLLED.assign(open=ROLLED["open"].where(ROLLED["previous_contract_open"].isna())),
        ROLLED.assign(contract=ROLLED["contract"].where(ROLLED.index != ROLLED.index[5])),
    ],
    ids=["switch open missing", "contract missing"],
)
def test_the_offset_refuses_a_switch_it_cannot_price(broken: pd.DataFrame) -> None:
    with pytest.raises(ValueError):
        roll_offset(broken)


def test_the_previous_session_skips_a_closure() -> None:
    # The new-year closure runs from 02-12 through 02-22.
    assert previous_session(date(2026, 2, 23), CALENDAR) == date(2026, 2, 11)
    assert previous_session(date(2026, 2, 11), CALENDAR) == date(2026, 2, 10)


def _taipei(*stamps: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex([pd.Timestamp(stamp, tz="Asia/Taipei") for stamp in stamps]).tz_convert(
        "UTC"
    )


@pytest.mark.parametrize(
    ("stamps", "expected"),
    [
        # The 17th's session opens at 15:00 on the 16th, and runs through its day session.
        (
            ("2026-11-16 13:44", "2026-11-16 15:00", "2026-11-17 04:59", "2026-11-17 13:44"),
            [False, True, True, True],
        ),
        (("2026-11-18 08:45", "2026-11-16 08:45"), [False, False]),
        # February's month rolls before the closure; the session after it holds March as well.
        (("2026-02-10 15:00", "2026-02-11 08:45", "2026-02-23 08:45"), [True, True, False]),
    ],
)
def test_a_bar_is_on_a_switch_session_when_its_session_first_holds_a_contract(
    stamps: tuple[str, ...], expected: list[bool]
) -> None:
    assert on_switch_session(_taipei(*stamps), "TX").tolist() == expected
