"""The Shioaji reconciliation evidence script, run end to end against a fake paper venue.

The venue stands in for Shioaji's simulation server: it fills market orders
whole on the next status refresh, reports the position under the dated
code, and keeps orders and positions across logins. Bars come from a fake
source on a fake clock, so a LiveTrader runs its real cycles in seconds.
Every phase runs in this process; the restart is a new trader and a new
login on the same checkpoint file. No real Shioaji call is made.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import signal
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest
from librae.brokers.base import with_settled_available_at
from librae.core.trading_calendar import TAIFEX_INDEX_CALENDAR

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve the module's annotations through it
    spec.loader.exec_module(module)
    return module


cert = _load("certify_shioaji_simulation")
rec = _load("certify_shioaji_reconciliation")

API_KEY = "sim-api-key-0001"
SECRET_KEY = "sim-secret-key-0002"
ACCOUNT = SimpleNamespace(
    account_id="9A95XYZ1",
    person_id="A123456789",
    broker_id="F002000",
    username="Paper Trader",
)
IDENTIFIERS = (API_KEY, SECRET_KEY, "9A95XYZ1", "A123456789", "F002000", "Paper Trader")
# The morning after December's contract settled (Taipei).
START = pd.Timestamp("2026-12-17 10:00:30", tz="Asia/Taipei").tz_convert("UTC")


class Venue:
    """The simulation server, shared by every client logged in to it."""

    def __init__(self, *, margin=(1_000_000.0, 900_000.0)) -> None:
        self.margin = margin
        self.last = 22_000.0
        self.trades: list[SimpleNamespace] = []
        self.position = 0
        self.other_positions: list[SimpleNamespace] = []
        self.failing_reads = 0  # list_positions calls to fail as a dropped connection
        self.fill_after = None  # a hook run after each fill
        limits = {"limit_down": 19_800.0, "limit_up": 24_200.0, "delivery_month": "202701"}
        self.contracts = {
            "MXFR1": SimpleNamespace(
                code="MXFR1", target_code="MXFA7", security_type="FUT", **limits
            ),
            "MXFA7": SimpleNamespace(code="MXFA7", target_code="", security_type="FUT", **limits),
        }

    def place(self, contract, order) -> SimpleNamespace:
        number = f"ord{len(self.trades) + 1}"
        trade = SimpleNamespace(
            contract=SimpleNamespace(code=contract.target_code or contract.code),
            order=SimpleNamespace(
                id=number,
                quantity=order.quantity,
                custom_field=order.custom_field,
                action=order.action,
                price_type=order.price_type,
            ),
            status=SimpleNamespace(
                id=number, status="PendingSubmit", order_quantity=0, deal_quantity=0, deals=[]
            ),
        )
        self.trades.append(trade)
        return trade

    def advance(self, now: pd.Timestamp) -> None:
        for trade in self.trades:
            status, order = trade.status, trade.order
            if status.status != "PendingSubmit":
                continue
            status.order_quantity = order.quantity
            status.status = "Filled"
            status.deal_quantity = order.quantity
            # A Shioaji Deal: no fee field.
            status.deals = [
                SimpleNamespace(
                    seq=f"{len(self.trades):06d}",
                    price=self.last,
                    quantity=order.quantity,
                    ts=now.timestamp(),
                    datetime=now.to_pydatetime(warn=False),
                )
            ]
            self.position += order.quantity if order.action == "Buy" else -order.quantity
            if self.fill_after is not None:
                self.fill_after(self)


class Client:
    """One ``sj.Shioaji`` client: its own login and trade cache."""

    def __init__(self, sdk, venue: Venue, clock, simulation) -> None:
        self._sdk = sdk
        self._venue = venue
        self._clock = clock
        self.simulation = simulation
        self.logged_in = False
        self._cache: list[SimpleNamespace] = []
        self.contracts = SimpleNamespace(get=self._contract, info=lambda c: c)

    def _contract(self, code: str):
        if not self.logged_in:
            raise self._sdk.ShioajiValueError("code: NotReady, SubCode(SessionNotEstablished)")
        return self._venue.contracts.get(code)

    def _call(self) -> None:
        if not self.logged_in:
            raise self._sdk.ShioajiValueError("code: NotReady, SubCode(SessionNotEstablished)")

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
        self.logged_in = False

    def list_accounts(self):
        return [ACCOUNT]

    def usage(self):
        self._call()
        return SimpleNamespace(remaining_bytes=400_000_000)

    def place_order(self, contract, order):
        self._call()
        trade = self._venue.place(contract, order)
        self._cache.append(trade)
        return trade

    def update_status(self, account=None, *, trade=None) -> None:
        self._call()
        self._venue.advance(self._clock.now())
        if trade is None:
            self._cache = list(self._venue.trades)

    def list_trades(self):
        return list(self._cache)

    def cancel_order(self, trade):
        raise AssertionError("no order of this run rests")

    def list_positions(self, account=None):
        self._call()
        if self._venue.failing_reads:
            self._venue.failing_reads -= 1
            raise self._sdk.ShioajiConnectionError("connection reset")
        held = self._venue.position
        positions = list(self._venue.other_positions)
        if held:
            positions.append(
                SimpleNamespace(
                    code="MXFA7",
                    direction="Buy" if held > 0 else "Sell",
                    quantity=abs(held),
                    price=self._venue.last,
                    pnl=0.0,
                )
            )
        return positions

    def margin(self, account=None):
        self._call()
        assert account in (None, ACCOUNT)
        equity, available = self._venue.margin
        if self._venue.position:
            available -= 80_000.0
        return SimpleNamespace(equity=equity, available_margin=available, status="Fetched")


def _fake_sdk(venue: Venue, clock) -> ModuleType:
    sdk = ModuleType("shioaji")
    sdk.ShioajiError = type("ShioajiError", (Exception,), {})
    for name, bases in {
        "AuthError": (sdk.ShioajiError,),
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
    sdk.Shioaji = lambda simulation=None: Client(sdk, venue, clock, simulation)
    return sdk


class Clock:
    def __init__(self, start: pd.Timestamp) -> None:
        self.at = start

    def now(self) -> pd.Timestamp:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += pd.Timedelta(seconds=max(seconds, 0.5))


class Bars:
    """One-minute bars of the alias up to the last minute the clock has closed."""

    market_data_route = "shioaji"

    def __init__(
        self, clock: Clock, venue: Venue, *, frozen_at: pd.Timestamp | None = None
    ) -> None:
        self._clock = clock
        self._venue = venue
        self._frozen_at = frozen_at

    def market_data_available_at(self, ts, timeframe, *, calendar_id, session_mode):
        from librae.brokers.base import settled_available_at

        return settled_available_at(ts, timeframe, calendar_id)

    def fetch_ohlcv(self, symbol, timeframe="1m", *, limit=200, **_kwargs) -> pd.DataFrame:
        now = self._clock.now() if self._frozen_at is None else self._frozen_at
        local = now.tz_convert("Asia/Taipei")
        day = local.normalize()
        if local.hour >= 15:  # the night session, from 15:00 to 05:00
            opened = day + pd.Timedelta(hours=15)
        elif local.hour < 5:
            opened = day - pd.Timedelta(hours=9)
        else:
            opened = day + pd.Timedelta(hours=8, minutes=45)
        session_open = opened.tz_convert("UTC")
        last = now.floor("1min") - pd.Timedelta(minutes=1)
        first = max(session_open, last - pd.Timedelta(minutes=limit - 1))
        ts = pd.date_range(first, last, freq="1min")
        price = self._venue.last
        bars = pd.DataFrame(
            {"ts": ts, "open": price, "high": price, "low": price, "close": price, "volume": 50.0}
        )
        return with_settled_available_at(bars, "1m", TAIFEX_INDEX_CALENDAR)


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = Clock(START)
    venue = Venue()
    sdk = _fake_sdk(venue, clock)
    monkeypatch.setitem(sys.modules, "shioaji", sdk)
    monkeypatch.setattr(rec, "_configure_logging", lambda path, redact: None)
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    credentials = tmp_path / "sim.env"
    credentials.write_text(
        f"# simulation key\nSHIOAJI_API_KEY={API_KEY}\nSHIOAJI_SECRET_KEY={SECRET_KEY}\n"
        "SHIOAJI_SANDBOX=true\n"
    )
    yield SimpleNamespace(
        clock=clock, venue=venue, sdk=sdk, credentials=credentials, out=tmp_path / "run"
    )
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def _args(world, *argv: str, out: bool = True) -> argparse.Namespace:
    deadline = [] if "--deadline" in argv else ["--deadline", "13:00"]
    where = ["--out", str(world.out)] if out else []
    return rec._parser().parse_args(
        ["--credentials", str(world.credentials), *deadline, *where, *argv]
    )


def _orchestrate(
    world, *argv: str, environ=None, frozen_at=None, out=True
) -> tuple[int, list[str], list[str]]:
    lines: list[str] = []
    phases: list[str] = []

    def launch(phase: str, args: argparse.Namespace) -> int:
        phases.append(phase)
        phase_args = argparse.Namespace(**{**vars(args), "phase": phase})
        return rec.run_phase(
            phase_args,
            environ={},
            sdk=world.sdk,
            now=world.clock.now,
            sleep=world.clock.sleep,
            data_source=Bars(world.clock, world.venue, frozen_at=frozen_at),
            echo=lines.append,
        )

    status = rec.orchestrate(
        _args(world, *argv, out=out),
        environ=environ or {},
        now=world.clock.now,
        launch=launch,
        echo=lines.append,
    )
    return status, phases, lines


def _report(world, phase: str) -> dict:
    return json.loads((world.out / f"{phase}.json").read_text())


# -- end to end ---------------------------------------------------------------


def test_a_run_opens_restarts_and_closes_one_lot_through_livetrader(world):
    status, phases, lines = _orchestrate(world)

    assert status == 0, "\n".join(lines)
    assert phases == ["open", "resume"]
    opened, resumed = _report(world, "open"), _report(world, "resume")
    assert opened["contract"]["target_code"] == "MXFA7"
    assert opened["contract"]["month"] == opened["contract"]["delivery_month"] == "202701"
    # Startup on an empty checkpoint read the alias and found it flat.
    assert any(
        r["call"] == "get_position" and r["request"]["continuous_alias"]
        for r in opened["startup"]["reads"]
    )
    held = [r for r in opened["rounds"] if "MXFR1" in r["ledger"]]
    assert len(held) >= 2 and all(r["passed"] for r in opened["rounds"])
    for round_ in held:
        reads = [r for r in round_["reads"] if r["call"] == "get_position"]
        assert [r["request"]["venue_symbol"] for r in reads] == ["MXFR1"]
        assert reads[0]["size"] == 1.0
        assert round_["venue"]["positions"] == {"alias": 1.0, "dated": 1.0}
        assert [p["code"] for p in round_["venue"]["account"]] == ["MXFA7"]
    assert [o["side"] for o in opened["placed"]] == ["buy"]
    assert opened["margin_before"]["same_answer"] is True
    # The restart restored the lot, sent nothing until asked to close, and closed it.
    assert resumed["startup"]["halted"] is False
    assert resumed["startup"]["ledger"]["MXFR1"]["quantity"] == 1.0
    assert [o["side"] for o in resumed["placed"]] == ["sell"]
    assert resumed["trades"] == {"before_restart": 1, "after_close": 2, "entry_tag_seen": 1}
    assert resumed["after_close"]["positions"] == {"alias": 0.0, "dated": 0.0}
    probes = resumed["after_logout"]
    assert probes["contracts.get(MXFR1)"]["raised"] == "ShioajiValueError"
    assert probes["get_position(MXFR1)"]["read_as_unavailable"] is True
    assert world.venue.position == 0
    summary = (world.out / "summary.md").read_text()
    assert "Position reconciliation: evidenced" in summary
    assert "Non-zero equity and available margin: observed" in summary
    # Fees are the cost model's estimate: commission per lot and tax on the notional.
    model = rec.cost_model("MXFR1")
    assert opened["fees_estimated"] is resumed["fees_estimated"] is True
    for fill in opened["fills"] + resumed["fills"]:
        assert fill["commission"] == pytest.approx(model.calc_commission(22_000.0, 1.0))
        assert fill["tax"] == pytest.approx(model.calc_tax(22_000.0, 1.0)) and fill["tax"] > 0
    assert "estimated from the cost model (fees_estimated=True)" in summary


def test_a_short_lot_opens_restarts_and_closes_through_livetrader(world):
    status, _, lines = _orchestrate(world, "--side", "short")

    assert status == 0, "\n".join(lines)
    opened, resumed = _report(world, "open"), _report(world, "resume")
    assert opened["side"] == resumed["side"] == "short"
    assert [o["side"] for o in opened["placed"]] == ["sell"]
    held = [r for r in opened["rounds"] if "MXFR1" in r["ledger"]]
    assert len(held) >= 2
    for round_ in held + resumed["rounds"]:
        assert round_["ledger"]["MXFR1"]["side"] == "short"
        reads = [r for r in round_["reads"] if r["call"] == "get_position"]
        assert [(r["request"]["venue_symbol"], r["size"]) for r in reads] == [("MXFR1", -1.0)]
        assert round_["venue"]["positions"] == {"alias": -1.0, "dated": -1.0}
        assert [(p["code"], p["direction"]) for p in round_["venue"]["account"]] == [
            ("MXFA7", "Sell")
        ]
    assert opened["after_open"]["positions"] == {"alias": -1.0, "dated": -1.0}
    assert resumed["startup"]["halted"] is False
    assert resumed["startup"]["ledger"]["MXFR1"] == {
        "side": "short",
        "quantity": 1.0,
        "entry_price": 22_000.0,
    }
    assert [o["side"] for o in resumed["placed"]] == ["buy"]
    assert resumed["after_close"]["positions"] == {"alias": 0.0, "dated": 0.0}
    assert world.venue.position == 0
    summary = (world.out / "summary.md").read_text()
    assert "one lot **short** of `MXFR1`" in summary
    assert "side reads alias -1, dated -1" in summary


def test_a_night_session_run_crosses_midnight_within_the_session(world):
    world.clock.at = pd.Timestamp("2026-12-16 23:58:30", tz="Asia/Taipei").tz_convert("UTC")

    status, phases, lines = _orchestrate(world, "--side", "short", "--deadline", "05:00")

    assert status == 0, "\n".join(lines)
    assert phases == ["open", "resume"]
    facts = _report(world, "preflight")
    assert facts["deadline"] == "2026-12-17T05:00:00+08:00"
    assert facts["session_close"] == "2026-12-17T05:00:00+08:00"
    # No order goes out in the session's last quarter hour, so the run is flat before it.
    assert facts["flat_by"] == "2026-12-17T04:45:00+08:00"
    opened, resumed = _report(world, "open"), _report(world, "resume")
    assert opened["flat_by"] == resumed["flat_by"] == "2026-12-17T04:45:00+08:00"
    assert opened["started_at"].startswith("2026-12-16T23:58")
    assert resumed["finished_at"].startswith("2026-12-17T00:0")
    assert opened["contract"]["target_code"] == "MXFA7"
    assert world.venue.position == 0


@pytest.mark.parametrize(
    ("at", "deadline", "refusal"),
    [
        # A night run cannot use a day-session deadline.
        ("2026-12-16 15:05", "13:00", "past this session's close 2026-12-17T05:00:00+08:00"),
        # Nor start when it cannot be flat a quarter hour before the close.
        ("2026-12-17 04:20", "04:59", "(session close 2026-12-17T05:00:00+08:00)"),
    ],
)
def test_a_run_that_cannot_finish_in_the_session_is_refused(world, at, deadline, refusal):
    world.clock.at = pd.Timestamp(at, tz="Asia/Taipei").tz_convert("UTC")

    status, phases, lines = _orchestrate(world, "--deadline", deadline)

    assert status == 2 and phases == []
    assert any(refusal in line for line in lines), "\n".join(lines)
    assert world.venue.trades == []


def test_nothing_identifying_reaches_the_reports_or_the_summary(world):
    _orchestrate(world)

    written = "".join(path.read_text() for path in world.out.iterdir() if path.is_file())
    for secret in IDENTIFIERS:
        assert secret not in written
    assert "ord1" not in (world.out / "summary.md").read_text()


def test_a_zero_margin_account_stops_before_any_order(world):
    world.venue.margin = (0.0, 0.0)

    status, phases, _ = _orchestrate(world)

    assert status == 1
    assert phases == ["open"]  # no flatten: the run sent nothing
    assert world.venue.trades == []
    summary = (world.out / "summary.md").read_text()
    assert "not observed (simulator limitation)" in summary
    assert "drops the entry" in summary


def test_an_assumed_free_margin_lets_the_position_checks_run_and_says_so(world):
    world.venue.margin = (0.0, 0.0)

    status, _, lines = _orchestrate(world, "--assume-free-margin", "500000")

    assert status == 0, "\n".join(lines)
    summary = (world.out / "summary.md").read_text()
    assert "answered by --assume-free-margin" in summary
    assert world.venue.position == 0


def test_a_failed_round_while_holding_trades_the_lot_back(world):
    def drop_reads_once_filled(venue: Venue) -> None:
        if venue.position:
            venue.failing_reads = 1

    world.venue.fill_after = drop_reads_once_filled

    status, phases, _ = _orchestrate(world)

    assert status == 1
    assert phases == ["open"]
    opened = _report(world, "open")
    assert opened["status"] == "fail"
    assert opened["flatten"]["flat"] is True
    assert opened["flatten"]["traded_back"]["tax_estimated"] > 0
    assert opened["closed_out"] is True
    assert world.venue.position == 0
    assert [t.order.action for t in world.venue.trades] == ["Buy", "Sell"]


def test_bars_that_stop_coming_stop_the_run_and_trade_the_lot_back(world):
    status, phases, _ = _orchestrate(world, frozen_at=START)

    assert status == 1
    assert phases == ["open", "resume"]
    opened, resumed = _report(world, "open"), _report(world, "resume")
    # Reconciliation rounds do not wait on bars, so the open and the restart are recorded.
    assert opened["status"] == "pass"
    assert resumed["startup"]["ledger"]["MXFR1"]["quantity"] == 1.0
    assert resumed["problems"] == ["runtime event decision_skipped (market_data_stale)"]
    assert resumed["flatten"]["flat"] is True
    assert world.venue.position == 0


def test_an_account_already_holding_a_position_is_not_traded(world):
    world.venue.other_positions = [
        SimpleNamespace(code="TXFA7", direction="Buy", quantity=1, price=22_000.0, pnl=0.0)
    ]

    status, _, _ = _orchestrate(world)

    assert status == 1
    assert world.venue.trades == []
    assert "other futures positions" in " ".join(_report(world, "open")["problems"])


def test_a_key_file_with_real_order_variables_is_refused_before_login(world):
    world.credentials.write_text(
        f"SHIOAJI_API_KEY={API_KEY}\nSHIOAJI_SECRET_KEY={SECRET_KEY}\n"
        "SHIOAJI_SANDBOX=true\nSHIOAJI_CA_PATH=\n"
    )

    status, phases, lines = _orchestrate(world)

    assert status == 2 and phases == []
    assert any("SHIOAJI_CA_PATH is set" in line for line in lines)
    assert all(API_KEY not in line for line in lines)


def test_a_quoted_key_is_refused_without_printing_it(world):
    world.credentials.write_text(
        f'SHIOAJI_API_KEY="{API_KEY}"\nSHIOAJI_SECRET_KEY={SECRET_KEY}\nSHIOAJI_SANDBOX=true\n'
    )

    status, phases, lines = _orchestrate(world)

    assert status == 2 and phases == []
    assert any("SHIOAJI_API_KEY's value is quoted" in line for line in lines)
    assert all(API_KEY not in line for line in lines)


def test_a_phase_process_refuses_a_bad_key_file_before_any_login(world):
    world.credentials.write_text(f"SHIOAJI_API_KEY={API_KEY}\nSHIOAJI_SECRET_KEY={SECRET_KEY}\n")
    args = _args(world)
    world.out.mkdir()

    # The real command line, in a new Python process; refused before the SDK is touched.
    assert rec._launch("open", args) == 2
    assert "SHIOAJI_SANDBOX must be true" in (world.out / "steps.log").read_text()


def test_a_window_too_short_for_the_run_is_refused(world):
    world.clock.at = pd.Timestamp("2026-12-17 12:40", tz="Asia/Taipei").tz_convert("UTC")

    status, phases, _ = _orchestrate(world)

    assert status == 2 and phases == []


def test_a_preflight_and_a_run_in_the_same_second_get_their_own_directories(
    world, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    first, _, _ = _orchestrate(world, "--preflight", out=False)
    second, phases, lines = _orchestrate(world, out=False)

    assert first == 0
    assert second == 0, "\n".join(lines)
    assert phases == ["open", "resume"]
    runs = list((tmp_path / "logs" / "shioaji-reconciliation").iterdir())
    reports = sorted({p.name for p in run.glob("*.json")} for run in runs)
    assert len(runs) == 2
    assert {"preflight.json"} in reports
    assert any({"open.json", "resume.json"} <= names for names in reports)


def test_preflight_checks_without_logging_in(world):
    status, phases, _ = _orchestrate(world, "--preflight")

    assert status == 0 and phases == []
    facts = _report(world, "preflight")
    assert facts["near_month"] == "202701"
    assert facts["expected_target_code"] == "MXFA7"
    assert facts["schedule_month"] == "202701"


# -- the order guard ------------------------------------------------------------


def _guarded(world, target: float = 1.0):
    calls = rec.CallLog(world.clock.now)
    guard = rec.OrderGuard(
        symbol="MXFR1",
        target=target,
        deadline=world.clock.now() + pd.Timedelta(hours=1),
        now=world.clock.now,
        orders_file=world.out / "orders.jsonl",
    )
    world.out.mkdir(exist_ok=True)
    adapter = rec.GuardedAdapter(API_KEY, SECRET_KEY, guard=guard, calls=calls)
    adapter.identity, _ = rec.identify_contract(adapter, "MXFR1", world.clock.now())
    return adapter


def _signal(**change) -> dict:
    return {
        "symbol": "MXFR1",
        "side": "buy",
        "quantity": 1.0,
        "order_type": "market",
        "time_in_force": "ioc",
        "continuous_alias": True,
        "security_type": "FUT",
        "position_effect": "open",
        "client_order_id": "x",
        **change,
    }


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"quantity": 2.0}, "is not one"),
        ({"symbol": "TXFR1"}, "is not MXFR1"),
        ({"order_type": "limit", "price": 22_000.0}, "not a market one"),
        ({"side": "sell"}, "would leave -1 lots"),
    ],
)
def test_the_guard_refuses_anything_but_one_lot_to_the_target(world, change, refusal):
    with cert.simulation_only(world.sdk):
        adapter = _guarded(world)
        with pytest.raises(rec.OrderRefused, match=refusal):
            adapter.place_order(_signal(**change))
    assert world.venue.trades == []


def test_the_guard_sends_one_order_per_phase(world):
    with cert.simulation_only(world.sdk):
        adapter = _guarded(world, target=1.0)
        adapter.place_order(_signal(client_order_id="a"))
        adapter.guard.target = 2.0
        with pytest.raises(rec.OrderRefused, match="went out already"):
            adapter.place_order(_signal(client_order_id="b"))
    assert len(world.venue.trades) == 1


def test_the_guard_refuses_an_adapter_off_the_simulation_clients(world):
    with cert.simulation_only(world.sdk):
        adapter = _guarded(world)
    with pytest.raises(cert.SimulationNotConfirmed):
        adapter.place_order(_signal())
    assert world.venue.trades == []


# -- inputs -----------------------------------------------------------------------


def test_the_key_file_is_read_as_docker_reads_it(tmp_path):
    path = tmp_path / "k.env"
    path.write_text('# c\n\nA=1\nB="two words"\n')
    assert rec.read_env_file(path) == {"A": "1", "B": '"two words"'}
    path.write_text("export A=1\n")
    with pytest.raises(ValueError, match="line 1"):
        rec.read_env_file(path)


@pytest.mark.parametrize(
    ("at", "month"),
    [
        ("2026-12-16 13:29", "202612"),  # the December month's last minutes
        ("2026-12-16 13:31", "202701"),
        ("2026-12-17 09:30", "202701"),
    ],
)
def test_the_near_month_follows_the_last_trading_close(at, month):
    now = pd.Timestamp(at, tz="Asia/Taipei").tz_convert("UTC")
    assert rec.near_month(now) == month
    assert rec.dated_code("MXFR1", "202701") == "MXFA7"
