"""The Shioaji simulation certification script, run against a fake paper venue.

The venue stands in for Shioaji's simulation server: it rests limit orders,
fills market orders whole on the next status refresh, refuses a price
outside the contract's limits, and holds every order and position across
logins. No real Shioaji call is made.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "certify_shioaji_simulation", ROOT / "scripts" / "certify_shioaji_simulation.py"
)
assert _spec is not None and _spec.loader is not None
cert = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cert  # dataclasses resolve the module's annotations through it
_spec.loader.exec_module(cert)

API_KEY = "sim-api-key-0001"
SECRET_KEY = "sim-secret-key-0002"
ENV = {"SHIOAJI_API_KEY": API_KEY, "SHIOAJI_SECRET_KEY": SECRET_KEY, "SHIOAJI_SANDBOX": "true"}
ACCOUNT = SimpleNamespace(
    account_id="9A95XYZ1",
    person_id="A123456789",
    broker_id="F002000",
    username="Paper Trader",
    signed=False,
)
IDENTIFIERS = (API_KEY, SECRET_KEY, "9A95XYZ1", "A123456789", "F002000", "Paper Trader")
# A Tuesday morning, a Saturday, and ten minutes before Tuesday's day close (Taipei).
IN_SESSION = pd.Timestamp("2026-12-15 10:00", tz="Asia/Taipei").tz_convert(UTC)
CLOSED = pd.Timestamp("2026-12-19 12:00", tz="Asia/Taipei").tz_convert(UTC)
NEAR_CLOSE = pd.Timestamp("2026-12-15 13:35", tz="Asia/Taipei").tz_convert(UTC)


class PaperVenue:
    """The simulation server's state, shared by every client logged in to it."""

    def __init__(self, *, reject: str = "fail_status", margin=(1_000_000.0, 900_000.0)):
        self.reject = reject  # fail_status | raise | accept
        self.margin = margin
        self.last = 20_000.0
        self.trades: list[SimpleNamespace] = []
        self.position = 0
        self.remaining_bytes = 499_999_000
        # Positions reported under the alias code alone, so the routes disagree.
        self.alias_only = False
        # What a position read reports, when it is not the position itself.
        self.view = None
        # Orders a status refresh leaves out, as a venue running late would.
        self.hidden: set[str] = set()
        self.clients: list[FakeClient] = []
        self.hook = lambda name, venue: None
        limits = {"limit_down": 18_000.0, "limit_up": 22_000.0, "delivery_month": "202701"}
        self.contracts = {
            "TXFR1": SimpleNamespace(
                code="TXFR1", target_code="TXFA7", security_type="FUT", **limits
            ),
            "TXFA7": SimpleNamespace(code="TXFA7", target_code="", security_type="FUT", **limits),
        }

    def place(self, sdk, contract, order) -> SimpleNamespace:
        in_band = contract.limit_down <= order.price <= contract.limit_up
        out_of_band = order.price_type == "LMT" and not in_band
        if out_of_band and self.reject == "raise":
            raise sdk.BadRequestError(f"price outside limits for account {ACCOUNT.account_id}")
        number = f"ord{len(self.trades) + 1}"
        trade = SimpleNamespace(
            contract=SimpleNamespace(code=contract.target_code or contract.code),
            order=SimpleNamespace(
                id=number,
                quantity=order.quantity,
                custom_field=order.custom_field,
                action=order.action,
                price=order.price,
                price_type=order.price_type,
                order_type=order.order_type,
            ),
            status=SimpleNamespace(
                id=number, status="PendingSubmit", order_quantity=0, deal_quantity=0, deals=[]
            ),
            cancel_requested=False,
        )
        if out_of_band and self.reject == "fail_status":
            trade.status.status = "Failed"
            trade.status.order_quantity = order.quantity
        self.trades.append(trade)
        return trade

    def advance(self) -> None:
        for trade in self.trades:
            status, order = trade.status, trade.order
            if status.status == "PendingSubmit":
                status.order_quantity = order.quantity
                buy = order.action == "Buy"
                marketable = order.price_type == "MKT" or (
                    order.price >= self.last if buy else order.price <= self.last
                )
                if marketable:
                    status.status = "Filled"
                    status.deal_quantity = order.quantity
                    # The fields of shioaji's Deal, which carries no fee.
                    status.deals = [
                        SimpleNamespace(
                            seq="000001",
                            price=self.last,
                            quantity=order.quantity,
                            ts=0.0,
                            datetime=datetime(2026, 12, 15, 2, 0, tzinfo=UTC),
                        )
                    ]
                    self.position += order.quantity if buy else -order.quantity
                else:
                    status.status = "Submitted"
            if trade.cancel_requested and status.status == "Submitted":
                status.status = "Cancelled"

    def open_trades(self) -> list[SimpleNamespace]:
        return [t for t in self.trades if t.status.status in ("PendingSubmit", "Submitted")]


