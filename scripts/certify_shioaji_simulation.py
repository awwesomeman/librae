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
position. Each step records what the venue answered; the report is JSON.

Orders go out only while the contract's market is in session with at least
``--min-minutes-left`` before its segment closes. Outside that, or with
``--no-orders``, the run checks login, traffic, contract identity,
positions and open orders before and after a logout and a new login, and
records the order steps as not run.

Safety:

- Simulation only. Every Shioaji client this process builds must be built
  with ``simulation=True`` (``simulation_only``), ``SHIOAJI_SANDBOX`` must
  be ``true``, and each adapter must report the paper environment;
  otherwise the run stops before any order.
- No real-order credentials. A simulation account takes orders without a
  CA ("If you use simulation account, you don't have to activate CA",
  https://sinotrade.github.io/tutor/order/CA/), so the run reads only
  SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY and refuses to start while
  SHIOAJI_CA_PATH, SHIOAJI_CA_PASSWORD or SHIOAJI_PERSON_ID is set.
- Smallest size: one lot per order. The resting buy is priced at the
  contract's limit_down, where it fills only if the market falls to its
  limit; the refused one is priced below it. The run sells what it bought.
- No market data: prices come from the contract itself, so the run makes no
  kbars, ticks or snapshots query and spends none of the traffic or kbars
  budget the data collection and the sim deployments share. Like the
  collector's traffic guard, it reads ``usage()`` and refuses to start when
  the day's traffic is spent.
- Interrupting it (Ctrl-C, SIGTERM) or a failed step cancels the orders it
  left open and, while the market is open, trades back what it holds; the
  report lists anything left.

The report never holds the key or the login's account identifiers: every
string in it has them replaced.

Usage::

    python scripts/certify_shioaji_simulation.py [--symbol TXFR1] [--out report.json]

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
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, timedelta
from importlib import metadata
from math import floor, isfinite
from typing import Any

import pandas as pd
from librae.brokers.shioaji_adapter import ShioajiAdapter, ShioajiCredentials, _require_shioaji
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
_OPEN = frozenset({"submitted", "accepted", "partial", "cancel_pending"})
_FINAL = frozenset({"filled", "cancelled", "rejected"})
_POLL_SECONDS = 1.0

# Every step a certified run passes, in order, and whether certification
# needs it. A step not run counts against certification.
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
    ("cleanup", False),
)
_ORDER_STEPS = frozenset(
    {
        "submit_resting",
        "ack",
        "cancel",
        "reject",
        "fill_open",
        "position_reconcile",
        "margin_reconcile",
        "restart_terminal",
        "fill_close",
    }
)


