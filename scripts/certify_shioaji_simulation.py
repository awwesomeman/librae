#!/usr/bin/env python3
"""Certify ShioajiAdapter's futures order lifecycle on Shioaji's simulation venue.

Drives ShioajiAdapter's order, position and balance calls against a
simulation account and reads every order answer the way LiveTrader does
(``LiveExecutor.normalize_report``). The steps, in order: login, traffic,
contract identity, baseline positions; a resting one-lot limit order
submitted and acknowledged; reads after the session is logged out; the order
found again by a new login and cancelled; a price the venue should refuse; a
one-lot market buy, the position read through both the R1/R2 alias and the
contract it resolves to, the margin balance; every order and the position
read again after another login; and a market sell back to the starting
position. Each step records what the venue answered; the JSON report goes
to stdout, progress to stderr.

Orders go out only while the contract's market is in session with at least
``_MIN_LEFT`` before its segment closes. Outside that, or with
``--no-orders``, the run checks login, traffic, contract identity,
positions and open orders before and after a logout and a new login, and
records the order steps as not run.

Safety:

- Simulation only. Every Shioaji client this process builds must be built
  with ``simulation=True`` (``simulation_only``), ``SHIOAJI_SANDBOX`` must
  be ``true``, and each adapter must report the paper environment and use a
  client the guard built; otherwise the run stops before any order.
- No real-order credentials. A simulation account takes orders without a
  CA ("If you use simulation account, you don't have to activate CA",
  https://sinotrade.github.io/tutor/order/CA/), so the run reads only
  SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY and refuses to start while
  SHIOAJI_CA_PATH, SHIOAJI_CA_PASSWORD or SHIOAJI_PERSON_ID is set.
- One lot per order, every order through ``_submit``, which also refuses
  one outside the session. The resting buy is priced at the contract's
  limit_down, where it fills only if the market falls to its limit; the
  refused one is priced below it.
- No market data: prices come from the contract itself, so the run makes no
  kbars, ticks or snapshots query and spends none of the traffic or kbars
  budget shared with data collection and other runs. It reads ``usage()``
  and refuses to start when the day's traffic is spent.
- However the run ends (finished, failed, Ctrl-C, SIGTERM), a fresh login
  cancels this run's open orders and reads the position: if it differs
  from the baseline and the market is open, one lot goes back toward the
  baseline. The report lists anything left, and a cleanup that leaves
  anything fails the run.

The report never holds the key or the login's account identifiers: every
string in it has them replaced.

Usage::

    python scripts/certify_shioaji_simulation.py [--symbol TXFR1] [--no-orders] > report.json

Exit status: 0 certified, 1 not certified, 2 refused before login.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, timedelta
from importlib import metadata
from math import floor, isfinite
from typing import Any

import pandas as pd
from librae.brokers.shioaji_adapter import ShioajiAdapter, ShioajiCredentials, _require_shioaji
from librae.core.cost_model import CostModel
from librae.core.run_config import AccountConfig, RunConfig
from librae.core.strategy import TimeInForce
from librae.core.trading_calendar import TAIFEX_INDEX_CALENDAR, period_start, segment_closes
from librae.live.executor import (
    BrokerUnavailableError,
    ExecutionReport,
    LiveExecutor,
    OrderRequest,
    OrderSide,
    OrderType,
    PositionEffect,
    PositionRequest,
)

_KEY_VARS = ("SHIOAJI_API_KEY", "SHIOAJI_SECRET_KEY")
# The certificate and the ID it signs for are what make a key place real
# orders; a simulation account needs neither.
_REAL_ORDER_VARS = ("SHIOAJI_CA_PATH", "SHIOAJI_CA_PASSWORD", "SHIOAJI_PERSON_ID")
_ACCOUNT_FIELDS = ("account_id", "person_id", "broker_id", "username")
_REDACTED = "<redacted>"
# Shorter values would blank out ordinary text along with them.
_MIN_REDACTED_LENGTH = 4
_LOTS = 1.0
_MIN_LEFT = timedelta(minutes=15)
_ANSWER_TIMEOUT = timedelta(seconds=30)
_POLL_SECONDS = 1.0
_OPEN = frozenset({"submitted", "accepted", "partial", "cancel_pending"})
_FINAL = frozenset({"filled", "cancelled", "rejected"})

# Every step, in order, and whether certification needs it.
PLAN: tuple[tuple[str, bool], ...] = (
    ("login_simulation", True),
    ("traffic", True),
    ("contract_identity", True),
    ("baseline", True),
    ("submit_resting", True),
    ("ack", True),
    ("session_loss", True),
    ("restart_lookup", True),
    ("cancel", True),
    ("reject", True),
    ("fill_open", True),
    ("position_reconcile", True),
    ("margin_reconcile", False),
    ("restart_terminal", True),
    ("fill_close", True),
    ("amend", False),
    ("partial_fill", False),
    ("cleanup", True),
)
_NOT_EXERCISED = {
    "amend": "ShioajiAdapter has no amend; the engine cancels and places a new order",
    "partial_fill": "one-lot orders cannot fill in part",
}

# Clients ``simulation_only`` built, so an adapter can prove its own is one.
_SIMULATION_CLIENTS: list[Any] = []


class SimulationNotConfirmed(RuntimeError):
    """A Shioaji client or adapter would not have been the simulation venue's."""


