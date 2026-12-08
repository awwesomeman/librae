"""What a run pushes, to whom, how loud and in what words (``librae/live/alerts.py``).

Every event kind has one level, audience and name; a message is at most four
lines; only an action rings, and never in a simulation; a condition pushes
once and pairs a cleared action with one resolved message; pushes queued
together go out as one; data notices hold back while the account is
halted; and the daily digest reaches both audiences at its hour.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from librae.live.alerts import EVENTS, OUTBOX_SIZE, Alerts, DigestSnapshot, Level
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
        console_url: str | None = None,
        tz: str = "UTC",
        gate: threading.Event | None = None,
    ) -> None:
        self.now = START
        self.halted = False
        self.notifier = _Notifier(gate)
        self.alerts = Alerts(self.notifier, timezone=ZoneInfo(tz), console_url=console_url)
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


def test_the_strategy_channel_gets_only_trades_stops_and_its_digest():
    assert {kind for kind, spec in EVENTS.items() if spec.audience == "strategy"} == {
        "entry_long",
        "entry_short",
        "exit",
        "fills",
        "trading_stopped",
        "trading_resumed",
        "strategy_digest",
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
    run.alerts.fire("trading_stopped", "Manual Halt; positions kept: none.")
    run.settle()
    run.alerts.fire("trading_resumed", "halt reset")
    run.settle()
    run.alerts.resolve("trading_stopped")

    stopped, resumed = run.sent()
    assert stopped[1].startswith("🔴 [LIVE] demo_strategy·acct-1 — Stopped Trading")
    assert not stopped[2], "it rings in live"
    assert resumed[1].startswith("✅ [LIVE] demo_strategy·acct-1 — Resumed Trading")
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


def test_a_message_names_mode_strategy_account_and_event_then_reason_action_and_link():
    run = _Run(live=False, console_url="https://console.example")
    run.alerts.fire("order_stuck", "past its timeout", symbol="TXFR1", subject="c1")

    [(audience, text, _silent)] = run.sent()
    lines = text.split("\n")
    assert audience == "ops"
    assert lines == [
        "🔴 [SIM] demo_strategy·acct-1 — Order Stuck",
        "TXFR1: past its timeout",
        EVENTS["order_stuck"].action,
        "https://console.example",
    ]


def test_a_notice_without_action_or_link_is_two_lines():
    run = _Run()
    run.alerts.fire("stale_data", "latest bar late", symbol="TXFR1")

    [(_audience, text, _silent)] = run.sent()
    assert text.split("\n") == [
        "🟡 [LIVE] demo_strategy·acct-1 — Stale Data",
        "TXFR1: latest bar late",
    ]


def test_a_long_reason_is_cut_in_the_middle_to_one_line_keeping_both_ends():
    run = _Run()
    reason = "503 Service Unavailable\n" + "<html>" * 2_000 + " awaiting cancel for AAA"
    run.alerts.fire("poll_failing", reason)

    [(_audience, text, _silent)] = run.sent()
    line = text.split("\n")[1]
    assert len(line) == Alerts.REASON_CHARS
    assert line.startswith("503 Service Unavailable <html>")
    assert line.endswith("awaiting cancel for AAA")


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
        net_return=-0.002,
        periods_held=3,
    )

    entry, exit_ = run.sent()
    assert entry[0] == exit_[0] == "strategy"
    assert entry[2] and exit_[2]
    assert entry[1].startswith("[LIVE] demo_strategy·acct-1 — Entry Long\n")
    assert exit_[1].startswith("[LIVE] demo_strategy·acct-1 — Exit\n")
    assert "P&L -10,000.00 TWD (-0.20%)" in exit_[1]


def test_a_short_entry_has_its_own_title():
    run = _Run()
    run.alerts.entry(symbol="TXFR1", side="SHORT", price=1.0, quantity=1.0, notional=None)

    [(_audience, text, _silent)] = run.sent()
    assert text.startswith("[LIVE] demo_strategy·acct-1 — Entry Short\n")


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
        "[LIVE] demo_strategy·acct-1 — 2 Fills",
        "Entry Long — AAA: long opened @ 1.00",
        "Entry Short — BBB: short opened @ 2.00",
    ]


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
        run.alerts.fire("poll_failing", "3 cycles failed")
        run.settle()
    run.now = START + REPEAT_INTERVAL + timedelta(minutes=5)
    run.alerts.resolve("poll_failing")

    first, repeat, resolved = (text for _audience, text, _silent in run.sent())
    assert "still so" not in first
    assert "still so after 1h 0m, seen 61 times" in repeat
    assert resolved.split("\n")[0] == "✅ [LIVE] demo_strategy·acct-1 — Poll Failing Resolved"
    assert "cleared after 1h 5m, seen 61 times" in resolved


def test_a_resolution_is_silent():
    run = _Run()
    run.alerts.fire("poll_failing", "failing")
    run.settle()
    run.alerts.resolve("poll_failing")

    assert [silent for _audience, _text, silent in run.sent()] == [False, True]


def test_a_notice_pushes_once_and_its_resolution_is_only_counted():
    run = _Run()
    run.now = START
    for _ in range(3):
        run.alerts.fire("stale_data", "late", symbol="TXFR1")
        run.now += REPEAT_INTERVAL
    run.alerts.resolve("stale_data", symbol="TXFR1")

    assert len(run.sent()) == 1
    assert run.alerts._resolved["stale_data"] == 1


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
        lambda: run.alerts.fire(
            "trading_stopped", "Order Timeout Unresolved; positions kept: AAA +1."
        ),
        lambda: run.alerts.fire("fetch_failed", "3 failed fetches", symbol="BBB"),
    )

    sent = run.sent()
    assert [audience for audience, _text, _silent in sent] == ["ops", "ops", "strategy"]
    grouped = sent[1][1].split("\n")
    assert grouped[0] == "🟡 [SIM] demo_strategy·acct-1 — 2 Alerts"
    assert grouped[1:] == ["🟡 Stale Data — AAA: late", "🟡 Fetch Failed — BBB: 3 failed fetches"]
    assert "— Stopped Trading" in sent[2][1].split("\n")[0]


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
    assert merged[1].startswith("🔴 [LIVE] demo_strategy·acct-1 — 2 Alerts")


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
    assert rest[1].split("\n")[0].endswith("— 2 Alerts")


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


def test_data_notices_are_held_back_while_halted_and_counted():
    run = _Run()
    run.halted = True
    run.alerts.fire("stale_data", "late", symbol="AAA")
    run.alerts.fire("poll_failing", "failing")

    [(_audience, text, _silent)] = run.sent()
    assert "Poll Failing" in text
    assert run.alerts._counts["stale_data"] == 1


# --- Daily digest ---


def test_the_digest_is_due_at_eight_in_the_notification_time_zone():
    run = _Run(tz="Asia/Taipei")
    run.now = datetime(2026, 1, 5, 1, 0, tzinfo=UTC)  # 09:00 UTC+8
    assert not run.alerts.digest_due()
    run.now = datetime(2026, 1, 5, 23, 59, tzinfo=UTC)  # 07:59 UTC+8 next day
    assert not run.alerts.digest_due()
    run.now = datetime(2026, 1, 6, 0, 0, tzinfo=UTC)  # 08:00 UTC+8
    assert run.alerts.digest_due()


def test_the_digests_report_trades_to_the_strategy_and_events_to_ops():
    run = _Run(tz="Asia/Taipei")
    assert not run.alerts.digest_due()
    run.alerts.entry(symbol="TXFR1", side="LONG", price=100.0, quantity=1.0, notional=None)
    run.alerts.exit(
        symbol="TXFR1",
        side="long",
        entry_price=100.0,
        exit_price=110.0,
        net_pnl=2000.0,
        net_return=0.1,
        periods_held=2,
    )
    run.alerts.fire("stale_data", "late", symbol="TXFR1")
    run.alerts.resolve("stale_data", symbol="TXFR1")
    run.alerts.fire("order_stuck", "stuck", symbol="TXFR1", subject="c1")
    run.settle()
    run.now = datetime(2026, 1, 6, 0, 0, tzinfo=UTC)
    assert run.alerts.digest_due()
    run.alerts.send_digest(
        DigestSnapshot(
            positions={"TXFR1": -1.0},
            equity=1_002_000.0,
            equity_change=2000.0,
            bars=96,
            state="running",
        )
    )

    *_, (strategy_audience, strategy, silent_a), (ops_audience, ops, silent_b) = run.sent()
    assert (strategy_audience, ops_audience) == ("strategy", "ops")
    assert silent_a and silent_b
    assert strategy.split("\n") == [
        "[LIVE] demo_strategy·acct-1 — Daily Digest",
        "Since 2026-01-05 09:00 UTC+8: 1 entries, 1 exits, realized P&L +2,000.00 TWD",
        "Positions: TXFR1 -1 · Equity 1,002,000.00 TWD (+2,000.00 over 96 bars)",
    ]
    assert ops.split("\n") == [
        "[LIVE] demo_strategy·acct-1 — Daily Digest",
        "State: running · Unresolved: Order Stuck (TXFR1)",
        "Since 2026-01-05 09:00 UTC+8: Order Stuck 1, Stale Data 1 (1 resolved)",
    ]
    assert not run.alerts.digest_due(), "the next window starts"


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
    assert "RINGS" in printed


def test_the_ops_digest_lists_at_most_five_items_a_line():
    run = _Run()
    run.alerts.digest_due()
    for symbol in ("A", "B", "C", "D", "E", "F", "G"):
        run.alerts.fire("stale_data", "late", symbol=symbol)
        run.alerts.fire("exit_skipped", "x", symbol=symbol)
    run.alerts.fire("poll_failing", "failing")
    for kind in ("fetch_failed", "fetch_degraded", "reconciliation_skipped", "entries_paused"):
        run.alerts.fire(kind, "x")
    run.settle()
    run.now = START + timedelta(days=1)
    run.alerts.send_digest(
        DigestSnapshot(positions={}, equity=1.0, equity_change=0.0, bars=1, state="running")
    )

    *_, (_audience, ops, _silent) = run.sent()
    unresolved, counts = ops.split("\n")[1:3]
    assert unresolved == (
        "State: running · Unresolved: Stale Data (A, B, C, D, E, F, G), Poll Failing, "
        "Fetch Failed, Fetch Degraded, Reconciliation Skipped, and 1 more"
    )
    assert counts.startswith("Since 2026-01-05 01:00 UTC: Exit Skipped 7, Stale Data 7,")
    assert counts.endswith(", and 2 more")


@pytest.mark.parametrize(
    ("tz", "label"),
    [
        ("UTC", "UTC"),
        ("Asia/Taipei", "UTC+8"),
        ("America/New_York", "UTC-5"),
        ("Asia/Kolkata", "UTC+5:30"),
    ],
)
def test_times_carry_their_utc_offset(tz, label):
    run = _Run(tz=tz)
    assert run.alerts.format_time(START).endswith(f" {label}")
