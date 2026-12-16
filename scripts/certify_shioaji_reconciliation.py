#!/usr/bin/env python3
"""Evidence LiveTrader's futures position and margin reconciliation on Shioaji's simulation venue.

A ``mode=live`` LiveTrader holds one lot of an R1 alias (default
``MXFR1``), long or short (``--side``), on a Shioaji simulation account
while every reconciliation read it makes is recorded. One command runs up
to three processes in turn:

1. ``open``: login; the alias's target contract checked against librae's
   TAIFEX contract rules; the futures account's margin read, through the
   SDK's default account and through ``futopt_account``; the account
   required flat with no open order on the alias. A LiveTrader started on an
   empty checkpoint opens one lot at market, then runs until two periodic
   reconciliation rounds have passed with the lot held. After each round
   the same position is read through the alias and through the dated
   contract it names.
2. ``resume``: a new process on the same checkpoint. Startup reconciliation
   must restore the lot without a halt or a second order; after a periodic
   round the strategy closes the lot through LiveTrader. Once both routes
   read flat, the session is logged out and contract lookups and a position
   read are tried on it.
3. ``flatten``: only when this run sent an order and no phase confirmed it
   closed. A fresh login trades the alias back to flat by at most one lot,
   judged from the venue. ``--phase flatten`` runs it alone.

The checkpoint is a file in the run directory (``FileStateStore``), so the
restart in step 2 is a new process, not a new object.

A Shioaji fill report carries no fee, so LiveTrader books each fill's
commission and tax estimated from the symbol's cost model; the reports and
the summary give the amounts it booked. The alias goes through the
registry's route as a deployment's does, with no instrument override.

Safety, on top of ``certify_shioaji_simulation``'s guards (simulation-only
clients, a simulation key file holding no real-order variable, the paper
environment checked on every adapter):

- One lot. Every order, the engine's and the cleanup's, passes
  ``GuardedAdapter._check``: a market order for one lot of the alias, in
  session at least ``cert._MIN_LEFT`` before the segment closes and before
  ``--deadline``, within the phase's order budget, and leaving the venue
  position, read through both routes just before, at the phase's target
  (one lot on ``--side`` to open, flat otherwise). Anything else is refused
  and the phase stops.
- Any halt, skipped decision, refused order, failed or skipped
  reconciliation round, unexpected ledger or venue position, timeout or
  interrupt stops the phase; a phase that stopped trades back what this run
  opened before it exits.
- An account holding any futures position, or an open order on the alias,
  at the start is not traded on.
- ``margin().available_margin`` at or below zero stops the run before any
  order: LiveTrader drops an entry its free balance cannot fund.
  ``--assume-free-margin`` answers that check with a stated value instead,
  only while the venue reports none, and the report says so.

The key file is read in this process and never printed. The step log,
engine logs and reports have the key, secret and the login's account
identifiers replaced; the summary carries no order id.

The run fits in the TAIFEX trading session it starts in, day or night:
``--deadline`` is a Taipei ``HH:MM`` at its next occurrence, which must fall
in that session, and the account must be flat by it or by the session's
close less ``cert._MIN_LEFT``, whichever comes first (``window``).

Usage::

    uv run --extra tw-live python scripts/certify_shioaji_reconciliation.py \\
        --credentials .credentials/<simulation-key>.env --side long --deadline 13:00

``--preflight`` checks the key file, the contract rules and the time window
without logging in. Everything a run writes goes to ``--out`` (default a
new ``logs/shioaji-reconciliation/<UTC time>-<random>/`` per invocation, so a
preflight and a run started in the same second do not share one):
``steps.log``, one JSON report and one engine log per phase, and
``summary.md``.

Exit status: 0 evidenced, 1 not evidenced, 2 refused before login.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import metadata
from numbers import Real
from pathlib import Path
from typing import Any

import pandas as pd
from librae.brokers.shioaji_adapter import _MONTH_LETTERS, ShioajiAdapter, _require_shioaji
from librae.core.cost_model import CostModel
from librae.core.run_config import AccountConfig, ExecutionPolicy, RunConfig, RuntimePolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.taifex import taifex_last_trading_close, taifex_rolled_month
from librae.core.trading_calendar import TAIFEX_INDEX_CALENDAR, session_label
from librae.live.alerts import Alerts
from librae.live.engine import LiveTrader
from librae.live.executor import (
    BrokerUnavailableError,
    LiveExecutor,
    OrderRequest,
    PositionRequest,
)
from librae.live.state import LiveRuntimeState, TrackedOrder

import certify_shioaji_simulation as cert

_TAIPEI = "Asia/Taipei"
_CURRENCY = "TWD"
_LOT = 1.0
_POLL_SECONDS = 5
_RECONCILIATION_SECONDS = 60
_WARMUP_BARS = 5
# Periodic rounds a phase waits for with the lot held before it moves on.
_HELD_ROUNDS = {"open": 2, "resume": 1}
_PHASE_TIMEOUT = timedelta(minutes=15)
# Two order phases and a flatten, with room to spare.
_RUN_BUDGET = timedelta(minutes=35)
# A phase still running this close to the deadline stops and trades back.
_STOP_BEFORE_DEADLINE = timedelta(minutes=5)
# The ledger's cash when the venue reports no equity to start it from.
_DEFAULT_INITIAL_CASH = 1_000_000.0
_ANSWER_TIMEOUT = timedelta(seconds=30)
_PROBE_TIMEOUT_SECONDS = 30.0
_FINAL = frozenset({"filled", "cancelled", "rejected"})
_MARGIN_FIELDS = (
    "equity",
    "equity_amount",
    "available_margin",
    "initial_margin",
    "maintenance_margin",
    "risk_indicator",
    "future_open_position",
    "today_balance",
    "yesterday_balance",
    "fee",
    "tax",
)
_STRATEGY_NAME = "shioaji_reconciliation_evidence"
_ORDER_PHASES = ("open", "resume")


class OrderRefused(RuntimeError):
    """An order this run will not send."""


class _PhaseStopped(Exception):
    """A phase met a state it cannot go on from; ``flatten`` follows."""


def _iso(ts: pd.Timestamp | datetime | None) -> str | None:
    if ts is None:
        return None
    return pd.Timestamp(ts).tz_convert(_TAIPEI).isoformat(timespec="seconds")


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


# -- inputs --------------------------------------------------------------------


def read_env_file(path: Path) -> dict[str, str]:
    """Variables of a Docker env file, as ``trade.sh`` passes one to Docker.

    Each line is blank, a ``#`` comment at column 0, or ``NAME=value`` with
    the value taken as written (``trade.sh``'s ``env_file_problems``). Nothing
    read here is printed: a bad line is named by its number only.
    """
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.removesuffix("\r")
        if not line.strip() or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"{path}: line {number} is not NAME=value")
        if name in values:
            raise ValueError(f"{path}: line {number} sets {name} a second time")
        values[name] = value
    return values


def credential_problems(values: Mapping[str, str], environ: Mapping[str, str]) -> list[str]:
    """Why the key file, or this process's environment, cannot run a simulation-only run."""
    problems = cert.environment_problems(values)
    problems += [
        f"{name}'s value is quoted: an env file's value is taken as written"
        for name in cert._KEY_VARS
        if len(value := values.get(name, "")) >= 2 and value[0] in "\"'" and value[-1] == value[0]
    ]
    problems += [
        f"{name} is set in this process's environment: unset it"
        for name in cert._REAL_ORDER_VARS
        if name in environ
    ]
    return problems


def deadline_at(text: str, now: pd.Timestamp) -> pd.Timestamp:
    """``--deadline`` as an instant, in UTC.

    ``HH:MM`` is Taipei time at its next occurrence after ``now``, so a night
    session's deadline may fall after midnight. The phases are handed the
    instant the run resolved, as an ISO timestamp, and keep it as given.
    """
    if re.fullmatch(r"\d{2}:\d{2}", text):
        hours, minutes = int(text[:2]), int(text[3:])
        if hours > 23 or minutes > 59:
            raise ValueError(f"--deadline {text!r} is not a time of day")
        day = now.tz_convert(_TAIPEI).normalize()
        at = day + pd.Timedelta(hours=hours, minutes=minutes)
        if at <= now:
            at += pd.Timedelta(days=1)
        return at.tz_convert(UTC)
    try:
        at = pd.Timestamp(text)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise ValueError(f"--deadline must be HH:MM, got {text!r}")
    return at.tz_convert(UTC)


def near_month(now: pd.Timestamp) -> str:
    """The month an R1 alias names at ``now``: the nearest month still trading.

    By librae's TAIFEX rules: a month stops trading at its last trading close
    (``taifex_last_trading_close``), after which the alias names the next.
    """
    local = now.tz_convert(_TAIPEI)
    year, month = local.year, local.month
    for _ in range(3):
        contract_month = f"{year}{month:02d}"
        if taifex_last_trading_close(contract_month) > now:
            return contract_month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    raise ValueError(f"no TAIFEX month trades after {now}")


def dated_code(symbol: str, contract_month: str) -> str:
    """The code librae's Shioaji adapter builds for ``contract_month`` of ``symbol``'s product."""
    return f"{symbol[:-2]}{_MONTH_LETTERS[int(contract_month[4:]) - 1]}{contract_month[3]}"


def window(
    now: pd.Timestamp, deadline: pd.Timestamp, budget: timedelta
) -> tuple[pd.Timestamp | None, list[str]]:
    """When a run started at ``now`` must be flat by, and why it cannot start.

    The earlier of ``deadline`` and the close of the session ``now`` is in,
    less ``cert._MIN_LEFT``, after which no order goes out; a deadline past
    that close names another session and is refused.
    """
    close = cert.segment_close(now, TAIFEX_INDEX_CALENDAR)
    if close is None:
        return None, ["the TAIFEX market is closed"]
    if deadline > close:
        return None, [f"the deadline {_iso(deadline)} is past this session's close {_iso(close)}"]
    end = min(deadline, close - cert._MIN_LEFT)
    if now + budget > end:
        return end, [f"{budget} does not fit before {_iso(end)} (session close {_iso(close)})"]
    return end, []


# -- records -------------------------------------------------------------------


class Recorder:
    """The run's timestamped step log, shared by its processes, with secrets replaced."""

    def __init__(
        self,
        path: Path,
        phase: str,
        redact: cert.Redactor,
        now: Callable[[], pd.Timestamp],
        echo: Callable[[str], None],
    ) -> None:
        self._path = path
        self._phase = phase
        self._redact = redact
        self._now = now
        self._echo = echo

    def __call__(self, message: str) -> None:
        line = f"{_iso(self._now())} [{self._phase}] {self._redact(message)}"
        with self._path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
        self._echo(line)


class RedactingFilter(logging.Filter):
    """Replace known secrets in every record a handler writes, traceback included."""

    def __init__(self, redact: cert.Redactor) -> None:
        super().__init__()
        self._redact = redact

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = self._redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


@dataclass
class CallLog:
    """Every broker read and order of a phase, tagged with what was running."""

    now: Callable[[], pd.Timestamp]
    context: str = "setup"
    entries: list[dict[str, Any]] = field(default_factory=list)

    def add(self, call: str, **detail: Any) -> None:
        self.entries.append(
            {"at": _iso(self.now()), "context": self.context, "call": call, **detail}
        )

    @contextmanager
    def under(self, context: str) -> Iterator[None]:
        previous, self.context = self.context, context
        try:
            yield
        finally:
            self.context = previous


class CapturedAlerts:
    """A notifier that keeps each alert's text for the report."""

    enabled = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_message(self, text: str, *, audience: str, silent: bool) -> bool:
        self.messages.append(re.sub(r"<[^>]+>", "", text))
        return True


class FileStateStore:
    """A LiveTrader checkpoint in one file of the run directory.

    Durable across the process restart this script makes, which is all it
    claims: a run directory serves one run, and the lease is a file lock
    held for the process's life.
    """

    restart_durable = True

    def __init__(self, path: Path) -> None:
        self._path = path
        self._leases: dict[str, int] = {}

    def _states(self) -> dict[str, Any]:
        return json.loads(self._path.read_text(encoding="utf-8")) if self._path.exists() else {}

    def load(self, state_key: str) -> LiveRuntimeState | None:
        raw = self._states().get(state_key)
        return None if raw is None else LiveRuntimeState.from_dict(raw)

    def save(self, state: LiveRuntimeState, orders: Sequence[TrackedOrder] = ()) -> None:
        states = self._states()
        states[state.state_key] = state.to_dict()
        staged = self._path.with_name(self._path.name + ".tmp")
        staged.write_text(json.dumps(states), encoding="utf-8")
        os.replace(staged, self._path)
        if orders:
            with self._path.with_name("orders.ledger.jsonl").open("a", encoding="utf-8") as log:
                for order in orders:
                    log.write(json.dumps(order.to_dict(), default=str) + "\n")

    def acquire_lease(self, state_key: str) -> bool:
        if state_key in self._leases:
            return True
        name = hashlib.sha256(state_key.encode()).hexdigest()[:16]
        descriptor = os.open(self._path.with_name(f"lease-{name}.lock"), os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return False
        self._leases[state_key] = descriptor
        return True

    def release_lease(self, state_key: str) -> None:
        descriptor = self._leases.pop(state_key, None)
        if descriptor is not None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


# -- the venue -------------------------------------------------------------------


@dataclass(frozen=True)
class ContractIdentity:
    """The alias, the month it names, and the dated contract that month is."""

    symbol: str
    month: str
    target_code: str
    delivery_month: str
    schedule_month: str

    def request(self, route: str) -> PositionRequest:
        """The position read through ``route``: ``alias`` or ``dated``."""
        if route == "alias":
            selector: dict[str, Any] = {"venue_symbol": self.symbol, "continuous_alias": True}
        else:
            selector = {"venue_symbol": self.target_code, "contract_month": self.month}
        return PositionRequest(
            symbol=self.symbol,
            currency=_CURRENCY,
            multiplier=1.0,
            security_type="FUT",
            **selector,
        )


@dataclass
class OrderGuard:
    """What one phase may send: ``budget`` market orders that leave the venue at ``target``."""

    symbol: str
    target: float
    deadline: pd.Timestamp
    now: Callable[[], pd.Timestamp]
    orders_file: Path
    budget: int = 1
    placed: list[dict[str, Any]] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)


class GuardedAdapter(cert.SimulationOrderAdapter):
    """The simulation adapter LiveTrader trades through: every order checked, every read recorded.

    ``assumed_free`` answers ``get_balance``'s free balance only while the
    venue reports none, so LiveTrader's entry funding check can pass on a
    simulation account with no margin; each such answer is recorded.
    """

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        guard: OrderGuard,
        calls: CallLog,
        assumed_free: float | None = None,
    ) -> None:
        super().__init__(api_key, secret_key)
        self.guard = guard
        self.calls = calls
        self.assumed_free = assumed_free
        self.identity: ContractIdentity | None = None

    # -- reads ---------------------------------------------------------------

    def get_position(self, request: PositionRequest) -> dict:
        route = {
            "venue_symbol": request.venue_symbol,
            "continuous_alias": request.continuous_alias,
            "contract_month": request.contract_month,
        }
        try:
            answer = super().get_position(request)
        except Exception as exc:
            self.calls.add("get_position", request=route, raised=_error(exc))
            raise
        self.calls.add(
            "get_position",
            request=route,
            size=float(answer["size"]),
            avg_price=answer.get("avg_price"),
        )
        return answer

    def get_balance(self, currency: str) -> dict[str, float]:
        try:
            answer = super().get_balance(currency)
        except Exception as exc:
            self.calls.add("get_balance", raised=_error(exc))
            raise
        entry: dict[str, Any] = {"total": answer["total"], "free": answer["free"]}
        if self.assumed_free is not None and answer["free"] <= 0:
            answer = {**answer, "free": self.assumed_free}
            entry["free_assumed"] = self.assumed_free
        self.calls.add("get_balance", **entry)
        return answer

    def list_open_orders(self, symbol: str) -> list[dict]:
        try:
            answer = super().list_open_orders(symbol)
        except Exception as exc:
            self.calls.add("list_open_orders", symbol=symbol, raised=_error(exc))
            raise
        self.calls.add("list_open_orders", symbol=symbol, open=len(answer))
        return answer

    def venue_position(self) -> dict[str, float]:
        """The alias's position through both routes, recorded."""
        if self.identity is None:
            raise RuntimeError("the contract was not identified")
        return {
            route: float(self.get_position(self.identity.request(route))["size"])
            for route in ("alias", "dated")
        }

    # -- orders --------------------------------------------------------------

    def place_order(self, signal: dict) -> dict:
        try:
            with self.calls.under("guard"):
                self._check(signal)
        except Exception as exc:
            self.guard.refusals.append(_error(exc))
            self.calls.add("place_order", refused=_error(exc))
            raise
        tag = (
            self.broker_client_order_id(signal["client_order_id"])
            if signal.get("client_order_id")
            else ""
        )
        entry = {
            "at": _iso(self.guard.now()),
            "side": signal["side"],
            "quantity": float(signal["quantity"]),
            "order_type": signal["order_type"],
            "time_in_force": signal.get("time_in_force"),
            "tag": tag,
        }
        self.guard.placed.append(entry)
        with self.guard.orders_file.open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
        answer = super().place_order(signal)
        entry["status"] = answer.get("status")
        self.calls.add("place_order", side=entry["side"], status=entry["status"])
        return answer

    def _check(self, signal: Mapping[str, Any]) -> None:
        guard = self.guard
        if self.execution_identity().environment != "paper" or not any(
            client is self._api for client in cert._SIMULATION_CLIENTS
        ):
            raise cert.SimulationNotConfirmed("the adapter is not on a simulation client")
        if signal.get("symbol") != guard.symbol:
            raise OrderRefused(f"{signal.get('symbol')} is not {guard.symbol}")
        if float(signal.get("quantity", 0)) != _LOT:
            raise OrderRefused(f"{signal.get('quantity')} lots is not one")
        if signal.get("order_type") != "market":
            raise OrderRefused(f"a {signal.get('order_type')} order is not a market one")
        if len(guard.placed) >= guard.budget:
            raise OrderRefused(f"the phase's {guard.budget} order(s) went out already")
        now = guard.now()
        close = cert.segment_close(now, TAIFEX_INDEX_CALENDAR)
        if close is None or close - now < cert._MIN_LEFT:
            raise OrderRefused("the market is closed or closes within the margin")
        if now >= guard.deadline:
            raise OrderRefused("the deadline has passed")
        held = self.venue_position()
        if held["alias"] != held["dated"]:
            raise OrderRefused(f"the alias and dated routes disagree: {held}")
        after = held["dated"] + (_LOT if signal.get("side") == "buy" else -_LOT)
        if after != guard.target:
            raise OrderRefused(f"it would leave {after:g} lots, not {guard.target:g}")