class FakeClient:
    """One ``sj.Shioaji`` client: its own login and trade cache."""

    def __init__(self, sdk, venue: PaperVenue, simulation) -> None:
        self._sdk = sdk
        self._venue = venue
        self.simulation = simulation
        self.logged_in = False
        self._cache: list[SimpleNamespace] = []
        self.contracts = SimpleNamespace(
            get=venue.contracts.get,
            info=lambda contract: SimpleNamespace(delivery_month=contract.delivery_month),
        )
        venue.clients.append(self)

    def _call(self, name: str) -> None:
        self._venue.hook(name, self._venue)
        if not self.logged_in:
            raise self._sdk.AuthError("Not logged in")

    @property
    def futopt_account(self):
        return ACCOUNT if self.logged_in else None

    stock_account = None

    def set_event_callback(self, callback) -> None:
        pass

    def login(self, api_key, secret_key, **_kwargs):
        assert (api_key, secret_key) == (API_KEY, SECRET_KEY)
        self.logged_in = True
        return [ACCOUNT]

    def logout(self) -> None:
        self._venue.hook("logout", self._venue)
        self.logged_in = False

    def list_accounts(self):
        return [ACCOUNT]

    def usage(self):
        self._call("usage")
        return SimpleNamespace(
            connections=1,
            bytes=1_000,
            limit_bytes=500_000_000,
            remaining_bytes=self._venue.remaining_bytes,
        )

    def place_order(self, contract, order):
        self._call("place_order")
        trade = self._venue.place(self._sdk, contract, order)
        self._cache.append(trade)
        return trade

    def update_status(self, account=None, *, trade=None) -> None:
        self._call("update_status")
        self._venue.advance()
        if trade is None:
            self._cache = [t for t in self._venue.trades if t.order.id not in self._venue.hidden]

    def list_trades(self):
        return list(self._cache)

    def cancel_order(self, trade):
        self._call("cancel_order")
        trade.cancel_requested = True
        return trade

    def list_positions(self, account=None):
        self._call("list_positions")
        held = self._venue.position if self._venue.view is None else self._venue.view(self._venue)
        if not held:
            return []
        return [
            SimpleNamespace(
                code="TXFR1" if self._venue.alias_only else "TXFA7",
                direction="Buy" if held > 0 else "Sell",
                quantity=abs(held),
                price=self._venue.last,
                pnl=0.0,
            )
        ]

    def margin(self):
        self._call("margin")
        if self._venue.margin == "raise":
            raise self._sdk.ShioajiValueError("margin unavailable")
        equity, available = self._venue.margin
        return SimpleNamespace(equity=equity, available_margin=available)


