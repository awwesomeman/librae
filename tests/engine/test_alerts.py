"""What a run pushes, to whom, how loud and in what words (``librae/live/alerts.py``).

Every event kind has one level, audience and name; a message is Telegram HTML
with one fact a line; only an action rings, and never in a simulation; a
condition pushes once and pairs a cleared action with one resolved message;
pushes queued together go out as one; data notices hold back while the
account is halted; and the weekly summary reaches the strategy chat on Saturday morning.
"""

from __future__ import annotations

import html
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest
from librae.live.alerts import (
    EVENTS,
    OUTBOX_SIZE,
    Alerts,
    Level,
    SummarySnapshot,
    _num,
    _span,
    format_exact,
)
from librae.live.persistent_alerts import REPEAT_INTERVAL

START = datetime(2026, 1, 5, 1, 0, tzinfo=UTC)


class _Notifier:
    """Records what it sends; with ``gate``, the first send waits until the gate opens."""

    enabled = True

    def __init__(self, gate: threading.Event | None = None) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.gate = gate
        self.sending = threading.Event()

    def send_message(self, text: str, *, audience: str, silent: bool) -> None:
        self.sending.set()
        if self.gate is not None:
            self.gate.wait(10)
        self.sent.append((audience, text, silent))


class _Run:
    """An ``Alerts`` bound to a run, with a clock and halt state in hand.

    ``settle`` between pushes keeps them separate, as events far apart are.
    """

    def __init__(
        self,
        *,
        live: bool = True,
        tz: str = "UTC",
        gate: threading.Event | None = None,
    ) -> None:
        self.now = START
        self.halted = False
        self.notifier = _Notifier(gate)
        self.alerts = Alerts(self.notifier, timezone=ZoneInfo(tz))
        self.alerts.bind(
            strategy="demo_strategy",
            account="acct-1",
            live=live,
            currency="TWD",
            clock=lambda: self.now,
            inhibited=lambda: self.halted,
        )

    def settle(self) -> None:
        """Wait until the sender has taken every push."""
        taken(self.alerts)

    def sent(self) -> list[tuple[str, str, bool]]:
        """Every message delivered, once the sender has stopped."""
        self.settle()
        self.alerts.close()
        return self.notifier.sent


def fields(text: str) -> list[str]:
    """The lines inside a message's expandable quote."""
    inner = re.search(r"<blockquote expandable>(.*?)</blockquote>", text, re.DOTALL)
    return inner.group(1).split("\n") if inner else []


def title(text: str) -> str:
    return text.split("\n")[0]


def taken(alerts: Alerts) -> None:
    deadline = time.monotonic() + 5
    while alerts._outbox and time.monotonic() < deadline:
        time.sleep(0.005)


# --- The registry ---


@pytest.mark.parametrize("kind", sorted(EVENTS))
def test_every_event_kind_has_a_level_an_audience_and_a_short_title_case_name(kind):
    spec = EVENTS[kind]
    assert isinstance(spec.level, Level)
    assert spec.audience in ("strategy", "ops")
    assert spec.name and len(spec.name) <= 30
    assert all(word[0].isupper() for word in spec.name.replace("-", " ").split())


def test_no_two_kinds_of_one_audience_share_a_name():
    names = [(spec.audience, spec.name) for spec in EVENTS.values()]
    assert len(names) == len(set(names))


def test_the_strategy_channel_has_event_kinds_only_for_stops_and_its_summary():
    assert {kind for kind, spec in EVENTS.items() if spec.audience == "strategy"} == {
        "trading_stopped",
        "trading_resumed",
        "strategy_summary",
    }
    assert [
        kind
        for kind, spec in EVENTS.items()
        if spec.level is Level.ACTION and spec.audience == "strategy"
    ] == ["trading_stopped"]


def test_only_three_marks_exist():
    run = _Run()
    marks = {"🔴", "🟡", "✅"}
    for kind, spec in EVENTS.items():
        if spec.glyph:
            assert spec.glyph in marks, kind
    run.alerts.fire("trading_stopped", "flat", key="Manual Halt")
    run.settle()
    run.alerts.fire("trading_resumed", "halt reset")
    run.settle()
    run.alerts.resolve("trading_stopped")

    stopped, resumed = run.sent()
    assert title(stopped[1]) == "🔴 <b>Stopped Trading · Manual Halt</b>"
    assert not stopped[2], "it rings in live"
    assert resumed[1].split("\n") == [
        "✅ <b>Resumed Trading</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE</blockquote>",
    ]
    assert resumed[2]