def identify_contract(
    adapter: ShioajiAdapter, symbol: str, now: pd.Timestamp
) -> tuple[ContractIdentity, list[str]]:
    """The alias's target checked against librae's rules; the problems found."""
    if not symbol.endswith("R1"):
        raise ValueError(f"{symbol} is not an R1 alias")
    month = near_month(now)
    alias = adapter._resolve_contract(symbol)
    adapter._validate_contract_selection(alias, continuous_alias=True, contract_month=None)
    target = str(getattr(alias, "target_code", "") or "")
    built = adapter.dated_contract_symbol(symbol, month)
    exact = adapter._resolve_contract(built)
    info = adapter._api.contracts.info(exact)
    delivery = str(
        getattr(info, "delivery_month", None) or getattr(exact, "delivery_month", "") or ""
    )
    identity = ContractIdentity(
        symbol=symbol,
        month=month,
        target_code=target,
        delivery_month=delivery,
        schedule_month=taifex_rolled_month(session_label(now, TAIFEX_INDEX_CALENDAR)),
    )
    problems = []
    if target != built:
        problems.append(f"{symbol} targets {target!r}, not {built} ({month})")
    if delivery != month:
        problems.append(f"{built} delivers {delivery!r}, not {month}")
    return identity, problems


def margin_facts(adapter: ShioajiAdapter) -> dict[str, Any]:
    """The futures margin through the SDK's default account and through ``futopt_account``."""
    api = adapter._api

    def numbers(margin: object) -> dict[str, Any]:
        values: dict[str, Any] = {
            name: float(value)
            for name in _MARGIN_FIELDS
            if isinstance(value := getattr(margin, name, None), Real)
        }
        status = getattr(margin, "status", None)
        values["status"] = None if status is None else str(getattr(status, "value", status))
        return values

    default = numbers(api.margin())
    futures = numbers(api.margin(account=api.futopt_account))
    balance = adapter.get_balance(_CURRENCY)
    return {
        "default_account": default,
        "futures_account": futures,
        "same_answer": default == futures,
        "stock_account_present": getattr(api, "stock_account", None) is not None,
        "get_balance": balance,
        "equity_nonzero": default.get("equity", 0.0) != 0.0,
        "available_margin_nonzero": default.get("available_margin", 0.0) != 0.0,
    }