class _Refused(RuntimeError):
    """An order ``_submit`` will not send."""


class _Stopped(Exception):
    """A step failed in a way that leaves the next ones nothing safe to do."""


def environment_problems(environ: Mapping[str, str]) -> list[str]:
    """Why the environment cannot run a simulation-only certification."""
    problems = [
        f"{name} is set: run with an env file holding only the simulation key"
        for name in _REAL_ORDER_VARS
        if name in environ
    ]
    if environ.get("SHIOAJI_SANDBOX", "").strip().lower() != "true":
        problems.append("SHIOAJI_SANDBOX must be true: the key's env file declares simulation")
    problems += [f"{name} is required" for name in _KEY_VARS if not environ.get(name)]
    return problems


@contextmanager
def simulation_only(sdk: Any) -> Iterator[None]:
    """Refuse every Shioaji client built inside unless ``simulation=True``."""
    original = sdk.Shioaji

    def build(*args: Any, **kwargs: Any) -> Any:
        if args or kwargs.get("simulation") is not True:
            raise SimulationNotConfirmed(
                f"refused a Shioaji client built with simulation={kwargs.get('simulation')!r}"
            )
        client = original(**kwargs)
        _SIMULATION_CLIENTS.append(client)
        return client

    sdk.Shioaji = build
    try:
        yield
    finally:
        sdk.Shioaji = original
        _SIMULATION_CLIENTS.clear()