def test_an_unknown_kind_is_logged_not_raised(caplog):
    run = _Run()
    run.alerts.fire("no_such_event", "x")

    assert "Notification fire failed" in caplog.text
    assert run.sent() == []


def test_every_kind_the_code_fires_is_registered():
    """A typo would only be logged at run time, so the call sites are checked here."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "librae"
    fired = set()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        fired |= set(
            re.findall(r"\.(?:fire|resolve|adopt|clear|hold|retain)\(\s*\"([a-z_]+)\"", text)
        )
    assert fired
    assert fired <= set(EVENTS), fired - set(EVENTS)


# --- The template ---


def test_a_message_is_a_bold_title_and_one_quote_of_labelled_fields():
    run = _Run(live=False)
    run.alerts.fire(
        "order_stuck", "past its timeout", symbol="TXFR1", subject="c1", key="TXFR1 order timeout"
    )

    [(audience, text, _silent)] = run.sent()
    assert audience == "ops"
    assert text.split("\n") == [
        "🔴 <b>Order Stuck · TXFR1 order timeout</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: SIM",
        f"Action: {EVENTS['order_stuck'].action}",
        "Reason: past its timeout</blockquote>",
    ]


def test_a_notice_has_no_action_field():
    run = _Run()
    run.alerts.fire("stale_data", "latest bar late", symbol="TXFR1")

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n") == [
        "🟡 <b>Stale Data · TXFR1</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "Reason: latest bar late</blockquote>",
    ]


def test_the_account_shows_on_the_ops_chat_for_broker_kinds_only():
    run = _Run()
    run.alerts.fire("broker_session_lost", "gone", key="session lost")
    run.settle()
    run.alerts.fire("poll_failing", "failing")
    run.settle()
    run.alerts.entry(symbol="TXFR1", side="LONG", price=1.0, quantity=1.0, notional=5.0)

    broker, other, trade = (text for _audience, text, _silent in run.sent())
    assert fields(broker)[-1] == "Account: acct-1"
    assert "Account" not in other
    assert "acct-1" not in trade


def test_a_headline_key_defaults_to_the_symbol_and_is_absent_without_either():
    run = _Run()
    run.alerts.fire("stale_data", "late", symbol="TXFR1")
    run.settle()
    run.alerts.fire("poll_failing", "failing")

    stale, poll = (title(text) for _audience, text, _silent in run.sent())
    assert stale == "🟡 <b>Stale Data · TXFR1</b>"
    assert poll == "🔴 <b>Poll Failing</b>"


def test_a_long_reason_is_cut_at_the_end_and_the_key_is_clipped():
    run = _Run()
    reason = "503 Service Unavailable\n" + "<html>" * 2_000 + " awaiting cancel for AAA"
    run.alerts.fire("poll_failing", reason, key="503 Service Unavailable <html> " * 3)

    [(_audience, text, _silent)] = run.sent()
    assert title(text).startswith("🔴 <b>Poll Failing · 503 Service Unavailable &lt;html&gt;")
    assert title(text).endswith("…</b>")
    reason_line = html.unescape(fields(text)[3]).removeprefix("Reason: ")
    assert len(reason_line) == Alerts.REASON_CHARS
    assert reason_line.startswith("503 Service Unavailable <html>")
    assert reason_line.endswith("…")


def test_a_reason_with_markup_characters_is_escaped_in_every_message_form():
    run = _Run()
    run.alerts.fire("order_stuck", "<b>x</b> & y > z", symbol="A&B", subject="c1")

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n") == [
        "🔴 <b>Order Stuck · A&amp;B</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        f"Action: {EVENTS['order_stuck'].action}",
        "Reason: &lt;b&gt;x&lt;/b&gt; &amp; y &gt; z</blockquote>",
    ]
    ElementTree.fromstring(f"<m>{text.replace(' expandable', '')}</m>")


def test_a_group_and_a_stopped_message_escape_their_values_too():
    run = _Run(gate=threading.Event())
    run.alerts.fire("stale_data", "first", symbol="AAA")
    _queued_behind_a_send(
        run,
        lambda: run.alerts.fire("halted", "Risk <Limit>: a&b", content="x", key="Risk <Limit>"),
        lambda: run.alerts.fire("poll_failing", "x < y", key="x < y"),
        lambda: run.alerts.fire("trading_stopped", "A&B +1 kept", key="Risk <Limit>"),
    )

    _first, group, stopped = run.sent()
    assert group[1].split("\n")[3:] == [
        "🔴 Halted · Risk &lt;Limit&gt;",
        "🔴 Poll Failing · x &lt; y</blockquote>",
    ]
    assert title(stopped[1]) == "🔴 <b>Stopped Trading · Risk &lt;Limit&gt;</b>"
    assert fields(stopped[1])[2:] == [
        "Position: A&amp;B +1 kept",
        "Resumes: after an operator resets the halt",
    ]


def test_a_group_shows_each_events_key_result_only():
    run = _Run(gate=threading.Event())
    run.alerts.entry(symbol="AAA", side="LONG", price=1.0, quantity=1.0, notional=None)
    _queued_behind_a_send(
        run,
        lambda: run.alerts.fire("trading_stopped", "flat", key="Order Timeout Unresolved"),
        lambda: run.alerts.entry(symbol="BBB", side="LONG", price=2.0, quantity=1.0, notional=9.0),
    )

    _first, group = run.sent()
    assert group[1].split("\n") == [
        "🔴 <b>2 updates</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "🔴 Stopped Trading · Order Timeout Unresolved",
        "Open Long 1 BBB @ 2</blockquote>",
    ]


def test_the_strategy_account_and_trade_symbols_are_escaped():
    run = _Run()
    run.alerts.bind(
        strategy="a<b>&c",
        account="acct<1>",
        live=True,
        currency="TWD",
        clock=lambda: run.now,
        inhibited=lambda: False,
    )
    run.alerts.entry(symbol="X&Y", side="LONG", price=1.0, quantity=1.0, notional=None)
    run.settle()
    run.alerts.exit(
        symbol="<Z>",
        side="long",
        entry_price=1.0,
        exit_price=2.0,
        net_pnl=1.0,
        net_return=100.0,
        entry_at=START,
        exit_at=START + timedelta(minutes=5),
    )
    run.settle()
    run.alerts.fire("flatten_failed", "x", key="x")

    entry, exit_, failed = run.sent()
    assert entry[1].split("\n") == [
        "<b>Open Long 1 X&amp;Y @ 1</b>",
        "<blockquote expandable>Strategy: a&lt;b&gt;&amp;c",
        "Mode: LIVE</blockquote>",
    ]
    assert title(exit_[1]) == "<b>Close Long &lt;Z&gt; @ 2</b>"
    assert fields(failed[1])[-1] == "Account: acct&lt;1&gt;"


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        ("Order Timeout Unresolved: TXFR1 order 7 did not end", "TXFR1 order 7 did not end"),
        ("TXFR1: Close Without Mark: exit of 1 skipped", "exit of 1 skipped"),
        ("KeyError: 'close'; positions kept: none.", "'close'; positions kept: none."),
        (
            "3 cycles in a row failed, the last TimeoutError: x",
            "3 cycles in a row failed, the last TimeoutError: x",
        ),
        ("latest M1 bar late", "latest M1 bar late"),
        ("Only A Title:", "Only A Title:"),
    ],
)
def test_a_reason_does_not_repeat_the_code_or_symbol_the_title_says(reason, shown):
    run = _Run()
    run.alerts.fire("halted", reason, key="whatever")

    [(_audience, text, _silent)] = run.sent()
    assert f"Reason: {html.escape(shown, quote=False)}" in fields(text)


def test_a_title_keeps_the_start_of_its_cause_within_its_width():
    run = _Run()
    run.alerts.fire("halted", "x", content="a", key="Order Timeout Unresolved " + "x" * 200)

    [(_audience, text, _silent)] = run.sent()
    title = html.unescape(text.split("\n")[0])
    key = title.removeprefix("🔴 <b>Halted · ").removesuffix("</b>")
    assert key.startswith("Order Timeout Unresolved xxx")
    assert key.endswith("…")
    assert len(key) == Alerts.KEY_CHARS


def test_a_clipped_reason_never_cuts_an_entity_or_a_tag():
    run = _Run()
    # Every character escapes to five, and a cut anywhere in the middle lands
    # inside the escaped text if it were clipped after escaping.
    reason = "&" * 500 + "<" * 500
    run.alerts.fire("poll_failing", reason, key=reason)

    [(_audience, text, _silent)] = run.sent()
    reason_line = fields(text)[3].removeprefix("Reason: ")
    for line in (title(text).removeprefix("🔴 <b>").removesuffix("</b>"), reason_line):
        assert re.fullmatch(r"(?:&amp;|&lt;|&gt;| |…|·|[^&<>])*", line), line
    assert len(html.unescape(reason_line)) == Alerts.REASON_CHARS
    ElementTree.fromstring(f"<m>{text.replace(' expandable', '')}</m>")


# --- Loudness ---


def test_an_action_rings_in_live_and_a_notice_is_silent():
    run = _Run(live=True)
    run.alerts.fire("halted", "Manual Halt: desk", content="Manual Halt")
    run.settle()
    run.alerts.fire("stale_data", "late", symbol="TXFR1")

    assert [silent for _audience, _text, silent in run.sent()] == [False, True]


def test_a_simulation_never_rings():
    run = _Run(live=False)
    run.alerts.fire("halted", "Manual Halt: desk")

    [(_audience, _text, silent)] = run.sent()
    assert silent


def test_trades_go_to_the_strategy_channel_silently_with_signed_pnl():
    run = _Run()
    run.alerts.entry(symbol="TXFR1", side="LONG", price=23450.0, quantity=1.0, notional=None)
    run.settle()
    run.alerts.exit(
        symbol="TXFR1",
        side="long",
        entry_price=23450.0,
        exit_price=23400.0,
        net_pnl=-10000.0,
        net_return=-0.2,
        entry_at=START,
        exit_at=START + timedelta(hours=3, minutes=12),
        quantity=1.0,
    )

    entry, exit_ = run.sent()
    assert entry[0] == exit_[0] == "strategy"
    assert entry[2] and exit_[2]
    assert entry[1].split("\n") == [
        "<b>Open Long 1 TXFR1 @ 23,450</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE</blockquote>",
    ]
    assert exit_[1].split("\n") == [
        "<b>Close Long 1 TXFR1 @ 23,400</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "P&amp;L: -10,000 TWD (-0.20%)",
        "Open price: 23,450",
        "Held: 3h 12m</blockquote>",
    ]


@pytest.mark.parametrize(
    ("elapsed", "shown"),
    [
        (timedelta(seconds=30), "<1m"),
        (timedelta(minutes=42), "42m"),
        (timedelta(hours=1), "1h"),
        (timedelta(hours=1, minutes=12), "1h 12m"),
        (timedelta(days=2), "2d"),
        (timedelta(days=2, hours=4, minutes=9), "2d 4h"),
    ],
)
def test_a_duration_shows_its_largest_unit_and_the_next_when_not_zero(elapsed, shown):
    assert _span(elapsed) == shown


def test_a_partial_close_reads_as_a_reduction_and_holding_time_uses_its_two_largest_units():
    run = _Run()
    for held in (timedelta(minutes=42), timedelta(days=2, hours=4, minutes=9)):
        run.alerts.exit(
            symbol="TXFR1",
            side="short",
            entry_price=1.0,
            exit_price=2.0,
            net_pnl=1.0,
            net_return=0.0,
            entry_at=START,
            exit_at=START + held,
            quantity=2.5,
            partial=True,
        )
        run.settle()

    first, second = run.sent()
    assert first[1].split("\n")[0] == "<b>Reduce Short 2.5 TXFR1 @ 2</b>"
    assert fields(first[1])[-1] == "Held: 42m"
    assert fields(second[1])[-1] == "Held: 2d 4h"


def test_a_fill_booked_with_estimated_fees_says_so():
    run = _Run()
    run.alerts.entry(
        symbol="MXFR1",
        side="LONG",
        price=34902.0,
        quantity=1.0,
        notional=None,
        fees_estimated=True,
    )
    run.settle()
    run.alerts.exit(
        symbol="MXFR1",
        side="long",
        entry_price=34902.0,
        exit_price=34910.0,
        net_pnl=330.0,
        net_return=0.02,
        entry_at=START,
        exit_at=START + timedelta(minutes=15),
        quantity=1.0,
        fees_estimated=True,
    )
    run.settle()
    run.alerts.fills(
        [
            {"type": "entry", "symbol": "MXFR1", "side": "LONG", "price": 1.0},
            {
                "type": "entry",
                "symbol": "TXFR1",
                "side": "LONG",
                "price": 2.0,
                "fees_estimated": True,
            },
        ]
    )

    entry, exit_, batch = run.sent()
    assert fields(entry[1])[-1] == "Fees: estimated from the cost model"
    assert fields(exit_[1])[-1] == "Fees: estimated from the cost model"
    assert fields(batch[1])[-2:] == [
        "Open Long MXFR1 @ 1",
        "Open Long TXFR1 @ 2 · fees estimated",
    ]


def test_a_short_entry_has_its_own_title():
    run = _Run()
    run.alerts.entry(symbol="TXFR1", side="SHORT", price=1.0, quantity=1.0, notional=None)

    [(_audience, text, _silent)] = run.sent()
    assert title(text) == "<b>Open Short 1 TXFR1 @ 1</b>"


def test_an_entry_shows_its_notional_on_its_own_line_and_an_add_says_so():
    run = _Run()
    run.alerts.entry(
        symbol="MXFR1", side="LONG_ADD", price=38625.0, quantity=2.5, notional=1_931_250.0
    )

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n") == [
        "<b>Add Long 2.5 MXFR1 @ 38,625</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "Notional: ~1,931,250 TWD</blockquote>",
    ]


@pytest.mark.parametrize(
    ("value", "signed", "shown"),
    [
        (38625.0, False, "38,625"),
        (51698.5, False, "51,698.5"),
        (1234.567, False, "1,234.57"),
        (0.1 + 0.2, False, "0.3"),
        (3200.0, True, "+3,200"),
        (-10000.0, True, "-10,000"),
        (-0.001, True, "+0"),
        (0.0, True, "+0"),
        (-0.001, False, "0"),
        (1_000_000.0, False, "1,000,000"),
    ],
)
def test_numbers_have_at_most_two_decimals_and_no_trailing_zeros(value, signed, shown):
    assert _num(value, signed=signed) == shown


def test_several_fills_are_one_unmarked_message():
    run = _Run()
    run.alerts.fills(
        [
            {"type": "entry", "symbol": "AAA", "side": "LONG", "price": 1.0},
            {"type": "entry", "symbol": "BBB", "side": "SHORT", "price": 2.0},
        ]
    )

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n") == [
        "<b>2 trades filled</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "Open Long AAA @ 1",
        "Open Short BBB @ 2</blockquote>",
    ]


def test_a_group_of_fills_shows_each_closes_pnl():
    run = _Run()
    run.alerts.fills(
        [
            {
                "type": "exit",
                "symbol": "AAA",
                "side": "long",
                "entry_price": 1.0,
                "exit_price": 2.0,
                "net_pnl": 3750.0,
                "net_return": 0.19,
                "entry_at": START,
                "exit_at": START + timedelta(hours=1),
                "quantity": 1.0,
            },
            {"type": "entry", "symbol": "BBB", "side": "SHORT", "price": 2.0},
        ]
    )

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n")[3:] == [
        "Close Long 1 AAA @ 2 · +3,750 TWD",
        "Open Short BBB @ 2</blockquote>",
    ]


@pytest.mark.parametrize(
    ("value", "signed", "shown"),
    [
        (0.004, False, "0.004"),
        (0.00001234, False, "0.00001234"),
        (38625.0, False, "38,625"),
        (51698.5, False, "51,698.5"),
        (0.1 + 0.2, False, "0.3"),
        (1234567.891, False, "1,234,567.891"),
        (-0.004, True, "-0.004"),
        (2.0, True, "+2"),
        (0.0, True, "+0"),
        (1e-12, False, "0"),
    ],
)
def test_quantities_and_prices_keep_up_to_eight_decimals(value, signed, shown):
    assert format_exact(value, signed=signed) == shown


def test_a_small_quantity_and_a_sub_cent_price_are_not_rounded_away():
    run = _Run()
    run.alerts.entry(symbol="BTCUSDT", side="LONG", price=0.00001234, quantity=0.004, notional=5.0)
    run.settle()
    run.alerts.exit(
        symbol="BTCUSDT",
        side="long",
        entry_price=0.00001234,
        exit_price=0.00001301,
        net_pnl=0.0,
        net_return=5.0,
        entry_at=START,
        exit_at=START + timedelta(hours=1),
        quantity=0.004,
    )
    run.settle()
    run.alerts.send_summary(SummarySnapshot(positions={"BTCUSDT": 0.004}, equity=1.0))

    entry, exit_, summary = run.sent()
    assert title(entry[1]) == "<b>Open Long 0.004 BTCUSDT @ 0.00001234</b>"
    assert title(exit_[1]) == "<b>Close Long 0.004 BTCUSDT @ 0.00001301</b>"
    assert "Open price: 0.00001234" in fields(exit_[1])
    assert "Position: BTCUSDT +0.004" in fields(summary[1])


def test_a_record_is_never_pushed():
    run = _Run()
    run.alerts.fire("run_started", "run r1")
    run.alerts.fire("halt_progress", "Halt Persisted")

    assert run.sent() == []


# --- Dedup and resolution ---


def test_an_action_pushes_once_repeats_hourly_and_resolves_once_with_its_duration():
    run = _Run()
    for minutes in range(0, 61):
        run.now = START + timedelta(minutes=minutes)
        run.alerts.fire("poll_failing", "3 cycles failed", key="3 cycles failed")
        run.settle()
    run.now = START + REPEAT_INTERVAL + timedelta(minutes=5)
    run.alerts.resolve("poll_failing")

    first, repeat, resolved = (text for _audience, text, _silent in run.sent())
    assert title(repeat) == "🔴 <b>Poll Failing · 3 cycles failed</b>"
    assert fields(first)[2:] == [
        f"Action: {EVENTS['poll_failing'].action}",
        "Reason: 3 cycles failed",
    ]
    assert fields(repeat)[2:] == [
        f"Action: {EVENTS['poll_failing'].action}",
        "Reason: 3 cycles failed",
        "Ongoing: 1h",
        "Seen: 61 times",
    ]
    assert title(resolved) == "✅ <b>Poll Failing resolved · after 1h 5m</b>"
    assert fields(resolved)[2:] == ["Seen: 61 times"]


def test_a_resolution_is_silent():
    run = _Run()
    run.alerts.fire("poll_failing", "failing")
    run.settle()
    run.alerts.resolve("poll_failing")

    assert [silent for _audience, _text, silent in run.sent()] == [False, True]


def test_a_notice_pushes_once_and_its_resolution_is_not_pushed():
    run = _Run()
    run.now = START
    for _ in range(3):
        run.alerts.fire("stale_data", "late", symbol="TXFR1")
        run.now += REPEAT_INTERVAL
    run.alerts.resolve("stale_data", symbol="TXFR1")

    assert len(run.sent()) == 1


def test_changed_content_is_a_new_problem():
    run = _Run()
    run.alerts.fire("halted", "A: x", content="A")
    run.settle()
    run.alerts.fire("halted", "B: y", content="B")

    assert len(run.sent()) == 2


def test_one_kind_keeps_a_problem_per_symbol_and_subject():
    run = _Run()
    run.alerts.fire("order_stuck", "stuck", symbol="AAA", subject="c1")
    run.settle()
    run.alerts.fire("order_stuck", "stuck", symbol="AAA", subject="c2")
    run.settle()
    run.alerts.retain("order_stuck", {"c2"})
    run.alerts.resolve("order_stuck", symbol="AAA", subject="c2")

    texts = [text for _audience, text, _silent in run.sent()]
    assert len(texts) == 3, "c1 dropped without a resolution, c2 resolved"
    assert texts[-1].startswith("✅ ")


def test_a_happening_pushes_every_time():
    run = _Run()
    for _ in range(2):
        run.alerts.fire("exit_skipped", "no mark", symbol="AAA")
        run.settle()

    assert len(run.sent()) == 2


# --- Grouping ---


def _queued_behind_a_send(run: _Run, *pushes) -> None:
    """Make ``pushes`` while the sender is busy with a first one, then let it go on."""
    run.notifier.sending.wait(5)
    for push in pushes:
        push()
    run.notifier.gate.set()


def test_pushes_queued_together_go_out_as_one_message_per_audience():
    run = _Run(live=False, gate=threading.Event())
    run.alerts.fire("halted", "Order Timeout Unresolved: AAA", content="timeout")
    _queued_behind_a_send(
        run,
        lambda: run.alerts.fire("stale_data", "late", symbol="AAA"),
        lambda: run.alerts.fire("trading_stopped", "AAA +1 kept", key="Order Timeout Unresolved"),
        lambda: run.alerts.fire("fetch_failed", "3 failed fetches", symbol="BBB"),
    )

    sent = run.sent()
    assert [audience for audience, _text, _silent in sent] == ["ops", "ops", "strategy"]
    grouped = sent[1][1].split("\n")
    assert grouped == [
        "🟡 <b>2 alerts</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: SIM",
        "🟡 Stale Data · AAA",
        "🟡 Fetch Failed · BBB</blockquote>",
    ]
    assert sent[2][1].split("\n") == [
        "🔴 <b>Stopped Trading · Order Timeout Unresolved</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: SIM",
        "Position: AAA +1 kept",
        "Resumes: after an operator resets the halt</blockquote>",
    ]


def test_pushes_far_apart_go_out_separately():
    run = _Run()
    for symbol in ("AAA", "BBB", "CCC"):
        run.alerts.fire("exit_skipped", "x", symbol=symbol)
        run.settle()

    assert len(run.sent()) == 3


def test_a_group_rings_when_any_of_it_does():
    run = _Run(live=True, gate=threading.Event())
    run.alerts.fire("stale_data", "late", symbol="AAA")
    _queued_behind_a_send(
        run,
        lambda: run.alerts.fire("fetch_failed", "failing", symbol="AAA"),
        lambda: run.alerts.fire("poll_failing", "failing"),
    )

    first, merged = run.sent()
    assert first[2], "the lone notice is silent"
    assert not merged[2]
    assert title(merged[1]) == "🔴 <b>2 alerts</b>"


def test_close_sends_what_is_queued_as_one_message():
    run = _Run(gate=threading.Event())
    run.alerts.fire("stale_data", "late", symbol="AAA")
    run.notifier.sending.wait(5)
    run.alerts.fire("fetch_failed", "failing", symbol="AAA")
    run.alerts.fire("poll_failing", "failing")
    run.notifier.gate.set()
    run.alerts.close()

    first, rest = run.notifier.sent
    assert "Stale Data" in first[1]
    assert title(rest[1]) == "🔴 <b>2 alerts</b>"


def test_a_full_queue_drops_the_oldest_and_counts_it(caplog):
    notifier = _BlockingNotifier()
    alerts = Alerts(notifier)
    alerts.fire("exit_skipped", "first", symbol="AAA")
    notifier.sending.wait(5)  # the sender is stuck on it
    for index in range(OUTBOX_SIZE + 10):
        alerts.fire("exit_skipped", f"x{index}", symbol="AAA")

    assert len(alerts._outbox) == OUTBOX_SIZE
    assert alerts._dropped == 10
    assert "x10" in str(alerts._outbox[0]), "the oldest went first"
    notifier.release.set()
    alerts.close()
    assert "dropped while the queue was full" in caplog.text


def test_close_is_bounded_idempotent_and_ends_the_sender(caplog):
    notifier = _BlockingNotifier()
    alerts = Alerts(notifier)
    alerts.fire("poll_failing", "being sent")
    alerts.fire("exit_skipped", "queued", symbol="AAA")

    started = time.monotonic()
    alerts.close(timeout=0.2)
    alerts.close(timeout=0.2)
    assert time.monotonic() - started < 2
    assert "unsent at shutdown" in caplog.text

    notifier.release.set()
    alerts._sender.join(5)
    assert not alerts._sender.is_alive(), "the sender ends once its send returns"
    assert len(notifier.sent) <= 1, "nothing queued is sent after close gave up"


@pytest.mark.parametrize("failure", ["raises", "sleeps"])
def test_a_failing_or_slow_send_does_not_reach_the_caller(failure):
    class _Bad:
        enabled = True

        def send_message(self, text, *, audience, silent):
            if failure == "raises":
                raise RuntimeError("telegram down")
            time.sleep(1)

    alerts = Alerts(_Bad())
    started = time.monotonic()
    for _ in range(5):
        alerts.fire("exit_skipped", "x", symbol="AAA")
        alerts.entry(symbol="AAA", side="LONG", price=1.0, quantity=1.0, notional=None)
    assert time.monotonic() - started < 0.5
    alerts.close(timeout=0.1)


def test_a_sender_that_cannot_start_fails_the_construction(monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr("threading.Thread.start", refuse)
    with pytest.raises(RuntimeError, match="can't start"):
        Alerts(_Notifier())


class _BlockingNotifier:
    enabled = True

    def __init__(self) -> None:
        self.release = threading.Event()
        self.sending = threading.Event()
        self.sent: list[str] = []

    def send_message(self, text: str, *, audience: str, silent: bool) -> None:
        self.sending.set()
        self.release.wait(10)
        self.sent.append(text)


# --- Inhibition ---


def test_data_notices_are_held_back_while_halted():
    run = _Run()
    run.halted = True
    run.alerts.fire("stale_data", "late", symbol="AAA")
    run.alerts.fire("poll_failing", "failing")

    [(_audience, text, _silent)] = run.sent()
    assert "Poll Failing" in text
    assert "Stale Data" not in text


# --- Weekly summary ---


def test_the_summary_is_due_on_saturday_at_nine_in_the_notification_time_zone():
    run = _Run(tz="Asia/Taipei")
    run.now = datetime(2026, 1, 5, 1, 0, tzinfo=UTC)  # Monday 09:00 UTC+8
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 9, 16, 59, tzinfo=UTC)  # Saturday 00:59 UTC+8
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 10, 0, 59, tzinfo=UTC)  # Saturday 08:59 UTC+8
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 10, 1, 0, tzinfo=UTC)  # Saturday 09:00 UTC+8
    assert run.alerts.summary_due()


def test_a_summary_sent_on_saturday_starts_a_window_that_ends_the_next_saturday():
    run = _Run(tz="Asia/Taipei")
    run.alerts.summary_due()
    run.now = datetime(2026, 1, 10, 1, 5, tzinfo=UTC)  # Saturday 09:05 UTC+8
    assert run.alerts.summary_due()
    run.alerts.send_summary(SummarySnapshot(positions={}, equity=1.0))
    run.now = datetime(2026, 1, 16, 16, 0, tzinfo=UTC)  # Saturday 00:00 UTC+8
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 17, 1, 0, tzinfo=UTC)
    assert run.alerts.summary_due()


def test_a_run_started_on_sunday_gets_its_first_summary_the_next_saturday():
    run = _Run(tz="Asia/Taipei")
    run.now = datetime(2026, 1, 3, 16, 0, tzinfo=UTC)  # Sunday 00:00 UTC+8
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 9, 16, 0, tzinfo=UTC)  # Saturday 00:00 UTC+8, six days on
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 1, 10, 1, 0, tzinfo=UTC)  # Saturday 09:00 UTC+8
    assert run.alerts.summary_due()


def test_the_summary_hour_holds_across_a_daylight_saving_change():
    run = _Run(tz="America/New_York")
    run.now = datetime(2026, 3, 7, 15, 0, tzinfo=UTC)  # Saturday 10:00 EST, after 09:00
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 3, 14, 12, 59, tzinfo=UTC)  # Saturday 08:59 EDT, clocks went forward
    assert not run.alerts.summary_due()
    run.now = datetime(2026, 3, 14, 13, 0, tzinfo=UTC)  # Saturday 09:00 EDT
    assert run.alerts.summary_due()


def test_the_summary_reports_the_weeks_trades_to_the_strategy_chat_only():
    run = _Run(tz="Asia/Taipei")
    assert not run.alerts.summary_due()
    run.alerts.entry(symbol="TXFR1", side="LONG", price=100.0, quantity=1.0, notional=None)
    run.alerts.exit(
        symbol="TXFR1",
        side="long",
        entry_price=100.0,
        exit_price=110.0,
        net_pnl=2000.0,
        net_return=10.0,
        entry_at=START,
        exit_at=START + timedelta(hours=2),
    )
    run.alerts.fire("stale_data", "late", symbol="TXFR1")
    run.alerts.resolve("stale_data", symbol="TXFR1")
    run.alerts.fire("order_stuck", "stuck", symbol="TXFR1", subject="c1")
    run.settle()
    run.now = datetime(2026, 1, 10, 1, 0, tzinfo=UTC)
    assert run.alerts.summary_due()
    run.alerts.send_summary(SummarySnapshot(positions={"TXFR1": -1.0}, equity=1_002_000.0))

    *_, (audience, strategy, silent) = run.sent()
    assert audience == "strategy"
    assert silent
    assert strategy.split("\n") == [
        "<b>Weekly Summary · +2,000 TWD</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "Trades: 1 entry · 1 exit",
        "Equity: 1,002,000 TWD",
        "Position: TXFR1 -1</blockquote>",
    ]
    assert not [text for aud, text, _ in run.sent() if aud == "ops" and "Summary" in text]
    assert not run.alerts.summary_due(), "the next window starts"


def test_a_quiet_week_reads_flat():
    run = _Run(tz="Asia/Taipei")
    run.alerts.summary_due()
    run.now = START + timedelta(days=7)
    run.alerts.send_summary(SummarySnapshot(positions={}, equity=1_000_000.0))

    *_, (_a, strategy, _s) = run.sent()
    assert strategy.split("\n") == [
        "<b>Weekly Summary · +0 TWD</b>",
        "<blockquote expandable>Strategy: demo_strategy",
        "Mode: LIVE",
        "Trades: 0 entries · 0 exits",
        "Equity: 1,000,000 TWD",
        "Position: flat</blockquote>",
    ]


def test_the_rehearsal_script_has_a_sample_of_every_event_kind(capsys):
    """``scripts/rehearse_alerts.py`` is how a person reviews every message before it ships."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "rehearse_alerts.py"
    spec = importlib.util.spec_from_file_location("rehearse_alerts", path)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    assert set(script.SAMPLES) | script.OWN_CALLS == set(EVENTS)
    script.print_samples(strategy="s", account="a", live=True)
    printed = capsys.readouterr().out
    for spec_ in EVENTS.values():
        assert spec_.name in printed
    assert "Open Long" in printed and "Close Long" in printed
    assert "RINGS" in printed


@pytest.mark.parametrize(
    ("tz", "shown"),
    [
        ("UTC", "2026-01-05 01:00"),
        ("Asia/Taipei", "2026-01-05 09:00"),
        ("America/New_York", "2026-01-04 20:00"),
        ("Asia/Kolkata", "2026-01-05 06:30"),
    ],
)
def test_times_are_local_to_the_notification_time_zone_without_a_label(tz, shown):
    run = _Run(tz=tz)
    assert run.alerts.format_time(START) == shown