def account_positions(adapter: ShioajiAdapter) -> list[dict[str, Any]]:
    """Every futures position the account holds: code, side, lots, price."""
    api = adapter._api
    return [
        {
            "code": str(position.code),
            "direction": str(getattr(position.direction, "value", position.direction)),
            "quantity": float(position.quantity),
            "price": float(position.price),
        }
        for position in api.list_positions(account=api.futopt_account)
    ]


def usage_left(adapter: ShioajiAdapter) -> int:
    return int(adapter._api.usage().remaining_bytes)


# -- the engine ------------------------------------------------------------------


class OneLot(Strategy):
    """Opens one lot on ``side`` while ``phase`` is ``enter``, closes it on ``exit``.

    Each at most once per process.
    """

    def __init__(self, symbol: str, side: str = "long") -> None:
        self.symbol = symbol
        self.side = side
        self.phase = "enter"
        self.sent: set[str] = set()
        self.decisions: list[dict[str, Any]] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        held = bool(ctx.positions.get(self.symbol))
        intent: list[OrderIntent] = []
        if self.phase == "enter" and not held and "enter" not in self.sent:
            intent = [
                OrderIntent(
                    action=self.side, symbol=self.symbol, quantity=_LOT, time_in_force="ioc"
                )
            ]
        elif self.phase == "exit" and held and "exit" not in self.sent:
            intent = [OrderIntent(action="close", symbol=self.symbol, time_in_force="ioc")]
        if intent:
            self.sent.add(self.phase)
        self.decisions.append(
            {
                "bar": _iso(pd.Timestamp(ctx.ts)),
                "phase": self.phase,
                "held": held,
                "intent": intent[0].action if intent else None,
            }
        )
        return intent


def _whole_history(history: pd.DataFrame) -> pd.DataFrame:
    return history


def build_config(symbol: str, initial_cash: float) -> RunConfig:
    return RunConfig(
        strategy_name=_STRATEGY_NAME,
        symbols=[symbol],
        timeframe="M1",
        market="tw_futures",
        data_source="shioaji",
        broker="shioaji",
        account=AccountConfig(currency=_CURRENCY, initial_cash=initial_cash),
        mode="live",
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None, warmup_periods=_WARMUP_BARS
        ),
        runtime=RuntimePolicy(
            poll_seconds=_POLL_SECONDS, reconciliation_interval_seconds=_RECONCILIATION_SECONDS
        ),
        params={},
    )


def cost_model(symbol: str) -> CostModel:
    """The cost model LiveTrader estimates ``symbol``'s fill fees from."""
    return CostModel.from_config(build_config(symbol, _DEFAULT_INITIAL_CASH), symbol=symbol)


def _runtime_revision() -> str:
    return f"{_STRATEGY_NAME}-{_librae_version()}"