def _fake_sdk(venue: PaperVenue) -> ModuleType:
    sdk = ModuleType("shioaji")
    sdk.__version__ = "0.0-fake"
    sdk.ShioajiError = type("ShioajiError", (Exception,), {})
    for name, bases in {
        "AuthError": (sdk.ShioajiError,),
        "BadRequestError": (sdk.ShioajiError,),
        "SystemMaintenance": (sdk.ShioajiError,),
        "ShioajiConnectionError": (sdk.ShioajiError, ConnectionError),
        "ShioajiTimeoutError": (sdk.ShioajiError, TimeoutError),
        "ShioajiValueError": (sdk.ShioajiError, ValueError),
    }.items():
        setattr(sdk, name, type(name, bases, {}))
    sdk.Action = SimpleNamespace(Buy="Buy", Sell="Sell")
    sdk.FuturesPriceType = SimpleNamespace(LMT="LMT", MKT="MKT")
    sdk.StockPriceType = SimpleNamespace(LMT="LMT", MKT="MKT")
    sdk.OrderType = SimpleNamespace(ROD="ROD", IOC="IOC", FOK="FOK")
    sdk.FuturesOrder = lambda **kwargs: SimpleNamespace(**kwargs)
    sdk.StockOrder = lambda **kwargs: SimpleNamespace(**kwargs)
    sdk.Shioaji = lambda simulation=None: FakeClient(sdk, venue, simulation)
    return sdk


class Clock:
    def __init__(self, start: pd.Timestamp) -> None:
        self.at = start

    def now(self) -> pd.Timestamp:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += pd.Timedelta(seconds=seconds)


@pytest.fixture
def venue(monkeypatch) -> PaperVenue:
    venue = PaperVenue()
    monkeypatch.setitem(sys.modules, "shioaji", _fake_sdk(venue))
    return venue


def _run(start: pd.Timestamp = IN_SESSION, argv=(), environ=ENV, clock: Clock | None = None):
    clock = clock or Clock(start)
    lines: list[str] = []
    status, report = cert.run(
        list(argv), environ=environ, now=clock.now, sleep=clock.sleep, log=lines.append
    )
    return status, report, lines


def _steps(report) -> dict[str, dict]:
    return {step["name"]: step for step in report["steps"]}


# -- refusals -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"SHIOAJI_CA_PATH": ""}, "SHIOAJI_CA_PATH is set"),
        ({"SHIOAJI_CA_PASSWORD": "x"}, "SHIOAJI_CA_PASSWORD is set"),
        ({"SHIOAJI_PERSON_ID": "x"}, "SHIOAJI_PERSON_ID is set"),
        ({"SHIOAJI_SANDBOX": "false"}, "SHIOAJI_SANDBOX must be true"),
        ({"SHIOAJI_SANDBOX": None}, "SHIOAJI_SANDBOX must be true"),
        ({"SHIOAJI_SECRET_KEY": None}, "SHIOAJI_SECRET_KEY is required"),
    ],
)
def test_an_environment_with_real_order_credentials_or_no_simulation_is_refused(
    venue, change, problem
):
    environ = {**ENV, **change}
    environ = {name: value for name, value in environ.items() if value is not None}

    status, report, lines = _run(environ=environ)

    assert status == 2 and report is None
    assert any(problem in line for line in lines)
    assert venue.clients == []  # refused before any client was built


def test_the_clean_environment_has_no_problems():
    assert cert.environment_problems(ENV) == []


def test_only_a_simulation_client_can_be_built_inside_the_guard(venue):
    sdk = sys.modules["shioaji"]
    original = sdk.Shioaji

    with cert.simulation_only(sdk):
        for kwargs in ({}, {"simulation": False}, {"simulation": None}):
            with pytest.raises(cert.SimulationNotConfirmed):
                sdk.Shioaji(**kwargs)
        client = sdk.Shioaji(simulation=True)

    assert client.simulation is True
    assert sdk.Shioaji is original
    assert venue.clients == [client]


def test_an_adapter_reporting_production_is_refused_and_logged_out(venue, monkeypatch):
    monkeypatch.setattr(cert.ShioajiAdapter, "__init__", _production_init)

    with pytest.raises(cert.SimulationNotConfirmed, match="production"):
        cert.SimulationOrderAdapter(API_KEY, SECRET_KEY)

    assert [client.logged_in for client in venue.clients] == [False]


