"""Order gateway for simulation and live execution.

Simulation never calls a broker. Live mode submits explicit order requests
and normalizes broker responses into a small execution-report contract.
Portfolio state is updated by ``LiveTrader`` only from confirmed fills.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from math import isfinite
from numbers import Real
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict

from librae.config.symbols import canonicalize_price_to_increment
from librae.core import EPSILON
from librae.core.cost_model import CostModel
from librae.core.executor import REASON_ROLL
from librae.core.strategy import PositionEventType, TimeInForce
from librae.core.utils import validate_contract_month
from librae.live.interfaces import BrokerSessionLostError

if TYPE_CHECKING:
    from librae.config.symbols import SymbolInfo
    from librae.core.executor import PositionEvent

    from .execution_identity import ExecutionIdentity

logger = logging.getLogger(__name__)

OrderSide = Literal["buy", "sell"]
OrderType = Literal["market", "limit"]
PositionEffect = PositionEventType
OrderStatus = Literal[
    "submitted",
    "accepted",
    "partial",
    "cancel_pending",
    "filled",
    "cancelled",
    "rejected",
]
REQUIRED_ORDER_ADAPTER_METHODS = (
    "prepare_order",
    "place_order",
    "find_order",
    "get_order",
    "list_open_orders",
    "cancel_order",
    "get_position",
)

# Tightest client_order_id length among librae's live brokers (Binance's
# newClientOrderId): the readable strategy-symbol-event-timestamp-sequence
# id alone already exceeds this for common 6-7 char symbols, regardless of
# strategy_name — see _build_client_order_id.
_MAX_CLIENT_ORDER_ID_LENGTH = 36


def _build_client_order_id(
    strategy_name: str, symbol: str, event_type: str, ts: datetime, sequence: int
) -> str:
    """Build a broker-safe, unique client order id.

    Prefers the readable ``strategy-symbol-event-timestamp-sequence`` form;
    falls back to a shortened id with a content hash suffix when the
    readable form would exceed the tightest broker limit.
    """
    readable = f"{strategy_name}-{symbol}-{event_type}-{ts:%Y%m%dT%H%M%S%f}-{sequence}"
    if len(readable) <= _MAX_CLIENT_ORDER_ID_LENGTH:
        return readable
    digest = hashlib.sha256(readable.encode()).hexdigest()[:10]
    return f"{symbol}-{event_type[:1]}{sequence}-{digest}"[:_MAX_CLIENT_ORDER_ID_LENGTH]


def _reports_no_fees(adapter: object) -> bool:
    """Whether ``adapter`` declares ``fill_reports_carry_fees = False``.

    Read from its class, as ``broker_client_order_id`` is, so a test double's
    auto-attribute does not declare it.
    """
    return getattr(type(adapter), "fill_reports_carry_fees", True) is False


class OrderSignal(TypedDict):
    """Canonical mapping passed from Librae to an order adapter."""

    symbol: str
    canonical_symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    client_order_id: str
    position_effect: PositionEffect
    continuous_alias: bool
    reason: NotRequired[str]
    price: NotRequired[float]
    reference_price: NotRequired[float]
    price_increment: NotRequired[float | None]
    security_type: NotRequired[str]
    exchange: NotRequired[str]
    currency: NotRequired[str]
    contract_month: NotRequired[str]
    group_id: NotRequired[str]
    time_in_force: TimeInForce


class BrokerOrderReport(TypedDict, total=False):
    """Cumulative broker order facts accepted by ``LiveExecutor``.

    ``id``/``order_id`` and the snake/camel-case aliases reflect common SDK
    response shapes. Broker-provided identity fields must remain present so
    ``LiveExecutor`` can validate them before canonicalizing the report. A
    filled quantity requires average price, commission, and execution time,
    except that an adapter declaring ``fill_reports_carry_fees = False``
    reports neither commission nor tax (see ``OrderAdapter``).
    """

    id: str
    order_id: str
    clientOrderId: str
    client_order_id: str
    symbol: str
    side: str
    status: object
    amount: float
    requested_quantity: float
    filled: float
    filled_quantity: float
    average: float
    average_price: float
    commission: float
    tax: float
    executed_at: datetime


class BrokerPosition(TypedDict):
    """Canonical current-position snapshot returned by an order adapter."""

    symbol: str
    size: float
    avg_price: float
    unrealized_pnl: float


class BrokerBalance(TypedDict):
    """Canonical cash-currency balance returned by a balance reader."""

    free: float
    used: float
    total: float


@dataclass(frozen=True)
class OrderRequest:
    """One causal broker order created after a completed-bar decision."""

    client_order_id: str
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    submitted_at: datetime
    reason: str = ""
    limit_price: float | None = None
    venue_symbol: str | None = None
    position_effect: PositionEffect = "open"
    security_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    continuous_alias: bool = False
    contract_month: str | None = None
    group_id: str | None = None
    time_in_force: TimeInForce | None = None
    # The completed-bar price the decision was sized against. Stored with the
    # order so the fill's implementation shortfall stays measurable across
    # restarts; set by ``LiveExecutor.prepare_order``.
    reference_price: float | None = None

    def __post_init__(self) -> None:
        if not self.client_order_id or not self.symbol:
            raise ValueError("client_order_id and symbol must be non-empty")
        if self.side not in ("buy", "sell"):
            raise ValueError(f"invalid order side: {self.side!r}")
        if self.order_type not in ("market", "limit"):
            raise ValueError(f"invalid order type: {self.order_type!r}")
        if self.position_effect not in ("open", "add", "reduce", "close"):
            raise ValueError(f"invalid position effect: {self.position_effect!r}")
        if self.venue_symbol is not None and not self.venue_symbol:
            raise ValueError("venue_symbol must be non-empty when supplied")
        if not isinstance(self.continuous_alias, bool):
            raise TypeError("continuous_alias must be a bool")
        validate_contract_month(self.contract_month)
        if self.continuous_alias and self.contract_month is not None:
            raise ValueError("continuous_alias and contract_month are mutually exclusive")
        if self.security_type == "FUT" and not (
            self.continuous_alias or self.contract_month is not None
        ):
            raise ValueError("FUT order requires continuous_alias=True or contract_month='YYYYMM'")
        if not isfinite(self.quantity) or self.quantity <= 0:
            raise ValueError("order quantity must be positive and finite")
        if self.submitted_at.tzinfo is None:
            raise ValueError("submitted_at must be timezone-aware")
        if self.order_type == "limit":
            if self.limit_price is None or not isfinite(self.limit_price) or self.limit_price <= 0:
                raise ValueError("limit orders require a positive finite limit_price")
        elif self.limit_price is not None:
            raise ValueError("market orders cannot have a limit_price")
        if self.reference_price is not None and (
            not isfinite(self.reference_price) or self.reference_price <= 0
        ):
            raise ValueError("reference_price must be positive and finite when supplied")
        if self.time_in_force is None:
            # A resting market order is nonsensical everywhere; a limit order
            # rests for the placing bar's duration by default, matching
            # OrderIntent.limit_price's "valid for one eligible bar" contract.
            object.__setattr__(
                self, "time_in_force", "ioc" if self.order_type == "market" else "day"
            )
        elif self.time_in_force not in ("day", "gtc", "ioc", "fok"):
            raise ValueError(f"invalid time_in_force: {self.time_in_force!r}")

    def to_signal(self) -> OrderSignal:
        signal: OrderSignal = {
            "symbol": self.venue_symbol or self.symbol,
            "canonical_symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "order_type": self.order_type,
            "client_order_id": self.client_order_id,
            "position_effect": self.position_effect,
            "time_in_force": self.time_in_force,
        }
        for key in ("security_type", "exchange", "currency", "contract_month", "group_id"):
            value = getattr(self, key)
            if value is not None:
                signal[key] = value
        signal["continuous_alias"] = self.continuous_alias
        if self.limit_price is not None:
            signal["price"] = self.limit_price
        return signal


@dataclass(frozen=True)
class PositionRequest:
    """Broker-neutral identity for one configured instrument position.

    The engine always supplies the same canonical fields. Each adapter uses
    only the venue-routing fields it actually needs; broker-specific contract
    resolution remains inside that adapter.
    """

    symbol: str
    venue_symbol: str
    currency: str
    multiplier: float
    security_type: str | None = None
    exchange: str | None = None
    continuous_alias: bool = False
    contract_month: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise ValueError("position symbol must be non-empty")
        if not isinstance(self.venue_symbol, str) or not self.venue_symbol:
            raise ValueError("position venue_symbol must be non-empty")
        if not isinstance(self.currency, str) or not self.currency:
            raise ValueError("position currency must be non-empty")
        if (
            isinstance(self.multiplier, bool)
            or not isinstance(self.multiplier, Real)
            or not isfinite(self.multiplier)
            or self.multiplier <= 0
        ):
            raise ValueError("position multiplier must be positive and finite")
        if self.security_type is not None and (
            not isinstance(self.security_type, str) or not self.security_type
        ):
            raise ValueError("position security_type must be non-empty when supplied")
        if self.exchange is not None and (not isinstance(self.exchange, str) or not self.exchange):
            raise ValueError("position exchange must be non-empty when supplied")
        if not isinstance(self.continuous_alias, bool):
            raise TypeError("position continuous_alias must be a bool")
        validate_contract_month(self.contract_month)
        if self.continuous_alias and self.contract_month is not None:
            raise ValueError("position continuous_alias and contract_month are mutually exclusive")
        if self.security_type == "FUT" and not (
            self.continuous_alias or self.contract_month is not None
        ):
            raise ValueError(
                "FUT position requires continuous_alias=True or contract_month='YYYYMM'"
            )


@dataclass(frozen=True)
class ExecutionReport:
    """Canonical broker order/execution state.

    Costs are denominated in the portfolio cash currency; commission may be
    negative for a broker rebate. There is no slippage cost: the average
    price already embeds it, and charging it again would count it twice. A
    report that carries a fill, whatever its status (a part-filled order can
    be ``cancel_pending``, cancelled or rejected), must carry broker-confirmed
    quantity, average price, and execution timestamp.
    ``rejection_reason`` and ``account_fault`` carry an
    ``OrderRejectedError`` raised at placement.
    """

    order_id: str
    client_order_id: str
    symbol: str
    side: OrderSide
    status: OrderStatus
    requested_quantity: float
    filled_quantity: float
    average_price: float | None
    commission: float
    tax: float
    executed_at: datetime | None
    rejection_reason: str = ""
    account_fault: bool = False

    @property
    def has_fill(self) -> bool:
        return self.filled_quantity > EPSILON


class OrderAdapter(Protocol):
    """Required live order lifecycle and position-reconciliation gateway.

    A read the venue left unanswered raises ``BrokerUnavailableError``, as
    that error describes. A read or ``prepare_order`` on a session the
    adapter knows only a new login restores may raise
    ``BrokerSessionLostError``, which ends the run for one. Every other
    failure keeps its own type.

    An adapter whose venue cannot carry Librae's full client order id may
    additionally declare ``broker_client_order_id(client_order_id) -> str``.
    ``LiveExecutor`` then expects that compact form in every broker report
    instead of the canonical id.

    An adapter that owns a venue price grid not expressible as one fixed
    ``SymbolInfo.price_increment`` may additionally declare
    ``normalize_limit_price(signal) -> float``. ``LiveExecutor`` obtains that
    exact expected value before preparation and rejects any different result;
    an undeclared adapter price change remains invalid.

    An adapter that trades a rolled series (``SymbolInfo.roll``) declares
    ``dated_contract_symbol(venue_symbol, contract_month) -> str``: the venue
    symbol of the ``contract_month`` contract of the product whose continuous
    series ``venue_symbol`` names, checked against the venue's delivery
    month. Every order and position read of a rolled series then names that
    dated contract, never the continuous alias.

    An adapter whose venue reports fills without their commission or tax
    declares the class attribute ``fill_reports_carry_fees = False``. Its
    reports must then carry neither; ``LiveExecutor`` books each futures
    fill with both estimated from the symbol's ``CostModel``, and refuses
    any other fill of it, as it does any other adapter's fill without a fee.
    """

    def prepare_order(self, signal: OrderSignal) -> OrderSignal: ...

    def place_order(self, signal: OrderSignal) -> BrokerOrderReport: ...

    def find_order(
        self,
        client_order_id: str,
        symbol: str,
    ) -> BrokerOrderReport | None: ...

    def get_order(self, order_id: str, symbol: str) -> BrokerOrderReport: ...

    def list_open_orders(self, symbol: str) -> list[BrokerOrderReport]: ...

    def cancel_order(self, order_id: str, symbol: str) -> BrokerOrderReport: ...

    def get_position(self, request: PositionRequest) -> BrokerPosition: ...

    def execution_identity(self) -> ExecutionIdentity: ...


class BalanceReader(Protocol):
    """Optional account-balance capability.

    Live mode reads it for cash reconciliation and for the free-balance check
    before an entry order; without it neither runs.
    """

    def get_balance(self, currency: str) -> BrokerBalance: ...


class BrokerUnavailableError(Exception):
    """A read reached no venue answer and had no effect; retrying later is safe.

    Adapters raise it, chained from the SDK error, only from the position,
    open-order, balance and order status (``get_order``, ``find_order``)
    reads and the dated contract lookup (``dated_contract_symbol``), and only
    for failures they know are transient (timeouts,
    connection loss, a lost session, rate limits, venue maintenance). Anything
    else, including a refused credential or permission, must propagate
    unchanged: periodic reconciliation and the order poll tolerate this type
    for a bounded time, and both fail closed on every other exception.
    ``cancel_order`` raises it only when it sent no cancel; a read after a
    cancel went out keeps its SDK error, since that call had an effect.
    """


class OrderBelowVenueMinimumError(ValueError):
    """``prepare_order`` refused a size below the venue's minimum amount, notional or lot.

    Adapters raise it only from a size minimum, including a size that rounds
    to zero; every other preparation failure, including a maximum or a price
    outside the venue's band, stays a plain ``ValueError``. The engine
    skips an ungrouped reduce/close refused this way, because halting would
    strand every other exit behind a remainder the venue will not take, and
    keeps every other case fail-closed.
    """


class OrderRejectedError(Exception):
    """The venue definitively refused this placement; nothing was created there.

    Adapters raise it, chained from the SDK error, only from ``place_order``
    and only for refusals they know left no order behind. ``account_fault``
    marks a refusal of the account rather than the order (credentials,
    permissions, clock), which every later order would repeat. Anything else,
    including a timeout or an unrecognised error, must propagate unchanged:
    the engine then treats the outcome as unknown and looks the order up.
    """

    def __init__(self, reason: str, *, account_fault: bool = False) -> None:
        super().__init__(reason)
        self.account_fault = account_fault


class LiveExecutor:
    """Submit live order requests and normalize broker execution reports."""

    def __init__(
        self,
        cost_model: CostModel | Mapping[str, CostModel],
        *,
        simulation: bool = True,
        strategy_name: str = "",
        order_adapter: OrderAdapter | Mapping[str, OrderAdapter] | None = None,
        instruments: Mapping[str, SymbolInfo] | None = None,
    ) -> None:
        if not simulation and order_adapter is None:
            raise ValueError(
                "Live mode (simulation=False) requires an order_adapter capable "
                "of placing real orders."
            )
        order_adapters = (
            dict(order_adapter)
            if isinstance(order_adapter, Mapping)
            else ({"__default__": order_adapter} if order_adapter is not None else {})
        )
        if not simulation:
            for symbol, adapter in order_adapters.items():
                missing = [
                    name
                    for name in REQUIRED_ORDER_ADAPTER_METHODS
                    if not callable(getattr(adapter, name, None))
                ]
                if missing:
                    raise ValueError(
                        f"Live order_adapter for {symbol!r} is missing required methods: "
                        + ", ".join(missing)
                    )
        self._cost_models = (
            dict(cost_model) if isinstance(cost_model, Mapping) else {"__default__": cost_model}
        )
        self._simulation = simulation
        self._strategy_name = strategy_name
        self._order_adapters = order_adapters
        self._instruments = dict(instruments or {})
        self._dated_symbols: dict[tuple[str, str], str] = {}
        if not simulation:
            for symbol, instrument in self._instruments.items():
                if instrument.roll and not callable(
                    getattr(self.get_order_adapter(symbol), "dated_contract_symbol", None)
                ):
                    raise ValueError(
                        f"{symbol!r} rolls, but its live order_adapter declares no "
                        "dated_contract_symbol, so its orders could only name the continuous "
                        "alias, which resolves to the month the venue points at"
                    )

    def get_cost_model(self, symbol: str) -> CostModel:
        if symbol in self._cost_models:
            return self._cost_models[symbol]
        try:
            return self._cost_models["__default__"]
        except KeyError as exc:
            raise ValueError(f"No cost model configured for {symbol!r}") from exc

    @property
    def simulation(self) -> bool:
        return self._simulation

    @property
    def strategy_name(self) -> str:
        return self._strategy_name

    def get_order_adapter(self, symbol: str) -> OrderAdapter | None:
        if self._simulation:
            return None
        if symbol in self._order_adapters:
            return self._order_adapters[symbol]
        try:
            return self._order_adapters["__default__"]
        except KeyError as exc:
            raise ValueError(f"No order adapter configured for {symbol!r}") from exc

    def get_position(
        self, symbol: str, *, contract_month: str | None = None
    ) -> Mapping[str, object]:
        """Read one configured instrument through the shared broker boundary.

        ``contract_month`` reads that dated contract of a rolled ``symbol``.
        """
        try:
            instrument = self._instruments[symbol]
        except KeyError as exc:
            raise ValueError(f"No instrument route configured for {symbol!r}") from exc
        request = PositionRequest(
            symbol=symbol,
            venue_symbol=(
                instrument.venue_symbol
                if contract_month is None
                else self.dated_venue_symbol(symbol, contract_month)
            ),
            currency=instrument.currency,
            multiplier=self.get_cost_model(symbol).multiplier,
            security_type=instrument.security_type,
            exchange=instrument.exchange,
            continuous_alias=instrument.continuous_alias and contract_month is None,
            contract_month=instrument.contract_month if contract_month is None else contract_month,
        )
        adapter = self.get_order_adapter(symbol)
        raw = adapter.get_position(request)
        if not isinstance(raw, Mapping):
            raise ValueError(f"broker position for {symbol} must be a mapping")
        return raw

    def dated_venue_symbol(self, symbol: str, contract_month: str) -> str:
        """The venue symbol of ``contract_month`` of rolled ``symbol``'s product.

        Its adapter's ``dated_contract_symbol`` resolves it once per month.
        """
        key = (symbol, contract_month)
        if key not in self._dated_symbols:
            instrument = self._instruments[symbol]
            if not instrument.roll:
                raise ValueError(f"{symbol!r} is not a rolled series")
            adapter = self.get_order_adapter(symbol)
            resolved = adapter.dated_contract_symbol(  # type: ignore[union-attr]
                instrument.venue_symbol, validate_contract_month(contract_month)
            )
            if not isinstance(resolved, str) or not resolved:
                raise ValueError(
                    f"{symbol} contract month {contract_month} resolved to {resolved!r}, "
                    "not a venue symbol"
                )
            self._dated_symbols[key] = resolved
        return self._dated_symbols[key]

    def on_contract(self, request: OrderRequest, contract_month: str) -> OrderRequest:
        """``request`` sent to the ``contract_month`` contract of its rolled symbol."""
        return replace(
            request,
            venue_symbol=self.dated_venue_symbol(request.symbol, contract_month),
            continuous_alias=False,
            contract_month=contract_month,
        )

    def roll_request(
        self,
        symbol: str,
        *,
        side: OrderSide,
        quantity: float,
        position_effect: Literal["open", "close"],
        contract_month: str,
        ts: datetime,
        sequence: int,
    ) -> OrderRequest:
        """One market leg of an engine roll of ``symbol``, on ``contract_month``.

        Its client order id names the roll, so it never equals a strategy
        order's.
        """
        instrument = self._instruments[symbol]
        request = OrderRequest(
            client_order_id=_build_client_order_id(
                self._strategy_name, symbol, f"roll{position_effect}", ts, sequence
            ),
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type="market",
            submitted_at=ts,
            reason=REASON_ROLL,
            venue_symbol=instrument.venue_symbol,
            position_effect=position_effect,
            security_type=instrument.security_type,
            exchange=instrument.exchange,
            currency=instrument.currency,
            continuous_alias=instrument.continuous_alias,
        )
        return self.on_contract(request, contract_month)

    def request_from_event(
        self,
        event: PositionEvent,
        *,
        order_type: OrderType = "market",
        limit_price: float | None = None,
        sequence: int = 0,
    ) -> OrderRequest:
        """Translate a planned lifecycle delta into a broker order request."""
        is_entry = event.event_type in ("open", "add")
        side: OrderSide
        if event.side == "long":
            side = "buy" if is_entry else "sell"
        else:
            side = "sell" if is_entry else "buy"
        client_order_id = _build_client_order_id(
            self._strategy_name, event.symbol, event.event_type, event.ts, sequence
        )
        instrument = self._instruments.get(event.symbol)
        return OrderRequest(
            client_order_id=client_order_id,
            symbol=event.symbol,
            side=side,
            quantity=event.fill_quantity,
            order_type=order_type,
            submitted_at=event.ts,
            reason=event.reason,
            limit_price=limit_price,
            venue_symbol=instrument.venue_symbol if instrument else event.symbol,
            position_effect=event.event_type,
            security_type=instrument.security_type if instrument else None,
            exchange=instrument.exchange if instrument else None,
            currency=instrument.currency if instrument else None,
            continuous_alias=instrument.continuous_alias if instrument else False,
            contract_month=instrument.contract_month if instrument else None,
            group_id=event.group_id,
            time_in_force=event.time_in_force,
        )

    def prepare_order(
        self,
        request: OrderRequest,
        *,
        reference_price: float,
    ) -> OrderRequest:
        """Apply venue quantity/price rules before durable checkpointing."""
        adapter = self.get_order_adapter(request.symbol)
        signal = request.to_signal()
        signal["reference_price"] = reference_price
        instrument = self._instruments.get(request.symbol)
        signal["price_increment"] = instrument.price_increment if instrument else None
        expected_limit_price = request.limit_price
        adapter_owns_price = False
        try:
            if request.order_type == "limit" and signal["price_increment"] is not None:
                assert request.limit_price is not None
                expected_limit_price = canonicalize_price_to_increment(
                    request.limit_price,
                    signal["price_increment"],
                    context=f"{request.symbol} limit price",
                )
                signal["price"] = expected_limit_price
            normalizer = getattr(type(adapter), "normalize_limit_price", None)
            if (
                request.order_type == "limit"
                and signal["price_increment"] is None
                and callable(normalizer)
            ):
                normalized_raw = adapter.normalize_limit_price(signal)
                expected_limit_price = float(normalized_raw)
                if not isfinite(expected_limit_price) or expected_limit_price <= 0:
                    raise ValueError(
                        "adapter normalize_limit_price must return a finite positive price"
                    )
                signal["price"] = expected_limit_price
                adapter_owns_price = True
            prepared = adapter.prepare_order(signal)
        except OrderBelowVenueMinimumError as exc:
            raise OrderBelowVenueMinimumError(
                f"{request.symbol} order preparation failed: {exc}"
            ) from exc
        except BrokerSessionLostError:
            # Not a refusal of the order: the run ends for a new login.
            raise
        except Exception as exc:
            raise ValueError(f"{request.symbol} order preparation failed: {exc}") from exc
        if not isinstance(prepared, dict):
            raise ValueError("prepared order must be a mapping")
        if prepared.get("symbol") != signal["symbol"]:
            raise ValueError("order preparation cannot change venue symbol")

        if prepared.get("quantity") is None:
            raise ValueError("prepared order is missing quantity")
        quantity = float(prepared["quantity"])
        if not isfinite(quantity) or quantity <= 0:
            raise ValueError("prepared order quantity must be finite and positive")
        # WHY: venue normalization may round a size down to a lot step but
        # never up. Librae's pre-trade checks ran on the requested size, and
        # with no RiskPolicy limit set nothing downstream would notice an
        # enlargement, so the comparison has to be made here.
        if quantity > request.quantity + EPSILON:
            raise ValueError(
                f"order preparation cannot increase quantity: requested "
                f"{request.quantity:.6f}, prepared {quantity:.6f}"
            )
        price_raw = prepared.get("price")
        limit_price = float(price_raw) if price_raw is not None else None
        if request.order_type == "limit" and (
            limit_price is None or not isfinite(limit_price) or limit_price <= 0
        ):
            raise ValueError("prepared limit order requires a finite positive price")
        if request.order_type == "limit":
            assert request.limit_price is not None
            assert limit_price is not None
            assert expected_limit_price is not None
            if instrument is not None and instrument.price_increment is not None:
                try:
                    canonical_limit_price = canonicalize_price_to_increment(
                        limit_price,
                        instrument.price_increment,
                        context=f"{request.symbol} prepared limit price",
                    )
                except ValueError as exc:
                    raise ValueError(
                        "order preparation cannot change an authoritative limit price"
                    ) from exc
                changed = canonical_limit_price != expected_limit_price
                limit_price = canonical_limit_price
                reason = "change an authoritative limit price"
            else:
                changed = limit_price != expected_limit_price
                if adapter_owns_price:
                    reason = "change the declared adapter-normalized limit price"
                else:
                    reason = "change a limit price without normalize_limit_price"
            if changed:
                raise ValueError(
                    f"order preparation cannot {reason}: expected "
                    f"{expected_limit_price:.12g}, prepared {limit_price:.12g}"
                )
        return replace(
            request,
            quantity=quantity,
            limit_price=limit_price,
            reference_price=reference_price,
        )

    def submit_order(self, request: OrderRequest) -> ExecutionReport | None:
        """Submit a request and return its normalized broker state.

        ``None`` only in simulation. An ``OrderRejectedError`` becomes a
        rejected report with no order id. Any other error, including an
        adapter response that violates the execution-report contract, leaves
        the outcome unknown and is logged and re-raised, so the caller can
        record it and look the order up. Accepted but unfilled orders are
        returned as such; acknowledgement is never treated as a fill.
        """
        if self._simulation:
            return None

        try:
            adapter = self.get_order_adapter(request.symbol)
            raw = adapter.place_order(request.to_signal())
            report = self.normalize_report(
                request,
                raw,
                broker_client_order_id=self.broker_client_order_id(adapter, request),
                estimate_fees=self._fee_estimate(adapter, request),
            )
        except OrderRejectedError as exc:
            logger.error(
                "Order REJECTED by venue: %s %s qty=%.4f: %s",
                request.side,
                request.symbol,
                request.quantity,
                exc,
            )
            return ExecutionReport(
                order_id="",
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                status="rejected",
                requested_quantity=request.quantity,
                filled_quantity=0.0,
                average_price=None,
                commission=0.0,
                tax=0.0,
                executed_at=None,
                rejection_reason=str(exc),
                account_fault=exc.account_fault,
            )
        except Exception:
            logger.exception(
                "Order placement/report FAILED: %s %s qty=%.4f; local state unchanged",
                request.side,
                request.symbol,
                request.quantity,
            )
            raise

        logger.info(
            "Order report: %s %s qty=%.4f status=%s filled=%.4f order_id=%s%s",
            request.side,
            request.symbol,
            request.quantity,
            report.status,
            report.filled_quantity,
            report.order_id,
            " fees=estimated" if self._estimated(adapter, request, report) else "",
        )
        return report

    def find_order(self, request: OrderRequest) -> ExecutionReport | None:
        """Find a prior placement by deterministic client id."""
        adapter = self.get_order_adapter(request.symbol)
        raw = adapter.find_order(
            request.client_order_id,
            request.venue_symbol or request.symbol,
        )
        if raw is None:
            return None
        return self._read_report(adapter, request, raw)

    def get_order(self, request: OrderRequest, order_id: str) -> ExecutionReport:
        """Fetch the latest cumulative state for one broker order."""
        adapter = self.get_order_adapter(request.symbol)
        raw = adapter.get_order(order_id, request.venue_symbol or request.symbol)
        return self._read_report(adapter, request, raw)

    def list_open_orders(self, symbol: str, *, contract_month: str | None = None) -> list[dict]:
        """Return raw open orders for startup orphan detection.

        ``contract_month`` reads that dated contract of a rolled ``symbol``.
        """
        adapter = self.get_order_adapter(symbol)
        instrument = self._instruments.get(symbol)
        if contract_month is not None:
            venue_symbol = self.dated_venue_symbol(symbol, contract_month)
        else:
            venue_symbol = instrument.venue_symbol if instrument else symbol
        raw = adapter.list_open_orders(venue_symbol)
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            raise ValueError("broker open orders must be a list of mappings")
        return raw

    def cancel_order(self, request: OrderRequest, order_id: str) -> ExecutionReport:
        """Cancel and return the broker's latest cumulative order state."""
        adapter = self.get_order_adapter(request.symbol)
        raw = adapter.cancel_order(order_id, request.venue_symbol or request.symbol)
        return self._read_report(adapter, request, raw)

    def fees_estimated(self, symbol: str) -> bool:
        """Whether ``symbol``'s fills book fees estimated from its cost model.

        True for a live future routed to an adapter whose fill reports carry
        no fees; any other fill without a fee is refused.
        """
        if self._simulation:
            return False
        instrument = self._instruments.get(symbol)
        # A fill notification reads this, and must not fail on a symbol without a route.
        adapter = self._order_adapters.get(symbol, self._order_adapters.get("__default__"))
        return (
            instrument is not None
            and instrument.security_type == "FUT"
            and _reports_no_fees(adapter)
        )

    def _fee_estimate(self, adapter: object, request: OrderRequest) -> CostModel | None:
        """The cost model a futures ``request``'s fees are estimated from, when
        ``adapter`` declares its fill reports carry none.

        A rolled series' dated contract is priced by the series' own model.
        """
        if request.security_type != "FUT" or not _reports_no_fees(adapter):
            return None
        return self.get_cost_model(request.symbol)

    def _estimated(self, adapter: object, request: OrderRequest, report: ExecutionReport) -> bool:
        return report.has_fill and self._fee_estimate(adapter, request) is not None

    def _read_report(
        self, adapter: OrderAdapter, request: OrderRequest, raw: object
    ) -> ExecutionReport:
        """Normalize a polled, looked-up or cancel answer, logging a fill whose fees are estimated."""
        report = self.normalize_report(
            request,
            raw,
            broker_client_order_id=self.broker_client_order_id(adapter, request),
            estimate_fees=self._fee_estimate(adapter, request),
        )
        if self._estimated(adapter, request, report):
            logger.info(
                "Fill report: %s %s filled=%.4f/%.4f status=%s order_id=%s "
                "commission=%.2f tax=%.2f fees=estimated",
                request.side,
                request.symbol,
                report.filled_quantity,
                report.requested_quantity,
                report.status,
                report.order_id,
                report.commission,
                report.tax,
            )
        return report

    @staticmethod
    def broker_client_order_id(adapter: object, request: OrderRequest) -> str:
        """Map a canonical client id only when an adapter declares a compact form.

        The hook is looked up on the adapter's class so an auto-attribute test
        double does not appear to declare one, then called through the
        instance so a plain method, ``staticmethod``, or ``classmethod`` all
        work.
        """
        if not callable(getattr(type(adapter), "broker_client_order_id", None)):
            return request.client_order_id
        encoded = str(adapter.broker_client_order_id(request.client_order_id))
        if not encoded:
            raise ValueError("broker client order id mapping must be non-empty")
        return encoded

    @classmethod
    def normalize_report(
        cls,
        request: OrderRequest,
        raw: object,
        *,
        broker_client_order_id: str | None = None,
        estimate_fees: CostModel | None = None,
    ) -> ExecutionReport:
        """Validate raw broker identity, then normalize one cumulative report.

        ``estimate_fees`` is the symbol's cost model when the adapter declares
        its fill reports carry no fees: a report carrying one is refused, and
        a fill's cumulative commission and tax are estimated from it at the
        reported average price.
        """
        if not isinstance(raw, dict):
            raise ValueError("broker response must be a mapping")

        order_id = str(raw.get("id") or raw.get("order_id") or "")
        status = cls._normalize_status(raw.get("status"))
        reported_symbol = raw.get("symbol")
        expected_symbol = request.venue_symbol or request.symbol
        if reported_symbol is not None and str(reported_symbol) != expected_symbol:
            raise ValueError("broker report symbol does not match the tracked request")
        reported_side = raw.get("side")
        if reported_side is not None and str(reported_side).lower() != request.side:
            raise ValueError("broker report side does not match the tracked request")
        reported_client_ids = {
            str(raw[key])
            for key in ("clientOrderId", "client_order_id")
            if raw.get(key) not in (None, "")
        }
        if len(reported_client_ids) > 1:
            raise ValueError("broker report has conflicting client order ids")
        expected_client_order_id = broker_client_order_id or request.client_order_id
        if reported_client_ids and reported_client_ids != {expected_client_order_id}:
            raise ValueError("broker report client order id does not match the tracked request")

        reported_quantities = [
            raw[key] for key in ("amount", "requested_quantity") if raw.get(key) is not None
        ]
        if (
            len(reported_quantities) > 1
            and abs(float(reported_quantities[0]) - float(reported_quantities[1])) > EPSILON
        ):
            raise ValueError("broker report has conflicting requested quantities")
        requested_quantity = (
            float(reported_quantities[0]) if reported_quantities else request.quantity
        )
        filled_quantity = float(raw.get("filled") or raw.get("filled_quantity") or 0.0)
        average_raw = raw.get("average")
        if average_raw is None:
            average_raw = raw.get("avg_price")
        if average_raw is None and filled_quantity > EPSILON and raw.get("cost") is not None:
            average_raw = float(raw["cost"]) / filled_quantity
        average_price = float(average_raw) if average_raw is not None else None
        commission_raw = cls._extract_commission(
            raw,
            symbol=request.venue_symbol or request.symbol,
            average_price=average_price,
        )
        tax_raw = raw.get("tax")
        if estimate_fees is not None:
            if commission_raw is not None or tax_raw is not None:
                raise ValueError(
                    "broker report carries a fee its adapter declares it never reports"
                )
            if (
                filled_quantity > EPSILON
                and average_price is not None
                and isfinite(average_price)
                and average_price > 0
            ):
                commission_raw = estimate_fees.calc_commission(average_price, filled_quantity)
                tax_raw = estimate_fees.calc_tax(average_price, filled_quantity)
        commission = float(commission_raw or 0.0)
        tax = float(tax_raw or 0.0)
        executed_at = cls._parse_timestamp(
            raw.get("executed_at")
            or raw.get("lastTradeTimestamp")
            or raw.get("last_trade_timestamp")
        )

        if filled_quantity > requested_quantity + EPSILON:
            raise ValueError("broker filled quantity exceeds requested quantity")
        if min(requested_quantity, filled_quantity, tax) < 0:
            raise ValueError("broker report quantities and tax must be non-negative")
        if not all(
            isfinite(value) for value in (requested_quantity, filled_quantity, commission, tax)
        ):
            raise ValueError("broker report quantities and costs must be finite")
        if abs(requested_quantity - request.quantity) > EPSILON:
            raise ValueError("broker requested quantity does not match the tracked request")

        if filled_quantity > EPSILON:
            if average_price is None or not isfinite(average_price) or average_price <= 0:
                raise ValueError("filled report is missing a positive average price")
            if executed_at is None:
                raise ValueError("filled report is missing broker execution timestamp")
            if commission_raw is None:
                raise ValueError("filled report is missing broker-confirmed commission/fee")
            if filled_quantity < requested_quantity - EPSILON:
                # A partly filled order the venue is cancelling stays
                # cancel_pending: read as partial, the engine would send its
                # cancel again.
                if status not in ("cancelled", "rejected", "cancel_pending"):
                    status = "partial"
            elif status not in ("cancelled", "rejected"):
                status = "filled"
        elif status in ("partial", "filled"):
            raise ValueError(f"{status} report has no filled quantity")

        if status not in ("rejected",) and not order_id:
            raise ValueError("broker report is missing order id")

        return ExecutionReport(
            order_id=order_id,
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            status=status,
            requested_quantity=requested_quantity,
            filled_quantity=filled_quantity,
            average_price=average_price,
            commission=commission,
            tax=tax,
            executed_at=executed_at,
        )

    @staticmethod
    def _normalize_status(raw_status: object) -> OrderStatus:
        status = str(raw_status or "").lower().replace("-", "_").replace(" ", "_")
        # States the venue has not finished are matched before the final-state
        # substrings below, which would otherwise read them as final:
        # - "pendingcancel": IB's PendingCancel, a cancel not yet confirmed
        #   (TWS API, "Possible Order States").
        # - "canceling": ccxt's non-unified status for a cancel the venue has
        #   not finished, from parse_order_status in several exchange modules
        #   (e.g. htx contract status 11, binance PENDING_CANCEL).
        # - "validationerror": the status ib_async sets when IB sends a warning
        #   about an order, which ib_async counts as still working; a warning
        #   can come before IB accepts the order, hence submitted.
        if status in ("pending_cancel", "pendingcancel", "canceling"):
            return "cancel_pending"
        if status == "validationerror":
            return "submitted"
        if any(token in status for token in ("reject", "fail", "error", "inactive")):
            return "rejected"
        if "cancel" in status or "expired" in status:
            return "cancelled"
        if status in ("filled", "closed", "complete", "completed"):
            return "filled"
        if status in (
            "partial",
            "part_filled",
            "partfilled",
            "partially_filled",
            "partiallyfilled",
            "filling",
        ):
            return "partial"
        if status in ("open", "new", "accepted", "submitted"):
            return "accepted"
        if status in (
            "pending",
            "pending_submit",
            "pendingsubmit",
            "api_pending",
            "apipending",
            "presubmitted",
            "",
        ):
            return "submitted"
        raise ValueError(f"unsupported broker order status: {raw_status!r}")

    @classmethod
    def _extract_commission(
        cls,
        raw: dict,
        *,
        symbol: str,
        average_price: float | None,
    ) -> float | None:
        if raw.get("commission") is not None:
            return float(raw["commission"])
        fees = raw.get("fees")
        if isinstance(fees, list) and fees:
            costs = [
                cls._fee_in_cash(fee, symbol=symbol, average_price=average_price)
                for fee in fees
                if isinstance(fee, dict) and fee.get("cost") is not None
            ]
            if costs:
                return sum(costs)
        fee = raw.get("fee")
        if isinstance(fee, dict):
            return cls._fee_in_cash(fee, symbol=symbol, average_price=average_price)
        if fee is not None:
            return float(fee)
        return None

    @staticmethod
    def _fee_in_cash(
        fee: dict,
        *,
        symbol: str,
        average_price: float | None,
    ) -> float | None:
        cost = fee.get("cost")
        if cost is None:
            return None
        value = float(cost)
        currency = str(fee.get("currency") or "").upper()
        if not currency or "/" not in symbol:
            return value

        base, quote = symbol.upper().split("/", 1)
        quote = quote.split(":", 1)[0]
        if currency == quote:
            return value
        if currency == base and average_price is not None:
            return value * average_price
        raise ValueError(
            f"cannot convert {currency} execution fee to {quote}; "
            "adapter must return cash-denominated commission"
        )

    @staticmethod
    def _parse_timestamp(value: object) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        if isinstance(value, (int, float)):
            seconds = float(value) / 1000.0 if abs(float(value)) >= 1e11 else float(value)
            return datetime.fromtimestamp(seconds, tz=UTC)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