def _ledger(trader: LiveTrader) -> dict[str, dict[str, Any]]:
    return {
        symbol: {
            "side": position.side,
            "quantity": float(position.quantity),
            "entry_price": float(position.entry_price),
        }
        for symbol, position in trader._positions.items()
    }


def _reads(calls: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The reconciliation reads among ``calls``."""
    return [
        dict(call)
        for call in calls
        if call["call"] in ("get_position", "get_balance", "list_open_orders")
    ]


class Monitor:
    """Watches a LiveTrader once per cycle; stops it when its phase is done or goes wrong."""

    def __init__(
        self,
        phase: str,
        *,
        strategy: OneLot,
        adapter: GuardedAdapter,
        now: Callable[[], pd.Timestamp],
        stop_at: pd.Timestamp,
        log: Callable[[str], None],
    ) -> None:
        self.phase = phase
        self.trader: LiveTrader | None = None
        self._strategy = strategy
        self._adapter = adapter
        self._now = now
        self._stop_at = stop_at
        self._log = log
        self._seen = len(adapter.calls.entries)
        self.done = False
        self.problems: list[str] = []
        self.startup: dict[str, Any] = {}
        self.rounds: list[dict[str, Any]] = []
        self.fill: dict[str, Any] | None = None
        self.close: dict[str, Any] | None = None

    def _new_calls(self) -> list[dict[str, Any]]:
        entries = self._adapter.calls.entries
        new, self._seen = entries[self._seen :], len(entries)
        return new

    def _stop(self, problem: str | None = None) -> None:
        if problem is not None:
            self.problems.append(problem)
            self._log(f"stopping: {problem}")
        assert self.trader is not None
        self.trader.stop()

    def _side_reads(self) -> dict[str, Any]:
        with self._adapter.calls.under("monitor"):
            return {
                "positions": self._adapter.venue_position(),
                "account": account_positions(self._adapter),
            }

    def event(self, record: Mapping[str, Any]) -> None:
        """A runtime event: any skipped decision, failed group or halt stops the phase."""
        if record["event_type"] in ("decision_skipped", "group_failed", "halted") and self.trader:
            self._stop(f"runtime event {record['event_type']} ({record.get('reason')})")

    def ready(self, _run_id: str) -> None:
        """After startup reconciliation, before the first cycle."""
        trader = self.trader
        assert trader is not None
        ledger = _ledger(trader)
        self.startup = {
            "at": _iso(self._now()),
            "halted": trader._halted,
            "ledger": ledger,
            "reads": [c for c in _reads(self._new_calls()) if c["context"] == "startup"],
        }
        self._adapter.calls.context = "running"
        self._log(f"startup reconciliation done: halted={trader._halted}, ledger={ledger}")
        if trader._halted:
            return self._stop("startup reconciliation halted the account")
        expected = 0 if self.phase == "open" else 1
        side = self._strategy.side
        held = ledger.get(self._strategy.symbol, {})
        if (held.get("quantity", 0.0), held.get("side", side)) != (expected, side):
            return self._stop(f"the ledger starts with {ledger}, not {expected:g} {side}")
        self.startup["venue"] = self._side_reads()

    def cycle(self) -> None:
        """Once a cycle, after its reconciliation round if one was due, whether bars came or not."""
        trader = self.trader
        assert trader is not None
        calls = self._new_calls()
        if self.done or not trader._running:
            return
        if trader._halted:
            return self._stop("the account halted")
        if self._adapter.guard.refusals:
            return self._stop(f"an order was refused: {self._adapter.guard.refusals[-1]}")
        if self._now() >= self._stop_at:
            return self._stop("the phase ran out of time")
        symbol = self._strategy.symbol
        held = symbol in trader._positions
        working = bool(trader._active_orders)
        periodic = [c for c in _reads(calls) if c["context"] == "periodic"]
        if periodic:
            history = trader._reconciliation_history
            passed = (
                not trader._halted
                and trader._reconciliation_unavailable_rounds == 0
                and bool(history)
                and history[-1] is False
            )
            record: dict[str, Any] = {
                "at": _iso(trader._last_reconciliation_at),
                "passed": passed,
                "ledger": _ledger(trader),
                "reads": periodic,
            }
            if held:
                record["venue"] = self._side_reads()
            self.rounds.append(record)
            self._log(
                f"periodic round at {record['at']}: passed={passed}, ledger={record['ledger']}, "
                f"venue={record.get('venue', {}).get('positions')}"
            )
            if not passed:
                return self._stop("a periodic reconciliation round did not pass")
        held_rounds = [r for r in self.rounds if symbol in r["ledger"]]
        if self.phase == "open":
            if held and not working and self.fill is None:
                self.fill = {"at": _iso(self._now()), "ledger": _ledger(trader)}
                self._log(f"filled: ledger {self.fill['ledger']}")
            if self.fill is not None and len(held_rounds) >= _HELD_ROUNDS["open"]:
                self.done = True
                self._log(f"{len(held_rounds)} periodic rounds passed with the lot held")
                self._stop()
        elif self._strategy.phase == "enter":
            if self._adapter.guard.placed:
                return self._stop("an order went out after the restart before the close")
            if held and len(held_rounds) >= _HELD_ROUNDS["resume"]:
                self._strategy.phase = "exit"
                self._log("no order since the restart; asking the strategy to close")
        elif not held and not working:
            self.close = {"at": _iso(self._now()), "ledger": _ledger(trader)}
            self.done = True
            self._log("closed: the ledger is flat")
            self._stop()


# -- phases ----------------------------------------------------------------------


@dataclass
class Phase:
    """One process's part of the run, and what it found."""

    name: str
    run_dir: Path
    symbol: str
    deadline: pd.Timestamp
    sdk: Any
    api_key: str
    secret_key: str
    now: Callable[[], pd.Timestamp]
    log: Recorder
    redact: cert.Redactor
    assumed_free: float | None = None
    side: str = "long"
    sleep: Callable[[float], None] | None = None
    data_source: object | None = None
    report: dict[str, Any] = field(default_factory=dict)
    interrupted: bool = False

    def __post_init__(self) -> None:
        self.calls = CallLog(self.now)
        self.alerts = CapturedAlerts()
        self.events: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.report.update(
            phase=self.name,
            side=self.side,
            started_at=_iso(self.now()),
            flat_by=_iso(self.deadline),
            problems=[],
        )

    # -- shared steps --------------------------------------------------------

    def login(self, *, target: float, budget: int = 1) -> GuardedAdapter:
        guard = OrderGuard(
            symbol=self.symbol,
            target=target,
            deadline=self.deadline,
            now=self.now,
            orders_file=self.run_dir / "orders.jsonl",
            budget=budget,
        )
        adapter = GuardedAdapter(
            self.api_key,
            self.secret_key,
            guard=guard,
            calls=self.calls,
            assumed_free=self.assumed_free,
        )
        self.redact.add(cert.account_identifiers(adapter._api))
        self.log(f"logged in: environment {adapter.execution_identity().environment}")
        return adapter

    def identify(self, adapter: GuardedAdapter) -> ContractIdentity:
        identity, problems = identify_contract(adapter, self.symbol, self.now())
        adapter.identity = identity
        self.report["contract"] = {
            "symbol": identity.symbol,
            "target_code": identity.target_code,
            "month": identity.month,
            "delivery_month": identity.delivery_month,
            "schedule_month": identity.schedule_month,
        }
        self.log(f"contract: {self.report['contract']}")
        if problems:
            raise _PhaseStopped("; ".join(problems))
        return identity

    def require_venue(self, adapter: GuardedAdapter, lots: float, *, label: str) -> None:
        """The alias at ``lots`` through both routes, no other futures position, no open order."""
        with self.calls.under(label):
            positions = adapter.venue_position()
            account = account_positions(adapter)
            open_orders = adapter.list_open_orders(self.symbol)
        self.report[label] = {"positions": positions, "account": account, "open": len(open_orders)}
        self.log(f"{label}: {positions}, account {account}, {len(open_orders)} open order(s)")
        problems = [
            f"{route} reads {size:g}, not {lots:g}"
            for route, size in positions.items()
            if size != lots
        ]
        others = [p for p in account if p["code"] != adapter.identity.target_code]  # type: ignore[union-attr]
        if others:
            problems.append(f"the account holds other futures positions: {others}")
        if lots == 0 and account:
            problems.append(f"the account is not flat: {account}")
        if open_orders:
            problems.append(f"{len(open_orders)} open order(s) on {self.symbol}")
        if problems:
            raise _PhaseStopped(f"{label}: " + "; ".join(problems))

    def trader(
        self, adapter: GuardedAdapter, strategy: OneLot, monitor: Monitor, initial_cash: float
    ) -> LiveTrader:
        def position_event(event: Any, _sequence: int) -> None:
            self.fills.append(
                {
                    "at": _iso(event.ts),
                    "event_type": event.event_type,
                    "side": event.side,
                    "fill_quantity": event.fill_quantity,
                    "price": event.price,
                    "remaining_quantity": event.remaining_quantity,
                    "commission": event.commission,
                    "tax": event.tax,
                    "reason": event.reason,
                }
            )

        def runtime_event(event: Any) -> None:
            detail = dict(event.detail or {})
            record = {
                "at": _iso(event.ts),
                "event_type": event.event_type,
                "reason": detail.get("reason"),
                "title": detail.get("title"),
            }
            self.events.append(record)
            monitor.event(record)

        trader = LiveTrader(
            strategy,
            _whole_history,
            config=build_config(self.symbol, initial_cash),
            adapter=self.data_source if self.data_source is not None else adapter,
            order_adapter=adapter,
            alerts=Alerts(self.alerts),
            on_position_event=position_event,
            on_runtime_event=runtime_event,
            on_ready=monitor.ready,
            state_store=FileStateStore(self.run_dir / "checkpoint.json"),
            runtime_revision=_runtime_revision(),
            halt_file=self.run_dir / "halt",
            clock=lambda: self.now().to_pydatetime(warn=False),
        )
        if self.sleep is not None:
            trader._sleep = self.sleep  # type: ignore[method-assign]
        reconcile = trader._maybe_reconcile_runtime

        def periodic() -> None:
            # The engine calls this once a cycle, before it fetches bars. It has
            # no hook here, and its heartbeat waits on bars arriving.
            with self.calls.under("periodic"):
                reconcile()
            monitor.cycle()

        trader._maybe_reconcile_runtime = periodic  # type: ignore[method-assign]
        monitor.trader = trader
        return trader

    def drive(self, trader: LiveTrader, monitor: Monitor) -> None:
        """Run ``trader`` until ``monitor`` stops it; a watchdog stops it at ``stop_at``."""
        seconds = max(1.0, (monitor._stop_at - self.now()).total_seconds() + 60.0)
        watchdog = threading.Timer(seconds, trader.stop)
        watchdog.daemon = True
        self.calls.context = "startup"
        watchdog.start()
        try:
            trader.run()
        finally:
            watchdog.cancel()
            self.calls.context = "after"
            # The run's own handlers only stop a trader that has stopped.
            _defer_interrupts(self)
        self.report.update(
            fees_estimated=trader._executor.fees_estimated(self.symbol),
            startup=monitor.startup,
            rounds=monitor.rounds,
            decisions=monitor._strategy.decisions,
            fills=self.fills,
            events=self.events,
            alerts=self.alerts.messages,
            placed=[
                {k: v for k, v in o.items() if k != "tag"} for o in monitor._adapter.guard.placed
            ],
        )
        if monitor.problems:
            raise _PhaseStopped("; ".join(monitor.problems))
        if not monitor.done:
            raise _PhaseStopped("the trader stopped before the phase was done")

    def stop_at(self) -> pd.Timestamp:
        return min(self.now() + _PHASE_TIMEOUT, self.deadline - _STOP_BEFORE_DEADLINE)

    # -- the phases ----------------------------------------------------------

    def open(self) -> None:
        adapter = self.login(target=self.lot)
        try:
            identity = self.identify(adapter)
            left = usage_left(adapter)
            self.report["traffic_left"] = left
            if left <= 0:
                raise _PhaseStopped("no Shioaji traffic left today")
            self.require_venue(adapter, 0.0, label="baseline")
            with self.calls.under("account"):
                facts = margin_facts(adapter)
            self.report["margin_before"] = facts
            self.log(
                f"margin: {facts['default_account']}, same through futopt_account: {facts['same_answer']}"
            )
            free = facts["default_account"].get("available_margin", 0.0)
            if free <= 0 and self.assumed_free is None:
                self.report["margin_limitation"] = (
                    "the simulation account reports no available margin, so LiveTrader "
                    "drops the entry before it is sent"
                )
                raise _PhaseStopped(self.report["margin_limitation"])
            equity = facts["default_account"].get("equity", 0.0)
            initial_cash = round(equity, 2) if equity > 0 else _DEFAULT_INITIAL_CASH
            plan = {
                "symbol": self.symbol,
                "month": identity.month,
                "target_code": identity.target_code,
                "initial_cash": initial_cash,
                "assumed_free": self.assumed_free,
                "side": self.side,
            }
            (self.run_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            self.report["initial_cash"] = initial_cash
            strategy = OneLot(self.symbol, self.side)
            monitor = Monitor(
                "open",
                strategy=strategy,
                adapter=adapter,
                now=self.now,
                stop_at=self.stop_at(),
                log=self.log,
            )
            self.drive(self.trader(adapter, strategy, monitor, initial_cash), monitor)
            self.report["entry_tag"] = (
                adapter.guard.placed[0]["tag"] if adapter.guard.placed else None
            )
            self.require_venue_lot(adapter, label="after_open")
            with self.calls.under("account"):
                self.report["margin_after_fill"] = margin_facts(adapter)
        finally:
            adapter.close()

    @property
    def lot(self) -> float:
        """The run's position, signed: one lot long or short."""
        return _LOT if self.side == "long" else -_LOT

    def require_venue_lot(self, adapter: GuardedAdapter, *, label: str) -> None:
        with self.calls.under(label):
            positions = adapter.venue_position()
            account = account_positions(adapter)
        self.report[label] = {"positions": positions, "account": account}
        self.log(f"{label}: {positions}, account {account}")
        if any(size != self.lot for size in positions.values()):
            raise _PhaseStopped(f"{label}: the venue reads {positions}, not {self.lot:g}")

    def resume(self) -> None:
        plan = json.loads((self.run_dir / "plan.json").read_text(encoding="utf-8"))
        adapter = self.login(target=0.0)
        logged_out = False
        try:
            identity = self.identify(adapter)
            if identity.target_code != plan["target_code"]:
                raise _PhaseStopped(f"the alias moved to {identity.target_code} since the open")
            self.require_venue_lot(adapter, label="before_restart")
            with self.calls.under("before_restart"):
                trades_before = self._our_trades(adapter)
            strategy = OneLot(self.symbol, self.side)
            monitor = Monitor(
                "resume",
                strategy=strategy,
                adapter=adapter,
                now=self.now,
                stop_at=self.stop_at(),
                log=self.log,
            )
            self.drive(self.trader(adapter, strategy, monitor, plan["initial_cash"]), monitor)
            self.require_venue(adapter, 0.0, label="after_close")
            with self.calls.under("after_close"):
                trades_after = self._our_trades(adapter)
                self.report["margin_after_close"] = margin_facts(adapter)
            self.report["trades"] = self._trade_counts(plan, trades_before, trades_after)
            self.log(f"trades on the alias: {self.report['trades']}")
            adapter.close()
            logged_out = True
            self.report["after_logout"] = probe_after_logout(adapter, identity, self.redact)
            self.log(f"after logout: {self.report['after_logout']}")
        finally:
            if not logged_out:
                adapter.close()

    @staticmethod
    def _our_trades(adapter: GuardedAdapter) -> list[str]:
        """The custom field of every trade the day holds on the alias's contract."""
        return [
            str(getattr(trade.order, "custom_field", "") or "")
            for trade in adapter._trades(adapter.guard.symbol)
        ]

    def _trade_counts(
        self, plan: Mapping[str, Any], before: list[str], after: list[str]
    ) -> dict[str, Any]:
        entry = self._entry_tag()
        counts = {
            "before_restart": len(before),
            "after_close": len(after),
            "entry_tag_seen": after.count(entry) if entry else None,
        }
        problems = []
        if len(after) - len(before) != 1:
            problems.append(
                f"{len(after) - len(before)} trades since the restart, not the close alone"
            )
        if entry and after.count(entry) != 1:
            problems.append(f"the entry's tag appears {after.count(entry)} times")
        if problems:
            self.report["problems"].extend(problems)
        return counts

    def _entry_tag(self) -> str | None:
        path = self.run_dir / "open.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8")).get("entry_tag")

    def flatten(self) -> None:
        """Trade the alias back to flat by at most one lot, judged from the venue."""
        adapter = self.login(target=0.0)
        try:
            self.identify(adapter)
            with self.calls.under("flatten"):
                self._cancel_ours(adapter)
                positions = adapter.venue_position()
            self.report["found"] = positions
            if positions["alias"] != positions["dated"]:
                raise _PhaseStopped(f"the routes disagree: {positions}; nothing traded")
            held = positions["dated"]
            if held == 0:
                self.report["flat"] = True
                self.log("already flat")
                return
            if not self._run_orders():
                raise _PhaseStopped(f"{held:g} lots held, none sent by this run; nothing traded")
            if abs(held) != _LOT:
                raise _PhaseStopped(f"{held:g} lots held; nothing traded, act by hand")
            request = OrderRequest(
                client_order_id=f"{_STRATEGY_NAME}-{self.now():%Y%m%dT%H%M%S}-flatten",
                symbol=self.symbol,
                venue_symbol=self.symbol,
                side="sell" if held > 0 else "buy",
                quantity=_LOT,
                order_type="market",
                submitted_at=self.now().to_pydatetime(warn=False),
                security_type="FUT",
                continuous_alias=True,
                time_in_force="ioc",
                position_effect="close",
            )
            with self.calls.under("flatten"):
                raw = adapter.place_order(adapter.prepare_order(request.to_signal()))
                report = self._settled(adapter, request, raw)
                after = adapter.venue_position()
            self.report["traded_back"] = {
                "status": report.status,
                "filled": report.filled_quantity,
                "commission_estimated": report.commission,
                "tax_estimated": report.tax,
            }
            self.report["found_after"] = after
            self.report["flat"] = all(size == 0 for size in after.values())
            self.log(f"traded back: {report.status}; venue now {after}")
            if not self.report["flat"]:
                raise _PhaseStopped(f"still not flat: {after}")
        finally:
            adapter.close()

    def _run_orders(self) -> list[dict[str, Any]]:
        """Every order this run sent, from every process."""
        path = self.run_dir / "orders.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def _cancel_ours(self, adapter: GuardedAdapter) -> None:
        tags = {order["tag"] for order in self._run_orders()}
        for order in adapter.list_open_orders(self.symbol):
            if order.get("clientOrderId") in tags:
                adapter.cancel_order(str(order["id"]), self.symbol)
                self.report.setdefault("cancelled", 0)
                self.report["cancelled"] += 1

    def _settled(self, adapter: GuardedAdapter, request: OrderRequest, raw: dict) -> Any:
        tag = adapter.broker_client_order_id(request.client_order_id)
        fees = cost_model(self.symbol)

        def read(answer: dict) -> Any:
            return LiveExecutor.normalize_report(
                request, answer, broker_client_order_id=tag, estimate_fees=fees
            )

        report = read(raw)
        deadline = self.now() + _ANSWER_TIMEOUT
        while report.status not in _FINAL and self.now() < deadline:
            (self.sleep or _real_sleep)(1.0)
            raw = adapter.get_order(report.order_id, self.symbol)
            report = read(raw)
        return report

    # -- running -------------------------------------------------------------

    def run(self) -> int:
        """Run the phase, trade back to flat if it stopped holding, write its report."""
        status = "pass"
        with cert.simulation_only(self.sdk):
            try:
                getattr(self, self.name)()
            except _PhaseStopped as exc:
                status = "fail"
                self.report["problems"].append(str(exc))
            except KeyboardInterrupt:
                status, self.interrupted = "interrupted", True
                self.report["problems"].append("interrupted")
            except Exception as exc:
                status = "fail"
                self.report["problems"].append(_error(exc))
            if self.report["problems"] and status == "pass":
                status = "fail"
            self.log(f"phase {status}: {self.report['problems']}")
            if status != "pass" and self.name in _ORDER_PHASES:
                self.report["flatten"] = self._flatten_after_failure()
        self.report.update(status=status, finished_at=_iso(self.now()), calls=self.calls.entries)
        self.report["closed_out"] = self._closed_out(status)
        self.write()
        return 0 if status == "pass" else 1

    def _flatten_after_failure(self) -> dict[str, Any]:
        _defer_interrupts(self)
        if not self._run_orders():
            self.log("this run sent no order: nothing to trade back")
            return {"flat": True, "skipped": "this run sent no order"}
        cleanup = Phase(
            "flatten",
            run_dir=self.run_dir,
            symbol=self.symbol,
            deadline=self.deadline,
            side=self.side,
            sdk=self.sdk,
            api_key=self.api_key,
            secret_key=self.secret_key,
            now=self.now,
            log=self.log,
            redact=self.redact,
            sleep=self.sleep,
        )
        try:
            cleanup.flatten()
        except Exception as exc:
            cleanup.report["problems"].append(_error(exc))
        return {
            k: cleanup.report.get(k)
            for k in ("found", "traded_back", "found_after", "flat", "problems")
        }

    def _closed_out(self, status: str) -> bool | None:
        """Whether the account holds nothing this run opened; None when unknown."""
        if self.name == "open" and status == "pass":
            return False  # the lot is held for the restart on purpose
        if self.name == "flatten":
            return self.report.get("flat")
        if status == "pass":
            return True
        return (self.report.get("flatten") or {}).get("flat")

    def write(self) -> None:
        raw = json.loads(json.dumps(self.report, default=str))
        path = self.run_dir / f"{self.name}.json"
        path.write_text(
            json.dumps(self.redact(raw), indent=2, ensure_ascii=False), encoding="utf-8"
        )