def test_an_adapter_on_a_client_the_guard_did_not_build_is_refused(venue, monkeypatch):
    def paper_init_outside_the_guard(self, credentials, simulation=False, *, trading_enabled=False):
        self._api = FakeClient(sys.modules["shioaji"], venue, simulation=True)
        self._api.login(api_key=API_KEY, secret_key=SECRET_KEY)
        self._execution_environment = "paper"
        self._read_only = True

    monkeypatch.setattr(cert.ShioajiAdapter, "__init__", paper_init_outside_the_guard)

    with (
        cert.simulation_only(sys.modules["shioaji"]),
        pytest.raises(cert.SimulationNotConfirmed, match="not built as a simulation one"),
    ):
        cert.SimulationOrderAdapter(API_KEY, SECRET_KEY)

    assert [client.logged_in for client in venue.clients] == [False]


def _production_init(self, credentials, simulation=False, *, trading_enabled=False):
    self._api = sys.modules["shioaji"].Shioaji(simulation=True)
    self._api.login(api_key=API_KEY, secret_key=SECRET_KEY)
    self._execution_environment = "production"
    self._read_only = True


# -- helpers ------------------------------------------------------------------


def test_the_redactor_replaces_known_values_everywhere_and_longest_first():
    redact = cert.Redactor(["ABCD", "ABCDEF", "xy", ""])

    assert redact({"ABCDEF": ["id ABCDEF and ABCD", ("xy",)], "n": 3}) == {
        "<redacted>": ["id <redacted> and <redacted>", ["xy"]],
        "n": 3,
    }


@pytest.mark.parametrize(
    ("at", "close"),
    [
        (IN_SESSION, pd.Timestamp("2026-12-15 13:45", tz="Asia/Taipei")),
        (
            pd.Timestamp("2026-12-15 20:00", tz="Asia/Taipei"),
            pd.Timestamp("2026-12-16 05:00", tz="Asia/Taipei"),
        ),
        (pd.Timestamp("2026-12-15 08:40", tz="Asia/Taipei"), None),  # pre-open
        (CLOSED, None),
    ],
)
def test_segment_close_follows_the_taifex_sessions(at, close):
    assert cert.segment_close(at, cert.TAIFEX_INDEX_CALENDAR) == close


def test_certification_needs_every_required_step_and_lists_what_could_not_be_exercised():
    def step(name, required, status):
        return cert.Step(name, required, status=status)

    passing = [step("a", True, "pass"), step("b", True, "not_exercised"), step("c", False, "fail")]

    assert cert.verdict(passing) == {
        "certified": True,
        "failed": ["c"],
        "required_not_run": [],
        "not_exercised": ["b"],
    }
    assert not cert.verdict([*passing, step("d", True, "not_run")])["certified"]
    assert not cert.verdict([*passing, step("d", True, "fail")])["certified"]


# -- runs ---------------------------------------------------------------------


@pytest.mark.parametrize("reject", ["fail_status", "raise", "accept"])
def test_a_run_in_session_certifies_and_leaves_the_account_as_it_found_it(venue, reject):
    venue.reject = reject

    status, report, _ = _run()

    steps = _steps(report)
    assert status == 0, report["verdict"]
    assert report["verdict"]["certified"]
    assert report["verdict"]["failed"] == []
    for name, required in cert.PLAN:
        if required and name != "reject":
            assert steps[name]["status"] == "pass", (name, steps[name])
    assert steps["reject"]["status"] == ("not_exercised" if reject == "accept" else "pass")
    assert steps["amend"]["status"] == steps["partial_fill"]["status"] == "not_exercised"
    assert steps["position_reconcile"]["detail"]["positions"] == {"alias": 1.0, "exact": 1.0}
    # TXFR1's product fee and the futures transaction tax on 200 x 20,000.
    final = steps["fill_open"]["detail"]["final"]
    assert report["fees"] == "estimated from the cost model"
    assert final["commission"] == 40.0
    assert final["tax"] == pytest.approx(80.0)
    assert venue.position == 0 and venue.open_trades() == []
    assert all(client.simulation is True for client in venue.clients)
    assert not any(client.logged_in for client in venue.clients)


def test_the_report_carries_no_key_or_account_identifier(venue):
    venue.reject = "raise"  # the venue's refusal names the account

    _, report, _ = _run()

    text = json.dumps(report)
    assert "<redacted>" in _steps(report)["reject"]["detail"]["place_order"]
    for value in IDENTIFIERS:
        assert value not in text