class Redactor:
    """Replace known secret values in every string of a JSON-like value."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._values: list[str] = []
        self.add(values)

    def add(self, values: Iterable[str]) -> None:
        known = set(self._values)
        known.update(str(v) for v in values if v and len(str(v)) >= _MIN_REDACTED_LENGTH)
        # Longest first, so a value holding another is replaced whole.
        self._values = sorted(known, key=len, reverse=True)

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._values:
                value = value.replace(secret, _REDACTED)
            return value
        if isinstance(value, Mapping):
            return {self(k): self(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self(v) for v in value]
        return value


def segment_close(now: pd.Timestamp, calendar_id: str) -> pd.Timestamp | None:
    """Close of the trading segment ``now`` falls in; None outside every segment."""
    try:
        minute = period_start(now, "1m", calendar_id)
    except ValueError:
        return None
    return segment_closes(pd.DatetimeIndex([minute]), "1m", calendar_id)[0]


def account_identifiers(api: Any) -> set[str]:
    """Identifying values of every account the login exposed."""
    accounts = [getattr(api, "futopt_account", None), getattr(api, "stock_account", None)]
    # The two default accounts are the ones the run uses; the rest only widen redaction.
    with suppress(Exception):
        accounts += list(api.list_accounts() or [])
    return {
        str(getattr(account, name, "") or "")
        for account in accounts
        if account is not None
        for name in _ACCOUNT_FIELDS
    }


class SimulationOrderAdapter(ShioajiAdapter):
    """ShioajiAdapter that places orders on the simulation venue without a CA.

    ``trading_enabled`` demands a certificate, which a simulation account
    does not need, so the read-only switch is lifted here once the adapter
    reports the paper environment on a client ``simulation_only`` built. The
    SDK client exposes no simulation flag of its own to read instead.
    """

    def __init__(self, api_key: str, secret_key: str) -> None:
        credentials = ShioajiCredentials(api_key=api_key, secret_key=secret_key, sandbox=True)
        super().__init__(credentials, simulation=True)
        try:
            environment = self.execution_identity().environment
            if environment != "paper":
                raise SimulationNotConfirmed(f"adapter reports the {environment} environment")
            if not any(client is self._api for client in _SIMULATION_CLIENTS):
                raise SimulationNotConfirmed("adapter's client was not built as a simulation one")
        except Exception:
            self.close()
            raise
        self._read_only = False


@dataclass
class Step:
    name: str
    required: bool
    status: str = "not_run"  # pass | fail | not_exercised | not_run
    note: str = ""
    problems: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def check(self, ok: bool, problem: str) -> None:
        if not ok:
            self.problems.append(problem)


def verdict(steps: Iterable[Step]) -> dict[str, Any]:
    """Certified when every required step ran and none failed."""
    steps = list(steps)
    not_run = [s.name for s in steps if s.required and s.status == "not_run"]
    blocking = [s.name for s in steps if s.required and s.status == "fail"]
    return {
        "certified": not blocking and not not_run,
        "failed": [s.name for s in steps if s.status == "fail"],
        "required_not_run": not_run,
        "not_exercised": [s.name for s in steps if s.status == "not_exercised"],
    }


def _summary(report: ExecutionReport) -> dict[str, Any]:
    return {
        "order_id": report.order_id,
        "status": report.status,
        "filled": report.filled_quantity,
        "average_price": report.average_price,
        "commission": report.commission,
        "tax": report.tax,
        "executed_at": None if report.executed_at is None else report.executed_at.isoformat(),
    }


class Certification:
    """One certification run; ``steps`` holds the record."""

    def __init__(
        self,
        sdk: Any,
        api_key: str,
        secret_key: str,
        *,
        symbol: str,
        orders: bool,
        now: Callable[[], pd.Timestamp],
        sleep: Callable[[float], None],
        log: Callable[[str], None],
    ) -> None:
        self._sdk = sdk
        self._api_key = api_key
        self._secret_key = secret_key
        self.symbol = symbol
        self._orders_requested = orders
        self._now = now
        self._sleep = sleep
        self._log = log
        self.redact = Redactor((api_key, secret_key))
        self.steps = {name: Step(name, required) for name, required in PLAN}
        for name, note in _NOT_EXERCISED.items():
            self.steps[name].status, self.steps[name].note = "not_exercised", note
        self.facts: dict[str, Any] = {}
        self.interrupted = False
        self._adapter: SimulationOrderAdapter | None = None
        self._placed: dict[str, OrderRequest] = {}
        # Unique per run, so a rerun within the same second cannot match
        # another run's custom_field.
        self._run_id = f"cert-{now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        self._baseline = 0.0
        self._alias_position: PositionRequest | None = None
        self._exact_position: PositionRequest | None = None
        self._limit_down = 0.0
        # The fees LiveTrader books for this symbol: Shioaji reports none.
        self.facts["fees"] = "estimated from the cost model"
        self._cost_model = CostModel.from_config(
            RunConfig(
                strategy_name="shioaji_simulation_certification",
                symbols=(symbol,),
                timeframe="1m",
                market="tw_futures",
                data_source="shioaji",
                account=AccountConfig(currency="TWD", initial_cash=1.0),
                mode="live",
                broker="shioaji",
            ),
            symbol=symbol,
        )

    # -- running -------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        started = self._now()
        close = segment_close(started, TAIFEX_INDEX_CALENDAR)
        left = None if close is None else close - started
        orders = self._orders_requested and left is not None and left >= _MIN_LEFT
        if orders:
            skipped = None
        elif not self._orders_requested:
            skipped = "--no-orders"
        elif left is None:
            skipped = "the market is closed"
        else:
            skipped = f"the segment closes in {left / pd.Timedelta(minutes=1):.0f} min"
        self.facts.update(
            started_at=started.isoformat(),
            segment_close=None if close is None else close.isoformat(),
            orders_skipped_because=skipped,
        )
        with simulation_only(self._sdk):
            try:
                self._run(orders)
            except _Stopped:
                pass
            except KeyboardInterrupt:
                self.interrupted = True
                self._log("interrupted: cleaning up")
            finally:
                self._cleanup()
        self.facts["finished_at"] = self._now().isoformat()
        return self.report()

    def report(self) -> dict[str, Any]:
        raw = {
            "script": "certify_shioaji_simulation",
            "shioaji_version": str(getattr(self._sdk, "__version__", "unknown")),
            "librae_version": _librae_version(),
            "symbol": self.symbol,
            **self.facts,
            "interrupted": self.interrupted,
            "verdict": verdict(self.steps.values()),
            "steps": [asdict(step) for step in self.steps.values()],
        }
        # Through JSON first, so every value the redactor sees is a plain one.
        return self.redact(json.loads(json.dumps(raw, default=str)))

    @contextmanager
    def step(self, name: str, *, stop: bool = True) -> Iterator[Step]:
        """Record one step; a failure ends the run there when ``stop``.

        Steps that only read, or whose order the cleanup finds anyway, pass
        ``stop=False`` so one failed check does not hide the rest.
        """
        record = self.steps[name]
        try:
            yield record
        except KeyboardInterrupt:
            record.status, record.error = "fail", "interrupted"
            raise
        except _Stopped:
            raise
        except Exception as exc:
            record.status = "fail"
            record.error = self.redact(f"{type(exc).__name__}: {exc}")
            self._report_step(record)
            if stop:
                raise _Stopped(name) from exc
            return
        if record.status == "not_run":
            record.status = "fail" if record.problems else "pass"
        self._report_step(record)
        if record.status == "fail" and stop:
            raise _Stopped(name)

    def _report_step(self, record: Step) -> None:
        reason = "; ".join(record.problems) or record.error or record.note
        self._log(
            self.redact(f"[{record.status}] {record.name}" + (f": {reason}" if reason else ""))
        )

    def _run(self, orders: bool) -> None:
        with self.step("login_simulation") as s:
            adapter = self._login()
            s.detail["environment"] = adapter.execution_identity().environment
            s.check(adapter._api.futopt_account is not None, "the login exposed no futures account")

        with self.step("traffic") as s:
            s.detail.update(self._usage(adapter))
            s.check(
                s.detail["remaining_bytes"] > 0,
                "no traffic left today; it resets at 08:00 Taipei on the next trading day",
            )
        self.facts["traffic_start"] = self.steps["traffic"].detail

        with self.step("contract_identity") as s:
            self._contract_identity(adapter, s)

        with self.step("baseline") as s:
            positions = self._positions(adapter)
            s.detail["positions"] = positions
            s.check(positions["alias"] == positions["exact"], "alias and target positions differ")
            self._baseline = positions["exact"]
            s.detail["open_orders"] = self._open_orders(adapter)
            s.detail["balance"] = self._attempt(lambda: adapter.get_balance("TWD"))

        if not orders:
            self._session_loss(None, None)
            with self.step("restart_lookup") as s:
                adapter = self._login()
                positions = self._positions(adapter)
                s.detail.update(positions=positions, open_orders=self._open_orders(adapter))
                s.check(
                    positions == self.steps["baseline"].detail["positions"],
                    "positions differ after the new login",
                )
            return
        self._order_lifecycle(adapter)

    def _order_lifecycle(self, adapter: SimulationOrderAdapter) -> None:
        rest = self._request("rest", "buy", "limit", price=self._limit_down, time_in_force="day")
        with self.step("submit_resting") as s:
            report, raw = self._submit(adapter, rest)
            s.detail.update(price=self._limit_down, placement=raw)
            s.check(report.status in ("submitted", "accepted"), f"placement read {report.status}")
            s.check(bool(report.order_id), "the placement carried no order id")
        rest_id = report.order_id

        with self.step("ack") as s:
            report = self._poll(adapter, rest, rest_id, {"accepted"} | _FINAL, s)
            s.check(report.status == "accepted", f"the order read {report.status}, not accepted")
            found = self._find(adapter, rest)
            s.check(found is not None and found.order_id == rest_id, "find_order missed it")
            s.check(rest_id in self._open_ids(adapter), "list_open_orders missed it")

        self._session_loss(rest, rest_id)

        with self.step("restart_lookup") as s:
            adapter = self._login()
            found = self._find(adapter, rest)
            s.detail["find_order"] = None if found is None else _summary(found)
            s.check(found is not None and found.order_id == rest_id, "find_order missed it")
            s.check(found is not None and found.status == "accepted", "it no longer reads open")
            got = self._normalize(adapter, rest, adapter.get_order(rest_id, self.symbol))
            s.check(got.status == "accepted", f"get_order read {got.status}")
            s.check(rest_id in self._open_ids(adapter), "list_open_orders missed it")

        with self.step("cancel") as s:
            raw = adapter.cancel_order(rest_id, self.symbol)
            s.detail["cancel_answer"] = raw
            report = self._settled(adapter, rest, self._normalize(adapter, rest, raw), s)
            s.detail["final"] = _summary(report)
            s.check(report.status == "cancelled", f"the order read {report.status}")
            s.check(report.filled_quantity == 0, "the resting order filled")
            s.check(rest_id not in self._open_ids(adapter), "it is still listed open")

        with self.step("reject", stop=False) as s:
            self._reject(adapter, s)

        opening = self._request("open", "buy", "market", time_in_force="ioc")
        with self.step("fill_open") as s:
            self._fill(adapter, opening, s)

        with self.step("position_reconcile", stop=False) as s:
            self._expect_position(adapter, s, self._baseline + _LOTS)

        with self.step("margin_reconcile", stop=False) as s:
            balance = adapter.get_balance("TWD")
            s.detail["balance"] = balance
            s.check(isfinite(balance["total"]) and balance["total"] > 0, "equity is not positive")
            s.check(
                isfinite(balance["free"]) and balance["free"] > 0,
                "available margin is not positive",
            )

        with self.step("restart_terminal", stop=False) as s:
            adapter = self._login()
            for request, expected in ((opening, "filled"), (rest, "cancelled")):
                found = self._find(adapter, request)
                label = request.client_order_id.rsplit("-", 1)[-1]
                s.detail[label] = None if found is None else _summary(found)
                s.check(
                    found is not None and found.status == expected,
                    f"the {label} order does not read {expected}",
                )
            self._expect_position(adapter, s, self._baseline + _LOTS)
            tags = self._tags(adapter)
            ours = [o["id"] for o in self._open_orders(adapter) if o["clientOrderId"] in tags]
            s.check(not ours, f"orders of this run still open: {ours}")

        closing = self._request(
            "close", "sell", "market", time_in_force="ioc", position_effect="close"
        )
        with self.step("fill_close") as s:
            # restart_terminal may have failed before its login finished.
            adapter = self._adapter or self._login()
            self._fill(adapter, closing, s)
            self._expect_position(adapter, s, self._baseline)

    # -- steps ---------------------------------------------------------------

    def _contract_identity(self, adapter: SimulationOrderAdapter, s: Step) -> None:
        if not self.symbol.endswith(("R1", "R2")):
            raise ValueError(f"{self.symbol} is not an R1/R2 alias")
        alias = adapter._resolve_contract(self.symbol)
        adapter._validate_contract_selection(alias, continuous_alias=True, contract_month=None)
        target = str(getattr(alias, "target_code", "") or "")
        if not target:
            raise ValueError(f"{self.symbol} resolved without a target_code")
        exact = adapter._resolve_contract(target)
        info = adapter._api.contracts.info(exact)
        month = str(
            getattr(info, "delivery_month", None) or getattr(exact, "delivery_month", "") or ""
        )
        adapter._validate_contract_selection(exact, continuous_alias=False, contract_month=month)
        self._limit_down = float(alias.limit_down)
        limit_up = float(alias.limit_up)
        s.check(
            isfinite(self._limit_down) and 0 < self._limit_down < limit_up,
            f"invalid price limits {self._limit_down}..{limit_up}",
        )

        def position(venue_symbol: str, **selector: Any) -> PositionRequest:
            return PositionRequest(
                symbol=venue_symbol,
                venue_symbol=venue_symbol,
                currency="TWD",
                multiplier=1.0,
                security_type="FUT",
                **selector,
            )

        self._alias_position = position(self.symbol, continuous_alias=True)
        self._exact_position = position(target, contract_month=month)
        s.detail.update(
            target_code=target,
            delivery_month=month,
            limit_down=self._limit_down,
            limit_up=limit_up,
        )

    def _session_loss(self, request: OrderRequest | None, order_id: str | None) -> None:
        with self.step("session_loss", stop=False) as s:
            s.note = "the session is ended by logout; a network loss cannot be produced here"
            lost = self._adapter
            if lost is None:
                raise RuntimeError("no session to end")
            lost.close()
            self._adapter = None
            reads: dict[str, Callable[[], object]] = {
                "list_open_orders": lambda: lost.list_open_orders(self.symbol),
                "get_position": lambda: lost.get_position(self._alias_position),
            }
            if request is not None and order_id is not None:
                reads["get_order"] = lambda: lost.get_order(order_id, self.symbol)
                reads["find_order"] = lambda: lost.find_order(request.client_order_id, self.symbol)
            for name, read in reads.items():
                outcome = self._attempt(read)
                s.detail[name] = outcome
                s.check(outcome["raised"], f"{name} answered after logout")
            # Shioaji's simulation may answer margin() locally, so this one
            # is recorded, not judged.
            s.detail["get_balance"] = self._attempt(lambda: lost.get_balance("TWD"))

    def _reject(self, adapter: SimulationOrderAdapter, s: Step) -> None:
        price = float(floor(self._limit_down / 2))
        request = self._request("reject", "buy", "limit", price=price, time_in_force="day")
        s.detail["price"] = price
        try:
            adapter.prepare_order(request.to_signal())
        except ValueError as exc:
            s.detail["prepare_order"] = f"refused: {exc}"
        else:
            s.check(False, "prepare_order let a price below limit_down through")
        report: ExecutionReport | None = None
        try:
            report, raw = self._submit(adapter, request, prepare=False)
        except _Refused:
            raise
        except Exception as exc:
            s.detail["place_order"] = f"raised {type(exc).__name__}: {exc}"
        else:
            s.detail["place_order"] = raw
            if report.status not in _FINAL:
                report = self._poll(adapter, request, report.order_id, {"accepted"} | _FINAL, s)
        found = self._find(adapter, request)
        s.detail["find_order"] = None if found is None else _summary(found)
        seen = found or report
        if seen is None:
            s.detail["engine"] = "placement error and no order found: the account halts"
        elif seen.status == "rejected":
            s.detail["engine"] = "rejected: the engine records the rejection"
        elif seen.status in _OPEN:
            raw = adapter.cancel_order(seen.order_id, self.symbol)
            final = self._settled(adapter, request, self._normalize(adapter, request, raw), s)
            s.detail["cancelled"] = _summary(final)
            s.status = "fail" if s.problems else "not_exercised"
            s.note = "the venue accepted a price below limit_down; the order was cancelled"
        else:
            s.check(False, f"the order read {seen.status}")

    def _fill(self, adapter: SimulationOrderAdapter, request: OrderRequest, s: Step) -> None:
        report, raw = self._submit(adapter, request)
        s.detail["placement"] = raw
        report = self._settled(adapter, request, report, s)
        s.detail["final"] = _summary(report)
        s.check(report.status == "filled", f"the order read {report.status}, not filled")
        s.check(report.filled_quantity == request.quantity, "it did not fill whole")

    def _expect_position(self, adapter: SimulationOrderAdapter, s: Step, size: float) -> None:
        positions = self._positions(adapter)
        s.detail["positions"] = positions
        for route, held in positions.items():
            s.check(held == size, f"the {route} position reads {held}, not {size}")

    # -- calls ---------------------------------------------------------------

    def _login(self) -> SimulationOrderAdapter:
        if self._adapter is not None:
            self._adapter.close()
            self._adapter = None
        adapter = SimulationOrderAdapter(self._api_key, self._secret_key)
        self.redact.add(account_identifiers(adapter._api))
        self._adapter = adapter
        return adapter

    def _usage(self, adapter: SimulationOrderAdapter) -> dict[str, int]:
        usage = adapter._api.usage()
        return {
            name: int(getattr(usage, name))
            for name in ("connections", "bytes", "limit_bytes", "remaining_bytes")
        }

    def _positions(self, adapter: SimulationOrderAdapter) -> dict[str, float]:
        if self._alias_position is None or self._exact_position is None:
            raise RuntimeError("positions read before the contract was identified")
        return {
            "alias": float(adapter.get_position(self._alias_position)["size"]),
            "exact": float(adapter.get_position(self._exact_position)["size"]),
        }

    def _open_orders(self, adapter: SimulationOrderAdapter) -> list[dict[str, Any]]:
        return [
            {key: order.get(key) for key in ("id", "status", "clientOrderId", "side")}
            for order in adapter.list_open_orders(self.symbol)
        ]

    def _open_ids(self, adapter: SimulationOrderAdapter) -> set[str]:
        return {str(order["id"]) for order in self._open_orders(adapter)}

    def _tags(self, adapter: SimulationOrderAdapter) -> dict[str, OrderRequest]:
        """This run's orders by the custom_field the venue carries."""
        return {adapter.broker_client_order_id(cid): req for cid, req in self._placed.items()}

    def _request(
        self,
        label: str,
        side: OrderSide,
        order_type: OrderType,
        *,
        price: float | None = None,
        time_in_force: TimeInForce,
        position_effect: PositionEffect = "open",
    ) -> OrderRequest:
        # OrderRequest refuses a limit order without a positive finite price.
        return OrderRequest(
            client_order_id=f"{self._run_id}-{label}",
            symbol=self.symbol,
            venue_symbol=self.symbol,
            side=side,
            quantity=_LOTS,
            order_type=order_type,
            limit_price=price,
            submitted_at=self._now().to_pydatetime(),
            security_type="FUT",
            continuous_alias=True,
            time_in_force=time_in_force,
            position_effect=position_effect,
        )

    def _normalize(
        self, adapter: SimulationOrderAdapter, request: OrderRequest, raw: object
    ) -> ExecutionReport:
        """The report LiveTrader would read from ``raw``."""
        return LiveExecutor.normalize_report(
            request,
            raw,
            broker_client_order_id=adapter.broker_client_order_id(request.client_order_id),
            estimate_fees=self._cost_model,
        )

    def _find(
        self, adapter: SimulationOrderAdapter, request: OrderRequest
    ) -> ExecutionReport | None:
        raw = adapter.find_order(request.client_order_id, self.symbol)
        return None if raw is None else self._normalize(adapter, request, raw)

    def _submit(
        self, adapter: SimulationOrderAdapter, request: OrderRequest, *, prepare: bool = True
    ) -> tuple[ExecutionReport, dict]:
        """Place ``request``: the only path an order of this run leaves by.

        ``prepare=False`` skips the adapter's own checks, to see what the
        venue does with an order they would refuse.
        """
        if request.quantity != _LOTS:
            raise _Refused(f"{request.client_order_id} is not one lot")
        if segment_close(self._now(), TAIFEX_INDEX_CALENDAR) is None:
            raise _Refused(f"the market is closed for {request.client_order_id}")
        signal = request.to_signal()
        if prepare:
            signal = adapter.prepare_order(signal)
        # Recorded before it goes out: an interrupted placement is looked up too.
        self._placed[request.client_order_id] = request
        raw = adapter.place_order(signal)
        return self._normalize(adapter, request, raw), raw

    def _settled(
        self,
        adapter: SimulationOrderAdapter,
        request: OrderRequest,
        report: ExecutionReport,
        s: Step,
    ) -> ExecutionReport:
        """``report``, or once it is not final, the order read until it is."""
        if report.status in _FINAL:
            return report
        return self._poll(adapter, request, report.order_id, _FINAL, s)

    def _poll(
        self,
        adapter: SimulationOrderAdapter,
        request: OrderRequest,
        order_id: str,
        until: set[str] | frozenset[str],
        s: Step,
    ) -> ExecutionReport:
        """Read the order until its status is one of ``until`` or the answer timeout.

        An answer the engine could not apply is kept in the trail and
        polled past, as LiveTrader polls past it, and counts as a problem.
        """
        deadline = self._now() + _ANSWER_TIMEOUT
        trail: list[dict[str, Any]] = s.detail.setdefault("trail", [])
        while True:
            raw = adapter.get_order(order_id, self.symbol)
            try:
                report = self._normalize(adapter, request, raw)
            except ValueError as exc:
                trail.append({"raw": raw, "unreadable": str(exc)})
                s.check(False, f"an answer did not apply: {exc}")
                report = None
            else:
                entry = {"status": raw.get("status"), "filled": report.filled_quantity}
                if not trail or trail[-1] != entry:
                    trail.append(entry)
                if report.status in until:
                    return report
            if self._now() >= deadline:
                if report is None:
                    raise ValueError(f"order {order_id} gave no answer the engine could apply")
                return report
            self._sleep(_POLL_SECONDS)

    def _attempt(self, call: Callable[[], object]) -> dict[str, Any]:
        try:
            answer = call()
        except Exception as exc:
            return {
                "raised": True,
                "error": f"{type(exc).__name__}: {exc}",
                "read_as_unavailable": isinstance(exc, BrokerUnavailableError),
            }
        return {"raised": False, "answer": answer}

    # -- cleanup -------------------------------------------------------------

    def _cleanup(self) -> None:
        """Leave the account as the run found it, or say what is left."""
        record = self.steps["cleanup"]
        try:
            if self._placed:
                self._settle(record)
        except BaseException as exc:
            record.error = self.redact(f"{type(exc).__name__}: {exc}")
            if isinstance(exc, KeyboardInterrupt):
                self.interrupted = True
        finally:
            record.status = "fail" if record.problems or record.error else "pass"
            if self._adapter is not None:
                self.facts["traffic_end"] = self._attempt(lambda: self._usage(self._adapter))
                self._adapter.close()
                self._adapter = None
            self._report_step(record)

    def _settle(self, record: Step) -> None:
        """Cancel this run's open orders, then bring the position back toward
        the baseline by at most one lot, judged from what the venue holds."""
        # A fresh login: the run may have stopped on a session that is gone.
        adapter = self._login()
        tags = self._tags(adapter)
        open_orders = self._guarded(record, "list_open_orders", lambda: self._open_orders(adapter))
        for order in open_orders or []:
            request = tags.get(order["clientOrderId"])
            if request is not None:
                self._guarded(
                    record,
                    f"cancel {order['id']}",
                    lambda request=request, order_id=str(order["id"]): self._cancel(
                        adapter, request, order_id, record
                    ),
                )
        positions = self._guarded(record, "positions", lambda: self._positions(adapter))
        if positions is None:
            return
        record.detail["positions"] = positions
        if positions["alias"] != positions["exact"]:
            record.check(False, "alias and target positions differ; nothing traded back")
            return
        held = positions["exact"] - self._baseline
        if not held:
            return
        if segment_close(self._now(), TAIFEX_INDEX_CALENDAR) is None:
            record.check(False, f"{held} lots beyond the baseline; the market is closed")
            return
        back = self._request(
            "back",
            "sell" if held > 0 else "buy",
            "market",
            time_in_force="ioc",
            position_effect="close",
        )
        report, _ = self._submit(adapter, back)
        record.detail["traded_back"] = _summary(self._settled(adapter, back, report, record))
        # Read again through both routes: the run passes only on the baseline.
        after = self._positions(adapter)
        record.detail["positions_after"] = after
        for route, size in after.items():
            record.check(
                size == self._baseline,
                f"the {route} position reads {size} after trading back, not {self._baseline}",
            )

    def _cancel(
        self, adapter: SimulationOrderAdapter, request: OrderRequest, order_id: str, record: Step
    ) -> None:
        report = self._normalize(adapter, request, adapter.cancel_order(order_id, self.symbol))
        report = self._settled(adapter, request, report, record)
        record.detail.setdefault("cancelled", []).append(_summary(report))
        record.check(report.status not in _OPEN, f"{order_id} is still open")

    @staticmethod
    def _guarded(record: Step, what: str, call: Callable[[], Any]) -> Any:
        """``call()``, or None with the failure recorded, so cleanup goes on."""
        try:
            return call()
        except Exception as exc:
            record.check(False, f"{what} failed: {type(exc).__name__}: {exc}")
            return None