def probe_after_logout(
    adapter: ShioajiAdapter, identity: ContractIdentity, redact: cert.Redactor
) -> dict[str, Any]:
    """What contract lookups and a position read do on a logged-out session."""

    def contract(found: object) -> Any:
        if found is None:
            return None
        return {
            "code": str(getattr(found, "code", "")),
            "target_code": str(getattr(found, "target_code", "") or ""),
        }

    probes: dict[str, Callable[[], Any]] = {
        f"contracts.get({identity.symbol})": lambda: contract(
            adapter._api.contracts.get(identity.symbol)
        ),
        f"contracts.get({identity.target_code})": lambda: contract(
            adapter._api.contracts.get(identity.target_code)
        ),
        f"_resolve_contract({identity.symbol})": lambda: contract(
            adapter._resolve_contract(identity.symbol)
        ),
        f"get_position({identity.symbol})": lambda: ShioajiAdapter.get_position(
            adapter, identity.request("alias")
        )["size"],
    }
    return {name: redact(_attempt(probe)) for name, probe in probes.items()}


def _attempt(call: Callable[[], Any]) -> dict[str, Any]:
    """``call()``'s answer or error, giving up after ``_PROBE_TIMEOUT_SECONDS``."""
    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["returned"] = call()
        except Exception as exc:
            outcome.update(
                raised=type(exc).__name__,
                module=type(exc).__module__,
                message=str(exc),
                read_as_unavailable=isinstance(exc, BrokerUnavailableError),
                plain_value_error=type(exc) is ValueError,
            )

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(_PROBE_TIMEOUT_SECONDS)
    if worker.is_alive():
        return {"no_answer_within_seconds": _PROBE_TIMEOUT_SECONDS}
    return outcome