def test_a_zero_margin_is_reported_without_blocking_the_lifecycle(venue):
    venue.margin = (0.0, 0.0)

    status, report, _ = _run()

    assert status == 0
    assert report["verdict"]["failed"] == ["margin_reconcile"]
    assert _steps(report)["margin_reconcile"]["problems"] == [
        "equity is not positive",
        "available margin is not positive",
    ]


def test_a_failing_read_only_step_does_not_stop_the_lifecycle(venue):
    venue.margin = "raise"

    status, report, _ = _run()

    margin = _steps(report)["margin_reconcile"]
    assert status == 0
    assert margin["status"] == "fail"
    assert margin["error"] == "ShioajiValueError: margin unavailable"
    assert _steps(report)["fill_close"]["status"] == "pass"
    assert venue.position == 0


@pytest.mark.parametrize(
    ("start", "argv", "because"),
    [
        (CLOSED, (), "the market is closed"),
        (NEAR_CLOSE, (), "the segment closes in 10 min"),
        (IN_SESSION, ("--no-orders",), "--no-orders"),
    ],
)
def test_a_run_without_orders_checks_reads_only_and_is_not_certified(venue, start, argv, because):
    status, report, _ = _run(start, argv)

    steps = _steps(report)
    assert status == 1
    assert venue.trades == []
    assert report["orders_skipped_because"] == because
    for name in ("login_simulation", "traffic", "contract_identity", "baseline"):
        assert steps[name]["status"] == "pass"
    assert steps["session_loss"]["status"] == "pass"
    assert steps["restart_lookup"]["status"] == "pass"
    assert steps["fill_open"]["status"] == "not_run"
    assert "fill_open" in report["verdict"]["required_not_run"]


def test_reads_on_a_logged_out_session_fail_rather_than_answer(venue):
    _, report, _ = _run()

    detail = _steps(report)["session_loss"]["detail"]
    for read in ("list_open_orders", "get_position", "get_order", "find_order"):
        assert detail[read]["raised"] is True
        assert detail[read]["error"].startswith("BrokerUnavailableError")
        assert detail[read]["read_as_unavailable"] is True


def test_an_interrupt_while_holding_a_lot_trades_it_back_by_the_position(venue):
    """The order lookups miss the fill; the position still shows the lot."""

    def interrupt_once_holding(name, venue):
        if name == "margin" and venue.position and not venue.hidden:
            venue.hidden = {trade.order.id for trade in venue.trades}
            raise KeyboardInterrupt

    venue.hook = interrupt_once_holding

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 1 and report["interrupted"]
    assert cleanup["status"] == "pass"
    assert cleanup["detail"]["positions"] == {"alias": 1.0, "exact": 1.0}
    assert cleanup["detail"]["traded_back"]["status"] == "filled"
    assert venue.position == 0 and venue.open_trades() == []


def test_a_close_the_lookups_miss_is_not_traded_back_again(venue):
    def hide_the_close(name, venue):
        if name == "logout":
            venue.hidden = {
                trade.order.id
                for trade in venue.trades
                if trade.order.action == "Sell" and trade.status.status == "Filled"
            }

    venue.hook = hide_the_close

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 0
    assert cleanup["status"] == "pass" and "traded_back" not in cleanup["detail"]
    assert venue.position == 0 and len(venue.trades) == 4


def test_a_failed_cancel_in_cleanup_fails_the_run_and_cleanup_goes_on(venue):
    def interrupt_then_fail_cancels(name, venue):
        fired = getattr(venue, "fired", False)
        if name == "logout" and venue.open_trades() and not fired:
            venue.fired = True
            raise KeyboardInterrupt
        if name == "cancel_order" and fired:
            raise sys.modules["shioaji"].ShioajiTimeoutError("cancel timed out")

    venue.hook = interrupt_then_fail_cancels

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 1
    assert cleanup["status"] == "fail"
    assert cleanup["problems"] == ["cancel ord1 failed: ShioajiTimeoutError: cancel timed out"]
    assert cleanup["detail"]["positions"] == {"alias": 0.0, "exact": 0.0}