class SimulationNotConfirmed(RuntimeError):
    """A Shioaji client or adapter would not have been the simulation venue's."""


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
        return original(**kwargs)

    sdk.Shioaji = build
    try:
        yield
    finally:
        sdk.Shioaji = original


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
    reports the paper environment.
    """

    def __init__(self, api_key: str, secret_key: str) -> None:
        credentials = ShioajiCredentials(api_key=api_key, secret_key=secret_key, sandbox=True)
        super().__init__(credentials, simulation=True)
        try:
            environment = self.execution_identity().environment
        except Exception:
            self.close()
            raise
        if environment != "paper":
            self.close()
            raise SimulationNotConfirmed(f"adapter reports the {environment} environment")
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
    failed = [s.name for s in steps if s.status == "fail"]
    not_run = [s.name for s in steps if s.required and s.status == "not_run"]
    blocking = [s.name for s in steps if s.required and s.status == "fail"]
    return {
        "certified": not blocking and not not_run,
        "failed": failed,
        "required_not_run": not_run,
        "not_exercised": [s.name for s in steps if s.status == "not_exercised"],
    }


def _iso(value: object) -> str | None:
    return None if value is None else pd.Timestamp(value).isoformat()


def _summary(report: ExecutionReport) -> dict[str, Any]:
    return {
        "order_id": report.order_id,
        "status": report.status,
        "requested": report.requested_quantity,
        "filled": report.filled_quantity,
        "average_price": report.average_price,
        "commission": report.commission,
        "executed_at": _iso(report.executed_at),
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
        min_left: timedelta,
        answer_timeout: timedelta,
        now: Callable[[], pd.Timestamp],
        sleep: Callable[[float], None],
        log: Callable[[str], None],
    ) -> None:
        self._sdk = sdk
        self._api_key = api_key
        self._secret_key = secret_key
        self.symbol = symbol
        self._orders_requested = orders
        self._min_left = min_left
        self._answer_timeout = answer_timeout
        self._now = now
        self._sleep = sleep
        self._log = log
        self.redact = Redactor((api_key, secret_key))
        self.steps = {name: Step(name, required) for name, required in PLAN}
        self.facts: dict[str, Any] = {}
        self.interrupted = False
        self._adapter: SimulationOrderAdapter | None = None
        self._placed: dict[str, OrderRequest] = {}
        self._partials: list[dict[str, Any]] = []
        self._run_id = "cert-" + now().strftime("%Y%m%dT%H%M%S")
        self._baseline = 0.0
        self._alias_position: PositionRequest | None = None
        self._exact_position: PositionRequest | None = None
        self._limit_down = 0.0

    # -- running -------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        started = self._now()
        close = segment_close(started, TAIFEX_INDEX_CALENDAR)
        left = None if close is None else close - started
        orders = self._orders_requested and left is not None and left >= self._min_left
        self.facts.update(
            started_at=started.isoformat(),
            segment_close=_iso(close),
            orders=orders,
            orders_skipped_because=(
                None
                if orders
                else "--no-orders"
                if not self._orders_requested
                else "the market is closed"
                if close is None
                else f"the segment closes in {left / pd.Timedelta(minutes=1):.0f} min, "
                f"under the {self._min_left / pd.Timedelta(minutes=1):.0f} min asked"
            ),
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
        for name in _ORDER_STEPS:
            step = self.steps[name]
            if step.status == "not_run" and not orders:
                step.note = f"not run: {self.facts['orders_skipped_because']}"
        self.facts["finished_at"] = self._now().isoformat()
        return self.report()

    def report(self) -> dict[str, Any]:
        steps = [asdict(step) for step in self.steps.values()]
        raw = {
            "script": "certify_shioaji_simulation",
            "shioaji_version": str(getattr(self._sdk, "__version__", "unknown")),
            "librae_version": _librae_version(),
            "symbol": self.symbol,
            **self.facts,
            "interrupted": self.interrupted,
            "verdict": verdict(self.steps.values()),
            "steps": steps,
        }
        # Through JSON first, so every value the redactor sees is a plain one.
        return self.redact(json.loads(json.dumps(raw, default=str)))

    @contextmanager
    def step(self, name: str, *, stop: bool = True) -> Iterator[Step]:
        """Record one step; a failure ends the run there when ``stop``.

        Steps that only read, or whose order the cleanup finds by client id
        anyway, pass ``stop=False`` so one failed check does not hide the rest.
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
            api = adapter._api
            s.detail.update(
                environment=adapter.execution_identity().environment,
                futures_account=getattr(api, "futopt_account", None) is not None,
            )
            s.check(s.detail["futures_account"], "the login exposed no futures account")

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
            s.detail.update(price=self._limit_down, placement=raw, normalized=_summary(report))
            s.check(report.status in ("submitted", "accepted"), f"placement read {report.status}")
            s.check(bool(report.order_id), "the placement carried no order id")
        rest_id = report.order_id

        with self.step("ack") as s:
            report = self._poll(adapter, rest, rest_id, {"accepted"} | _FINAL, s)
            s.check(report.status == "accepted", f"the order read {report.status}, not accepted")
            found = self._find(adapter, rest)
            s.detail["find_order"] = None if found is None else _summary(found)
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
            s.detail["get_order"] = _summary(got)
            s.check(got.status == "accepted", f"get_order read {got.status}")
            s.check(rest_id in self._open_ids(adapter), "list_open_orders missed it")

        with self.step("cancel") as s:
            raw = adapter.cancel_order(rest_id, self.symbol)
            report = self._normalize(adapter, rest, raw)
            s.detail["cancel_answer"] = raw
            if report.status not in _FINAL:
                report = self._poll(adapter, rest, rest_id, _FINAL, s)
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
            self._expect_position(adapter, s, self._baseline + 1)

        with self.step("margin_reconcile", stop=False) as s:
            balance = adapter.get_balance("TWD")
            s.detail["balance"] = balance
            total, free = float(balance["total"]), float(balance["free"])
            s.check(isfinite(total) and total > 0, f"equity reads {total}")
            s.check(isfinite(free) and free > 0, f"available margin reads {free}")

        with self.step("restart_terminal", stop=False) as s:
            adapter = self._login()
            for request, expected in ((opening, "filled"), (rest, "cancelled")):
                found = self._find(adapter, request)
                label = request.client_order_id.rsplit("-", 1)[-1]
                s.detail[label] = None if found is None else _summary(found)
                s.check(
                    found is not None and found.status == expected,
                    f"the {label} order reads "
                    f"{'nothing' if found is None else found.status}, not {expected}",
                )
            self._expect_position(adapter, s, self._baseline + 1)
            tags = {adapter.broker_client_order_id(client_id) for client_id in self._placed}
            ours = {o["id"] for o in self._open_orders(adapter) if o.get("clientOrderId") in tags}
            s.check(not ours, f"orders of this run still open: {sorted(ours)}")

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
        self._alias_position = PositionRequest(
            symbol=self.symbol,
            venue_symbol=self.symbol,
            currency="TWD",
            multiplier=1.0,
            security_type="FUT",
            continuous_alias=True,
        )
        self._exact_position = PositionRequest(
            symbol=target,
            venue_symbol=target,
            currency="TWD",
            multiplier=1.0,
            security_type="FUT",
            contract_month=month,
        )
        s.detail.update(
            alias=str(alias.code),
            target_code=target,
            exact_code=str(exact.code),
            delivery_month=month,
            limit_down=self._limit_down,
            limit_up=limit_up,
        )
        self.facts.update(target_code=target, delivery_month=month)

    def _session_loss(self, request: OrderRequest | None, order_id: str | None) -> None:
        with self.step("session_loss", stop=False) as s:
            s.note = "the session is ended by logout; a network loss cannot be produced here"
            lost = self._adapter
            assert lost is not None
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
        self._placed[request.client_order_id] = request
        report: ExecutionReport | None = None
        try:
            raw = adapter.place_order(request.to_signal())
        except Exception as exc:
            s.detail["place_order"] = f"raised {type(exc).__name__}: {exc}"
        else:
            s.detail["place_order"] = raw
            report = self._normalize(adapter, request, raw)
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
            final = self._normalize(
                adapter, request, adapter.cancel_order(seen.order_id, self.symbol)
            )
            if final.status not in _FINAL:
                final = self._poll(adapter, request, seen.order_id, _FINAL, s)
            s.detail["cancelled"] = _summary(final)
            s.status = "fail" if s.problems else "not_exercised"
            s.note = "the venue accepted a price below limit_down; the order was cancelled"
        else:
            s.check(False, f"the order read {seen.status}")

    def _fill(self, adapter: SimulationOrderAdapter, request: OrderRequest, s: Step) -> None:
        report, raw = self._submit(adapter, request)
        s.detail["placement"] = raw
        if report.status not in _FINAL:
            report = self._poll(adapter, request, report.order_id, _FINAL, s)
        s.detail["final"] = _summary(report)
        s.check(report.status == "filled", f"the order read {report.status}, not filled")
        s.check(report.filled_quantity == request.quantity, "it did not fill whole")

    def _expect_position(self, adapter: SimulationOrderAdapter, s: Step, size: float) -> None:
        positions = self._positions(adapter)
        s.detail["positions"] = positions
        s.detail["expected_size"] = size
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
        assert self._alias_position is not None and self._exact_position is not None
        return {
            "alias": float(adapter.get_position(self._alias_position)["size"]),
            "exact": float(adapter.get_position(self._exact_position)["size"]),
        }

    def _open_orders(self, adapter: SimulationOrderAdapter) -> list[dict[str, Any]]:
        return [
            {key: order.get(key) for key in ("id", "status", "clientOrderId", "side", "amount")}
            for order in adapter.list_open_orders(self.symbol)
        ]

    def _open_ids(self, adapter: SimulationOrderAdapter) -> set[str]:
        return {str(order["id"]) for order in self._open_orders(adapter)}

    def _request(
        self,
        label: str,
        side: OrderSide,
        order_type: OrderType,
        *,
        price: float | None = None,
        time_in_force: TimeInForce,
        position_effect: PositionEffect = "open",
        quantity: float = 1.0,
    ) -> OrderRequest:
        return OrderRequest(
            client_order_id=f"{self._run_id}-{label}",
            symbol=self.symbol,
            venue_symbol=self.symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=price,
            submitted_at=self._now().to_pydatetime(),
            security_type="FUT",
            continuous_alias=True,
            time_in_force=time_in_force,
            position_effect=position_effect,
        )

    @staticmethod
    def _normalize(
        adapter: SimulationOrderAdapter, request: OrderRequest, raw: object
    ) -> ExecutionReport:
        """The report LiveTrader would read from ``raw``."""
        return LiveExecutor.normalize_report(
            request,
            raw,
            broker_client_order_id=adapter.broker_client_order_id(request.client_order_id),
        )

    def _find(
        self, adapter: SimulationOrderAdapter, request: OrderRequest
    ) -> ExecutionReport | None:
        raw = adapter.find_order(request.client_order_id, self.symbol)
        return None if raw is None else self._normalize(adapter, request, raw)

    def _submit(
        self, adapter: SimulationOrderAdapter, request: OrderRequest
    ) -> tuple[ExecutionReport, dict]:
        if segment_close(self._now(), TAIFEX_INDEX_CALENDAR) is None:
            raise RuntimeError("the market closed before this order")
        signal = adapter.prepare_order(request.to_signal())
        # Recorded before it goes out: an interrupted placement is looked up too.
        self._placed[request.client_order_id] = request
        raw = adapter.place_order(signal)
        return self._normalize(adapter, request, raw), raw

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
        deadline = self._now() + self._answer_timeout
        trail: list[dict[str, Any]] = s.detail.setdefault("trail", [])
        while True:
            raw = adapter.get_order(order_id, self.symbol)
            try:
                report = self._normalize(adapter, request, raw)
            except ValueError as exc:
                trail.append({"at": self._now().isoformat(), "raw": raw, "unreadable": str(exc)})
                s.check(False, f"an answer did not apply: {exc}")
                report = None
            else:
                entry = {
                    "status": raw.get("status"),
                    "normalized": report.status,
                    "filled": report.filled_quantity,
                }
                if not trail or {k: trail[-1].get(k) for k in entry} != entry:
                    trail.append({"at": self._now().isoformat(), **entry})
                if report.status == "partial":
                    self._partials.append({"order": request.client_order_id, **entry})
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
                "cause": type(exc.__cause__).__name__ if exc.__cause__ else None,
            }
        return {"raised": False, "answer": answer}

    # -- cleanup -------------------------------------------------------------

    def _cleanup(self) -> None:
        """Cancel this run's open orders and trade back what it holds."""
        partial = self.steps["partial_fill"]
        if self._partials:
            partial.status, partial.detail["seen"] = "pass", self._partials
        else:
            partial.status = "not_exercised"
            partial.note = "one-lot orders cannot fill in part"
        amend = self.steps["amend"]
        amend.status = "not_exercised"
        amend.note = "ShioajiAdapter has no amend; the engine cancels and places a new order"
        record = self.steps["cleanup"]
        try:
            if self._placed:
                self._settle(record)
            record.status = "fail" if record.problems else "pass"
        except BaseException as exc:
            record.status = "fail"
            record.error = self.redact(f"{type(exc).__name__}: {exc}")
            if isinstance(exc, KeyboardInterrupt):
                self.interrupted = True
        finally:
            try:
                if self._adapter is not None:
                    self.facts["traffic_end"] = self._usage(self._adapter)
            except Exception as exc:
                self.facts["traffic_end"] = f"unread: {type(exc).__name__}"
            if self._adapter is not None:
                self._adapter.close()
                self._adapter = None
            self._report_step(record)

    def _settle(self, record: Step) -> None:
        # A fresh login: the run may have stopped on a session that is gone.
        adapter = self._login()
        held = 0.0
        for client_id, request in self._placed.items():
            found = self._find(adapter, request)
            if found is None:
                continue
            if found.status in _OPEN:
                found = self._normalize(
                    adapter, request, adapter.cancel_order(found.order_id, self.symbol)
                )
                if found.status not in _FINAL:
                    found = self._poll(adapter, request, found.order_id, _FINAL, record)
                record.detail.setdefault("cancelled", []).append(client_id)
            if found.status in _OPEN:
                record.check(False, f"{client_id} is still open")
            held += found.filled_quantity if request.side == "buy" else -found.filled_quantity
        record.detail["held_by_run"] = held
        if not held:
            return
        if segment_close(self._now(), TAIFEX_INDEX_CALENDAR) is None:
            record.check(False, f"the run still holds {held} lots; the market is closed")
            return
        back = self._request(
            "back",
            "sell" if held > 0 else "buy",
            "market",
            time_in_force="ioc",
            position_effect="close",
            quantity=abs(held),
        )
        report, _ = self._submit(adapter, back)
        if report.status not in _FINAL:
            report = self._poll(adapter, back, report.order_id, _FINAL, record)
        record.detail["traded_back"] = _summary(report)
        record.check(report.status == "filled", f"trading back read {report.status}")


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
    parser.add_argument("--out", default="-", help="report path, '-' for stdout (default)")
    parser.add_argument(
        "--no-orders", action="store_true", help="run only the steps that place no order"
    )
    parser.add_argument(
        "--min-minutes-left",
        type=float,
        default=15.0,
        help="place orders only with this long left before the segment closes (default 15)",
    )
    parser.add_argument(
        "--answer-timeout",
        type=float,
        default=30.0,
        help="seconds to wait for each order to reach the expected status (default 30)",
    )
    args = parser.parse_args(argv)

    problems = environment_problems(environ)
    if problems:
        for problem in problems:
            log(f"refused: {problem}")
        return 2, None
    certification = Certification(
        _require_shioaji(),
        environ["SHIOAJI_API_KEY"],
        environ["SHIOAJI_SECRET_KEY"],
        symbol=args.symbol,
        orders=not args.no_orders,
        min_left=timedelta(minutes=args.min_minutes_left),
        answer_timeout=timedelta(seconds=args.answer_timeout),
        now=now,
        sleep=sleep,
        log=log,
    )
    report = certification.run()
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out == "-":
        print(text)
    else:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    result = report["verdict"]
    log(
        "CERTIFIED"
        if result["certified"]
        else "NOT CERTIFIED: failed "
        f"{result['failed'] or 'none'}, not run {result['required_not_run'] or 'none'}"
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