def _defer_interrupts(phase: Phase) -> None:
    """From here an interrupt is noted, not raised, so a trade-back is not cut short."""

    def note(_signum: int, _frame: object) -> None:
        phase.interrupted = True

    with suppress(ValueError):  # not the main thread
        signal.signal(signal.SIGINT, note)
        signal.signal(signal.SIGTERM, note)


def _real_sleep(seconds: float) -> None:
    threading.Event().wait(seconds)


def _librae_version() -> str:
    try:
        return metadata.version("librae")
    except metadata.PackageNotFoundError:
        return "unknown"


def _sdk_version() -> str:
    try:
        return metadata.version("shioaji")
    except metadata.PackageNotFoundError:
        return "not installed"


# -- the summary ---------------------------------------------------------------


def _load(run_dir: Path, name: str) -> dict[str, Any]:
    path = run_dir / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _sizes(positions: Mapping[str, Any] | None) -> str:
    if not positions:
        return "not read"
    return ", ".join(f"{route} {size:g}" for route, size in positions.items())


def _margin_line(facts: Mapping[str, Any] | None) -> str:
    if not facts:
        return "not read"
    default = facts.get("default_account", {})
    return (
        f"equity {default.get('equity', 'n/a')}, available margin "
        f"{default.get('available_margin', 'n/a')} (status {default.get('status')}); "
        f"same through futopt_account: {facts.get('same_answer')}"
    )