def _opened(venue: PaperVenue) -> bool:
    """The run's market buy has filled."""
    return any(
        t.order.price_type == "MKT" and t.order.action == "Buy" and t.status.status == "Filled"
        for t in venue.trades
    )


def _interrupt_once_opened(change=lambda venue: None):
    """Interrupt at the margin read after the market buy, once ``change`` is applied."""

    def hook(name, venue):
        if name == "margin" and _opened(venue) and not getattr(venue, "fired", False):
            venue.fired = True
            change(venue)
            raise KeyboardInterrupt

    return hook


def test_a_failed_cancel_step_stops_the_run_before_any_other_order(venue):
    def fail_the_first_cancel(name, venue):
        if name == "cancel_order" and not getattr(venue, "fired", False):
            venue.fired = True
            raise sys.modules["shioaji"].ShioajiTimeoutError("cancel timed out")

    venue.hook = fail_the_first_cancel

    status, report, _ = _run()

    assert status == 1
    assert _steps(report)["reject"]["status"] == "not_run"
    assert len(venue.trades) == 1  # the resting order, which the cleanup cancelled
    assert venue.open_trades() == [] and venue.position == 0


def test_cleanup_cancels_only_this_runs_orders(venue):
    other = SimpleNamespace(
        contract=SimpleNamespace(code="TXFA7"),
        order=SimpleNamespace(
            id="other1",
            quantity=1,
            custom_field="OTHER1",
            action="Buy",
            price=18_500.0,
            price_type="LMT",
            order_type="ROD",
        ),
        status=SimpleNamespace(
            id="other1", status="Submitted", order_quantity=1, deal_quantity=0, deals=[]
        ),
        cancel_requested=False,
    )
    venue.trades.append(other)
    venue.hook = _interrupt_once_opened()

    status, report, _ = _run()

    assert status == 1 and report["interrupted"]
    assert other.cancel_requested is False and other.status.status == "Submitted"
    assert venue.position == 0


def test_an_order_interrupted_once_the_venue_took_it_is_still_cancelled(venue):
    place = venue.place

    def interrupt_after_the_first_placement(sdk, contract, order):
        trade = place(sdk, contract, order)
        if not getattr(venue, "fired", False):
            venue.fired = True
            raise KeyboardInterrupt
        return trade

    venue.place = interrupt_after_the_first_placement

    status, report, _ = _run()

    assert status == 1 and report["interrupted"]
    assert len(venue.trades) == 1 and venue.open_trades() == []


def test_two_lots_beyond_the_baseline_trade_back_one_and_fail_the_run(venue):
    def add_a_lot(venue):
        venue.position += 1

    venue.hook = _interrupt_once_opened(add_a_lot)

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 1
    assert cleanup["status"] == "fail"
    assert cleanup["detail"]["positions_after"] == {"alias": 1.0, "exact": 1.0}
    assert len(venue.trades) == 4  # rest, reject, open, and one lot back
    assert venue.position == 1


def test_alias_and_target_disagreeing_at_cleanup_trade_nothing_back(venue):
    def report_by_alias(venue):
        venue.alias_only = True

    venue.hook = _interrupt_once_opened(report_by_alias)

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 1
    assert cleanup["problems"] == ["alias and target positions differ; nothing traded back"]
    assert len(venue.trades) == 3 and venue.position == 1


@pytest.mark.parametrize("stale_route", ["alias", "exact"])
def test_each_route_must_read_the_baseline_after_trading_back(venue, stale_route):
    """One route still reads the lot after the trade-back filled."""
    reads = {"after_back": 0}

    def view(venue):
        traded_back = len(venue.trades) == 4 and venue.trades[-1].status.status == "Filled"
        if traded_back:
            reads["after_back"] += 1
            # _positions reads the alias, then the target.
            if reads["after_back"] == (1 if stale_route == "alias" else 2):
                return venue.position + 1
        return venue.position

    venue.view = view
    venue.hook = _interrupt_once_opened()

    status, report, _ = _run()

    cleanup = _steps(report)["cleanup"]
    assert status == 1
    assert venue.position == 0 and len(venue.trades) == 4
    assert cleanup["detail"]["positions_after"][stale_route] == 1.0
    assert cleanup["status"] == "fail"