def _librae_version() -> str:
    try:
        return metadata.version("librae")
    except metadata.PackageNotFoundError:
        return "unknown"


def run(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] = os.environ,
    now: Callable[[], pd.Timestamp] = lambda: pd.Timestamp.now(tz=UTC),
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
) -> tuple[int, dict[str, Any] | None]:
    """Run a certification; returns the exit status and the report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--symbol", default="TXFR1", help="R1/R2 alias to trade (default TXFR1)")
    parser.add_argument(
        "--no-orders", action="store_true", help="run only the steps that place no order"
    )
    args = parser.parse_args(argv)

    problems = environment_problems(environ)
    if problems:
        for problem in problems:
            log(f"refused: {problem}")
        return 2, None
    report = Certification(
        _require_shioaji(),
        environ["SHIOAJI_API_KEY"],
        environ["SHIOAJI_SECRET_KEY"],
        symbol=args.symbol,
        orders=not args.no_orders,
        now=now,
        sleep=sleep,
        log=log,
    ).run()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    result = report["verdict"]
    log(
        "CERTIFIED"
        if result["certified"]
        else f"NOT CERTIFIED: failed {result['failed']}, not run {result['required_not_run']}"
    )
    return (0 if result["certified"] else 1), report


def _interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # As PID 1 in a container, SIGTERM would otherwise be ignored and skip cleanup.
    signal.signal(signal.SIGTERM, _interrupt)
    status, _ = run()
    return status


if __name__ == "__main__":
    sys.exit(main())