def _nonzero(facts: Mapping[str, Any] | None) -> str:
    if not facts:
        return "not read"
    both = facts.get("equity_nonzero") and facts.get("available_margin_nonzero")
    return "observed" if both else "not observed (simulator limitation)"


def evidenced(run_dir: Path) -> bool:
    opened, resumed = _load(run_dir, "open"), _load(run_dir, "resume")
    return opened.get("status") == "pass" and resumed.get("status") == "pass"


def render_summary(run_dir: Path) -> str:
    """The run as a Markdown comment: facts only, no key, account identifier or order id."""
    pre, opened, resumed = (_load(run_dir, n) for n in ("preflight", "open", "resume"))
    flattened = _load(run_dir, "flatten")
    contract = opened.get("contract") or resumed.get("contract") or {}
    lines = [
        "## LiveTrader futures reconciliation on the Shioaji simulation account",
        "",
        f"Shioaji SDK {pre.get('sdk_version')}, librae {pre.get('librae_version')}, "
        f"`simulation=True`, `mode=live` with a file checkpoint, one lot "
        f"**{opened.get('side', pre.get('side'))}** of "
        f"`{contract.get('symbol', pre.get('symbol'))}` -> `{contract.get('target_code')}` "
        f"(venue delivery month {contract.get('delivery_month')}; librae's near month "
        f"{contract.get('month')}, roll schedule {contract.get('schedule_month')}). "
        f"Run {opened.get('started_at')} to {(resumed or opened).get('finished_at')}, "
        f"flat by {pre.get('flat_by')} (session close {pre.get('session_close')}).",
        "",
        f"**Position reconciliation: {'evidenced' if evidenced(run_dir) else 'not evidenced'}** "
        f"(open {opened.get('status', 'not run')}, restart and close "
        f"{resumed.get('status', 'not run')}). **Non-zero equity and available margin: "
        f"{_nonzero(opened.get('margin_before'))}.**",
        "",
        "**Position reconciliation**",
    ]
    startup = opened.get("startup") or {}
    if startup:
        lines.append(
            f"- First start, empty checkpoint: halted={startup.get('halted')}; reads "
            + _route_summary(startup.get("reads", []))
        )
    for fill in opened.get("fills", []) + resumed.get("fills", []):
        lines.append(
            f"- Fill {fill['at']}: {fill['event_type']} {fill['side']} "
            f"{fill['fill_quantity']:g} at {fill['price']}, commission {fill['commission']:.2f} "
            f"and tax {fill['tax']:.2f} TWD estimated, remaining {fill['remaining_quantity']:g}"
        )
    estimated = [r.get("fees_estimated") for r in (opened, resumed) if "fees_estimated" in r]
    if estimated:
        lines.append(
            "- Fees: Shioaji fill reports carry none; LiveTrader booked commission and tax "
            f"estimated from the cost model (fees_estimated={all(estimated)})."
        )
    for name, report in (("open", opened), ("resume", resumed)):
        for index, round_ in enumerate(report.get("rounds", []), 1):
            venue = round_.get("venue") or {}
            lines.append(
                f"- Periodic round {name} #{index} {round_['at']}: passed={round_['passed']}, "
                f"ledger {_ledger_line(round_['ledger'])}; engine reads "
                f"{_route_summary(round_['reads'])}"
                + (
                    f"; side reads {_sizes(venue.get('positions'))}; venue lists "
                    f"{[p['code'] for p in venue.get('account', [])]}"
                    if venue
                    else ""
                )
            )
    restart = resumed.get("startup") or {}
    if restart:
        lines.append(
            f"- Restart in a new process on the same checkpoint: halted="
            f"{restart.get('halted')}, ledger {_ledger_line(restart.get('ledger', {}))}; reads "
            + _route_summary(restart.get("reads", []))
        )
    if resumed.get("trades"):
        trades = resumed["trades"]
        lines.append(
            f"- No duplicate order: {trades['before_restart']} trades on the contract before "
            f"the restart, {trades['after_close']} after the close; the entry's tag appears "
            f"{trades['entry_tag_seen']} time(s)."
        )
    if resumed.get("after_close"):
        lines.append(f"- After the close: {_sizes(resumed['after_close'].get('positions'))}.")
    lines += [
        "",
        "**Margin reconciliation**",
        f"- Before the entry: {_margin_line(opened.get('margin_before'))}.",
        f"- After the fill: {_margin_line(opened.get('margin_after_fill'))}.",
        f"- After the close: {_margin_line(resumed.get('margin_after_close'))}.",
    ]
    balances = [
        call
        for report in (opened, resumed)
        for round_ in [report.get("startup") or {}, *report.get("rounds", [])]
        for call in round_.get("reads", [])
        if call["call"] == "get_balance"
    ]
    if balances:
        assumed = any("free_assumed" in call for call in balances)
        lines.append(
            f"- Engine balance reads (startup and periodic): {len(balances)}, totals "
            f"{sorted({call.get('total') for call in balances if 'total' in call})}"
            + ("; free balance answered by --assume-free-margin" if assumed else "")
        )
    drift = [m for r in (opened, resumed) for m in r.get("alerts", []) if "cash" in m.lower()]
    lines.append(f"- Cash drift alerts: {len(drift)}" + (f" ({drift[0][:200]})" if drift else ""))
    if opened.get("margin_limitation"):
        lines.append(f"- Simulator limitation: {opened['margin_limitation']}.")
    probes = resumed.get("after_logout") or {}
    if probes:
        lines += ["", "**After logout** (a lost network session was not produced)"]
        lines += [f"- `{name}`: {_probe_line(outcome)}" for name, outcome in probes.items()]
    problems = [
        f"{name}: {problem}"
        for name, report in (("open", opened), ("resume", resumed), ("flatten", flattened))
        for problem in report.get("problems", [])
    ]
    if problems:
        lines += ["", "**Problems**", *[f"- {p}" for p in problems]]
    lines += ["", "No credentials, account identifiers or order ids are included above."]
    return "\n".join(lines) + "\n"


def _route_summary(reads: Sequence[Mapping[str, Any]]) -> str:
    parts = []
    for read in reads:
        if read["call"] == "get_position":
            request = read["request"]
            route = request["venue_symbol"] + (" (alias)" if request["continuous_alias"] else "")
            parts.append(f"{route} -> {read.get('size', read.get('raised'))}")
        elif read["call"] == "list_open_orders":
            parts.append(f"open orders -> {read.get('open', read.get('raised'))}")
        elif read["call"] == "get_balance":
            parts.append(f"balance total {read.get('total', read.get('raised'))}")
    return "; ".join(parts) or "none"


def _ledger_line(ledger: Mapping[str, Any]) -> str:
    return (
        ", ".join(
            f"{s} {p['side']} {p['quantity']:g} @ {p['entry_price']}" for s, p in ledger.items()
        )
        or "flat"
    )