def test_main_turns_sigterm_into_the_interrupt_cleanup_handles(monkeypatch):
    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(cert, "run", lambda: (0, None))
    monkeypatch.setattr(cert.logging, "basicConfig", lambda **_kwargs: None)
    try:
        assert cert.main() == 0
        handler = signal.getsignal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous)

    with pytest.raises(KeyboardInterrupt):
        handler(signal.SIGTERM, None)


def test_a_spent_traffic_quota_stops_before_any_order(venue):
    venue.remaining_bytes = 0

    status, report, _ = _run()

    steps = _steps(report)
    assert status == 1
    assert steps["traffic"]["status"] == "fail"
    assert steps["contract_identity"]["status"] == "not_run"
    assert venue.trades == []


def test_a_nonzero_starting_position_is_the_baseline_the_run_returns_to(venue):
    venue.position = -2

    status, report, _ = _run()

    assert status == 0, report["verdict"]
    assert _steps(report)["position_reconcile"]["detail"]["positions"] == {
        "alias": -1.0,
        "exact": -1.0,
    }
    assert venue.position == -2


def test_a_rerun_within_the_same_second_finds_only_its_own_orders(venue):
    assert _run()[0] == 0

    status, report, _ = _run()

    assert status == 0, report["verdict"]
    assert venue.position == 0 and len(venue.trades) == 8


def test_the_refused_price_is_held_to_the_trading_session(venue):
    clock = Clock(IN_SESSION)

    def close_the_market_at_the_cancel(name, venue):
        if name == "cancel_order":
            clock.at = CLOSED

    venue.hook = close_the_market_at_the_cancel

    status, report, _ = _run(clock=clock)

    steps = _steps(report)
    assert status == 1
    assert "the market is closed" in steps["reject"]["error"]
    assert steps["fill_open"]["status"] == "fail"
    assert len(venue.trades) == 1  # only the resting order went out


def test_every_order_is_one_lot(venue):
    certification = cert.Certification(
        sys.modules["shioaji"],
        API_KEY,
        SECRET_KEY,
        symbol="TXFR1",
        orders=True,
        now=Clock(IN_SESSION).now,
        sleep=lambda _seconds: None,
        log=lambda _line: None,
    )
    order = certification._request("x", "buy", "market", time_in_force="ioc")

    with pytest.raises(cert._Refused, match="not one lot"):
        certification._submit(None, dataclasses.replace(order, quantity=2.0))

    assert venue.trades == []


def test_an_interrupt_with_an_order_resting_cancels_it(venue):
    def interrupt_once_resting(name, venue):
        if name == "logout" and venue.open_trades() and not getattr(venue, "fired", False):
            venue.fired = True
            raise KeyboardInterrupt

    venue.hook = interrupt_once_resting

    status, report, _ = _run()

    steps = _steps(report)
    assert status == 1 and report["interrupted"]
    assert steps["session_loss"]["status"] == "fail"
    assert steps["cleanup"]["status"] == "pass"
    assert len(steps["cleanup"]["detail"]["cancelled"]) == 1
    assert venue.position == 0 and venue.open_trades() == []


@pytest.mark.sdk_contract
def test_the_sdk_has_what_the_script_reads():
    from librae.brokers.shioaji_adapter import _require_shioaji

    sj = _require_shioaji()

    for name in ("usage", "list_accounts", "futopt_account", "stock_account", "logout"):
        assert hasattr(sj.Shioaji, name)
    for name in ("connections", "bytes", "limit_bytes", "remaining_bytes"):
        assert hasattr(sj.UsageOut, name)
    for name in cert._ACCOUNT_FIELDS:
        assert hasattr(sj.Account, name)
    original = sj.Shioaji
    with cert.simulation_only(sj), pytest.raises(cert.SimulationNotConfirmed):
        sj.Shioaji(simulation=False)  # refused before a client exists
    assert sj.Shioaji is original