def _probe_line(outcome: Mapping[str, Any]) -> str:
    if "returned" in outcome:
        return f"returned {outcome['returned']}"
    if "raised" in outcome:
        return (
            f"raised {outcome['module']}.{outcome['raised']}: {outcome['message']} "
            f"(read as unavailable: {outcome['read_as_unavailable']}, plain ValueError: "
            f"{outcome['plain_value_error']})"
        )
    return f"no answer within {outcome.get('no_answer_within_seconds')} s"


# -- entry points ----------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--credentials",
        type=Path,
        required=True,
        help="env file holding only the simulation key (read here, never printed)",
    )
    parser.add_argument("--symbol", default="MXFR1", help="R1 alias to trade (default MXFR1)")
    parser.add_argument(
        "--side", choices=("long", "short"), default="long", help="the lot's side (default long)"
    )
    parser.add_argument(
        "--deadline",
        required=True,
        help="HH:MM Taipei time, in the current TAIFEX session, the account must be flat by",
    )
    parser.add_argument("--out", type=Path, help="run directory (default under logs/)")
    parser.add_argument(
        "--assume-free-margin",
        type=float,
        help="TWD to answer LiveTrader's entry funding check with while the venue reports none",
    )
    parser.add_argument(
        "--preflight", action="store_true", help="check inputs and the time window; no login"
    )
    parser.add_argument(
        "--phase", choices=("open", "resume", "flatten"), help="run one phase in this process"
    )
    return parser


def preflight(
    args: argparse.Namespace, *, environ: Mapping[str, str], now: pd.Timestamp
) -> tuple[dict[str, Any], dict[str, str]]:
    """Everything checked before a login; the key file's values stay in memory only."""
    problems: list[str] = []
    values: dict[str, str] = {}
    try:
        values = read_env_file(args.credentials)
    except (OSError, ValueError) as exc:
        problems.append(f"credentials: {exc}")
    else:
        problems += credential_problems(values, environ)
    flat_by: pd.Timestamp | None = None
    try:
        deadline: pd.Timestamp | None = deadline_at(args.deadline, now)
    except ValueError as exc:
        deadline = None
        problems.append(str(exc))
    month = near_month(now)
    if not args.symbol.endswith("R1"):
        problems.append(f"{args.symbol} is not an R1 alias")
    if deadline is not None:
        flat_by, late = window(now, deadline, _RUN_BUDGET)
        problems += late
    if args.assume_free_margin is not None and not args.assume_free_margin > 0:
        problems.append("--assume-free-margin must be positive")
    facts = {
        "symbol": args.symbol,
        "checked_at": _iso(now),
        "side": args.side,
        "deadline": _iso(deadline),
        "session_close": _iso(cert.segment_close(now, TAIFEX_INDEX_CALENDAR)),
        "flat_by": _iso(flat_by),
        "sdk_version": _sdk_version(),
        "librae_version": _librae_version(),
        "near_month": month,
        "expected_target_code": dated_code(args.symbol, month),
        "schedule_month": taifex_rolled_month(session_label(now, TAIFEX_INDEX_CALENDAR))
        if cert.segment_close(now, TAIFEX_INDEX_CALENDAR) is not None
        else None,
        "assume_free_margin": args.assume_free_margin,
        "problems": problems,
    }
    return facts, values


def run_phase(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] = os.environ,
    sdk: Any = None,
    now: Callable[[], pd.Timestamp] = lambda: pd.Timestamp.now(tz=UTC),
    sleep: Callable[[float], None] | None = None,
    data_source: object | None = None,
    echo: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
) -> int:
    """Run ``args.phase`` in this process."""
    run_dir: Path = args.out
    values = read_env_file(args.credentials)
    redact = cert.Redactor(
        (values.get("SHIOAJI_API_KEY", ""), values.get("SHIOAJI_SECRET_KEY", ""))
    )
    log = Recorder(run_dir / "steps.log", args.phase, redact, now, echo)
    problems = credential_problems(values, environ)
    if problems:
        for problem in problems:
            log(f"refused: {problem}")
        return 2
    plan_path = run_dir / "plan.json"
    assumed, side = args.assume_free_margin, args.side
    if args.phase == "resume" and plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        assumed, side = plan.get("assumed_free"), plan.get("side", side)
    phase = Phase(
        args.phase,
        run_dir=run_dir,
        symbol=args.symbol,
        deadline=deadline_at(args.deadline, now()),
        sdk=sdk if sdk is not None else _require_shioaji(),
        api_key=values["SHIOAJI_API_KEY"],
        secret_key=values["SHIOAJI_SECRET_KEY"],
        now=now,
        log=log,
        redact=redact,
        assumed_free=assumed,
        side=side,
        sleep=sleep,
        data_source=data_source,
    )
    _configure_logging(run_dir / f"{args.phase}.log", redact)
    return phase.run()


def _configure_logging(path: Path, redact: cert.Redactor) -> None:
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(redact))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


Launcher = Callable[[str, argparse.Namespace], int]


def _launch(phase: str, args: argparse.Namespace) -> int:
    """Run ``phase`` in a new Python process and wait for it, through interrupts."""
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--phase",
        phase,
        "--credentials",
        str(args.credentials),
        "--symbol",
        args.symbol,
        "--side",
        args.side,
        "--deadline",
        args.deadline,
        "--out",
        str(args.out),
    ]
    if args.assume_free_margin is not None:
        command += ["--assume-free-margin", str(args.assume_free_margin)]
    process = subprocess.Popen(command, cwd=args.out)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            # The phase got the same interrupt and trades back before it exits.
            args.interrupted = True


def orchestrate(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] = os.environ,
    now: Callable[[], pd.Timestamp] = lambda: pd.Timestamp.now(tz=UTC),
    launch: Launcher = _launch,
    echo: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
) -> int:
    """Preflight, then each phase in its own process, then the summary."""
    args.credentials = args.credentials.resolve()
    if args.out is None:
        name = f"{now():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        args.out = (Path("logs/shioaji-reconciliation") / name).resolve()
        args.out.mkdir(parents=True)
    else:
        args.out = args.out.resolve()
        if args.out.exists() and any(args.out.iterdir()):
            echo(f"refused: {args.out} is not empty; each run needs its own directory")
            return 2
        args.out.mkdir(parents=True, exist_ok=True)
    args.interrupted = False
    facts, values = preflight(args, environ=environ, now=now())
    redact = cert.Redactor(
        (values.get("SHIOAJI_API_KEY", ""), values.get("SHIOAJI_SECRET_KEY", ""))
    )
    log = Recorder(args.out / "steps.log", "preflight", redact, now, echo)
    (args.out / "preflight.json").write_text(json.dumps(facts, indent=2), encoding="utf-8")
    log(f"preflight: {json.dumps({k: v for k, v in facts.items() if k != 'problems'})}")
    if facts["problems"]:
        for problem in facts["problems"]:
            log(f"refused: {problem}")
        return 2
    if args.preflight:
        log("preflight passed; no login made")
        return 0
    # Every phase keeps the instant resolved here, across midnight too.
    args.deadline = facts["flat_by"]
    for phase in _ORDER_PHASES:
        log(f"starting {phase}")
        status = launch(phase, args)
        log(f"{phase} exited {status}")
        if status != 0 or args.interrupted:
            break
    reports = [_load(args.out, phase) for phase in _ORDER_PHASES]
    last = next((r for r in reversed(reports) if r), {})
    if (args.out / "orders.jsonl").exists() and last.get("closed_out") is not True:
        log("the last phase did not confirm the account flat: running flatten")
        launch("flatten", args)
    summary = render_summary(args.out)
    (args.out / "summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    return 0 if evidenced(args.out) else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.phase is not None:
        if args.out is None:
            raise SystemExit("--phase needs --out")
        args.out.mkdir(parents=True, exist_ok=True)
        signal.signal(signal.SIGTERM, cert._interrupt)
        return run_phase(args)
    return orchestrate(args)


if __name__ == "__main__":
    sys.exit(main())
