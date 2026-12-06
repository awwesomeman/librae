"""Account margin: the requirement an account's equity must cover.

A run is one account, and its positions share one margin pool (cross
margin). Each position requires an initial and a maintenance amount at a
mark price; the account compares their sums with its equity. Admission
spends ``available_margin`` (equity less ``required_margin``, initial margin
unless a position has grown past its bracket cap), and a margin call starts
when equity falls below maintenance margin. Backtest, simulation and
live planning share these functions so the three cannot disagree on what an
account can hold. See docs/decisions/2026-12-05-account-level-margin.md.

A fully paid spot long requires its whole market value at both levels, so
it adds the same amount to equity and to each requirement: with no margin
position left, ``equity < maintenance_margin`` reduces to negative cash,
which the call repays by selling spot.

Every other position is margined by a ``MarginSpec``: a contract's comes from
its instrument, a spot short's from its market's short-sale terms. A
rate-basis spec may carry the venue's notional brackets: maintenance then
follows the bracket of the position's notional, and the leverage caps the
notional an entry may reach (``MarginTerms``). Terms are
looked up at the time the requirement is judged, so a requirement before the
spec's first terms raises rather than borrowing terms from another period.
Which time that is depends on the stage, never on whether the run's bars
share one grid:

- a simulated fill (and the entry admitted with it) takes the terms in force
  at the start of the bar it fills on;
- everything judged at a decision (the equity point's margin call, the
  available margin a strategy sees, live order planning and the
  free-balance check before an order goes out) values each symbol under the
  terms in force at the start of its own latest bar.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import pairwise
from math import isfinite
from numbers import Real
from typing import Literal

from librae.core import EPSILON

from .cost_model import CostModel
from .strategy import PositionSide, PositionState
from .utils import on_quantity_grid

# The reason engine-owned margin-call and bankruptcy exits carry.
REASON_LIQUIDATION = "liquidation"
# The skip reason of an entry that would take a rate-basis position past the
# notional its leverage allows.
REASON_BRACKET_EXCEEDED = "margin_bracket_exceeded"

MarginBasis = Literal["rate", "per_contract"]
# One instant for every symbol, or each symbol's own (see the module docstring).
TermsTime = datetime | Mapping[str, datetime]
# A declared spec is constant: its one entry applies from the start of time.
START_OF_TIME = datetime.min.replace(tzinfo=UTC)
_DECLARED_MARGIN_KEYS = frozenset({"basis", "initial", "maintenance", "brackets"})
_DECLARED_BRACKET_KEYS = frozenset(
    {"notional_cap", "max_leverage", "maintenance", "maintenance_amount"}
)
# Bracket amounts are venue figures; a declared amount within this share of
# the maintenance at a cap counts as continuous there.
_CONTINUITY_TOLERANCE = 1e-6


def _finite_number(value: object, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError(f"{context} must be a finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class MarginBracket:
    """One notional bracket of a rate-basis venue's terms.

    It covers a position notional above the previous bracket's
    ``notional_cap`` (zero for the first) up to its own. ``max_leverage`` is
    the highest leverage a position in it may be opened at, and its
    maintenance margin is the notional times ``maintenance`` less
    ``maintenance_amount`` (Binance's ``cum``).
    """

    notional_cap: float
    max_leverage: float
    maintenance: float
    maintenance_amount: float

    def __post_init__(self) -> None:
        if _finite_number(self.notional_cap, "MarginBracket.notional_cap") <= 0:
            raise ValueError("MarginBracket.notional_cap must be positive")
        if _finite_number(self.max_leverage, "MarginBracket.max_leverage") < 1:
            raise ValueError(
                f"MarginBracket.max_leverage must be at least 1, got {self.max_leverage!r}"
            )
        maintenance = _finite_number(self.maintenance, "MarginBracket.maintenance")
        # With it, a position within the cap its leverage allows never needs
        # more maintenance than initial margin, as MarginTerms requires of
        # flat rates.
        if not 0 <= maintenance <= self.initial:
            raise ValueError(
                f"MarginBracket.maintenance={maintenance!r} must be between 0 and the initial "
                f"rate {self.initial:g} (one over max_leverage)"
            )
        if _finite_number(self.maintenance_amount, "MarginBracket.maintenance_amount") < 0:
            raise ValueError("MarginBracket.maintenance_amount must not be negative")

    @property
    def initial(self) -> float:
        """The lowest initial rate a position in this bracket may hold, one over its leverage."""
        return 1.0 / self.max_leverage

    def maintenance_of(self, notional: float) -> float:
        """Maintenance margin of a position of ``notional`` under this bracket's terms."""
        return notional * self.maintenance - self.maintenance_amount


@dataclass(frozen=True)
class MarginTerms:
    """The initial and maintenance margin in force from ``effective_at`` (UTC) on.

    Under the rate basis both are rates of mark notional; under the
    per-contract basis, amounts of the instrument's currency per contract.

    ``brackets`` (rate basis only) are the venue's notional brackets by
    ascending cap. With them a position's maintenance margin follows the
    bracket its notional is in, and ``maintenance`` is the first bracket's
    rate. ``initial`` stays the rate of the whole position's notional (one
    over its leverage; the first bracket's highest unless a leverage is set),
    and a position may be opened only up to the cap of the last bracket that
    allows that leverage. The amounts must keep maintenance continuous at
    every cap, so which bracket a notional exactly at a cap falls in never
    matters.
    """

    effective_at: datetime
    initial: float
    maintenance: float
    brackets: tuple[MarginBracket, ...] = ()
    _caps: tuple[float, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.effective_at, datetime) or self.effective_at.tzinfo is None:
            raise ValueError("MarginTerms.effective_at must be a timezone-aware datetime")
        initial = _finite_number(self.initial, "MarginTerms.initial")
        maintenance = _finite_number(self.maintenance, "MarginTerms.maintenance")
        if initial <= 0:
            raise ValueError(f"MarginTerms.initial must be positive, got {initial!r}")
        # Equity between the two requirements would be below maintenance yet
        # cover initial margin: in call with nothing to reduce.
        if not 0 <= maintenance <= initial:
            raise ValueError(
                f"MarginTerms.maintenance={maintenance!r} must be between 0 and initial={initial!r}"
            )
        if not isinstance(self.brackets, tuple):
            raise TypeError("MarginTerms.brackets must be a tuple of MarginBracket")
        if self.brackets:
            _validate_brackets(self.brackets, initial=initial, maintenance=maintenance)
        object.__setattr__(self, "_caps", tuple(bracket.notional_cap for bracket in self.brackets))

    def notional_cap(self) -> float | None:
        """The largest notional a position may be opened to at ``initial``; None without brackets.

        It is the cap of the last bracket whose ``max_leverage`` reaches the
        leverage ``initial`` stands for.
        """
        if not self.brackets:
            return None
        # The inequality validation admits ``initial`` by, so the first
        # bracket always qualifies.
        return notional_cap_at(self.brackets, self.initial)

    def rate_maintenance(self, notional: float) -> float:
        """Rate-basis maintenance margin of a position of ``notional``.

        With brackets, under the bracket the notional is in; a position grown
        past the last cap by price stays on the last bracket's terms.
        """
        if not self.brackets:
            return notional * self.maintenance
        index = bisect_left(self._caps, notional)
        return self.brackets[min(index, len(self.brackets) - 1)].maintenance_of(notional)


def _validate_brackets(
    brackets: tuple[MarginBracket, ...], *, initial: float, maintenance: float
) -> None:
    """Refuse a bracket table the engine could not apply as the venue does."""
    if not all(isinstance(bracket, MarginBracket) for bracket in brackets):
        raise TypeError("MarginTerms.brackets must contain MarginBracket")
    first = brackets[0]
    if maintenance != first.maintenance:
        raise ValueError(
            f"MarginTerms.maintenance={maintenance!r} must be the first bracket's rate "
            f"{first.maintenance!r}"
        )
    if initial < first.initial * (1 - EPSILON):
        raise ValueError(
            f"MarginTerms.initial={initial!r} is below the first bracket's {first.initial:g} "
            "(one over its max_leverage)"
        )
    floor = 0.0
    previous: MarginBracket | None = None
    for index, bracket in enumerate(brackets):
        context = f"brackets[{index}]"
        if bracket.notional_cap <= floor:
            raise ValueError(f"{context}: notional caps must ascend strictly")
        if previous is not None and bracket.max_leverage > previous.max_leverage:
            raise ValueError(f"{context}: max_leverage must not rise with notional")
        if previous is not None and bracket.maintenance < previous.maintenance:
            raise ValueError(f"{context}: the maintenance rate must not fall with notional")
        # Maintenance is exactly zero at zero notional and continuous at each
        # later floor, within the rounding of the venue's figures.
        held = previous.maintenance_of(floor) if previous is not None else 0.0
        tolerance = _CONTINUITY_TOLERANCE * max(1.0, held) if previous is not None else 0.0
        if abs(bracket.maintenance_of(floor) - held) > tolerance:
            raise ValueError(
                f"{context}: maintenance_amount={bracket.maintenance_amount!r} makes maintenance "
                f"jump at {floor:g} of notional; {floor * bracket.maintenance - held:g} keeps it "
                "continuous"
            )
        floor = bracket.notional_cap
        previous = bracket


def _declared_brackets(raw: object, *, context: str) -> tuple[MarginBracket, ...]:
    """Brackets from their JSON declaration: a non-empty list of bracket mappings."""
    if isinstance(raw, str | bytes) or not isinstance(raw, Sequence) or not raw:
        raise ValueError(f"{context} must be a non-empty list of brackets")
    brackets: list[MarginBracket] = []
    for index, entry in enumerate(raw):
        where = f"{context}[{index}]"
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where} must be a mapping")
        unknown = sorted(repr(key) for key in entry if key not in _DECLARED_BRACKET_KEYS)
        if unknown:
            raise ValueError(f"{where} contains unknown keys {unknown}")
        missing = sorted(_DECLARED_BRACKET_KEYS - set(entry))
        if missing:
            raise ValueError(f"{where} is missing {missing}")
        values = {key: _finite_number(entry[key], f"{where}[{key!r}]") for key in entry}
        try:
            brackets.append(MarginBracket(**values))
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
    return tuple(brackets)


@dataclass(frozen=True)
class MarginSpec:
    """How an instrument's positions are margined, as a schedule of terms.

    ``terms`` ascend by ``effective_at``; the terms at a time are the last
    entry in force by then. Rate-basis terms may carry the venue's notional
    brackets (``MarginTerms.brackets``).
    """

    basis: MarginBasis
    terms: tuple[MarginTerms, ...]
    _starts: tuple[datetime, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.basis not in ("rate", "per_contract"):
            raise ValueError(
                f"MarginSpec.basis must be 'rate' or 'per_contract', got {self.basis!r}"
            )
        if not isinstance(self.terms, tuple) or not self.terms:
            raise ValueError("MarginSpec.terms must be a non-empty tuple of MarginTerms")
        if not all(isinstance(entry, MarginTerms) for entry in self.terms):
            raise TypeError("MarginSpec.terms must contain MarginTerms")
        for earlier, later in zip(self.terms, self.terms[1:], strict=False):
            if later.effective_at <= earlier.effective_at:
                raise ValueError(
                    "MarginSpec.terms must ascend strictly by effective_at; "
                    f"{later.effective_at.isoformat()} follows {earlier.effective_at.isoformat()}"
                )
        if self.basis != "rate" and any(entry.brackets for entry in self.terms):
            raise ValueError("MarginSpec brackets apply to the rate basis only")
        object.__setattr__(self, "_starts", tuple(entry.effective_at for entry in self.terms))

    @classmethod
    def declared(cls, raw: Mapping[str, object], *, context: str = "margin") -> MarginSpec:
        """A constant spec from its JSON declaration, as ``instrument_overrides`` carries it.

        ``{"basis": "rate" | "per_contract", "initial": ..., "maintenance": ...}``,
        or for the rate basis ``{"basis": "rate", "brackets": [...]}``, each
        bracket ``{"notional_cap", "max_leverage", "maintenance",
        "maintenance_amount"}``; the first bracket then sets ``initial`` and
        ``maintenance``.
        """
        if not isinstance(raw, Mapping):
            raise TypeError(f"{context} must be a mapping")
        unknown = sorted(repr(key) for key in raw if key not in _DECLARED_MARGIN_KEYS)
        if unknown:
            raise ValueError(f"{context} contains unknown keys {unknown}")
        if "brackets" in raw:
            if raw.get("basis") != "rate":
                raise ValueError(f"{context}: brackets apply to the rate basis only")
            given = sorted(repr(key) for key in ("initial", "maintenance") if key in raw)
            if given:
                raise ValueError(
                    f"{context} sets {given} beside brackets; the first bracket sets them"
                )
            try:
                brackets = _declared_brackets(raw["brackets"], context=f"{context}['brackets']")
                first = brackets[0]
                return cls(
                    basis="rate",
                    terms=(
                        MarginTerms(
                            effective_at=START_OF_TIME,
                            initial=first.initial,
                            maintenance=first.maintenance,
                            brackets=brackets,
                        ),
                    ),
                )
            except ValueError as exc:
                raise ValueError(f"{context}: {exc}") from exc
        missing = sorted({"basis", "initial", "maintenance"} - set(raw))
        if missing:
            raise ValueError(f"{context} is missing {missing}")
        try:
            return cls(
                basis=raw["basis"],  # type: ignore[arg-type]
                terms=(
                    MarginTerms(
                        effective_at=START_OF_TIME,
                        initial=_finite_number(raw["initial"], f"{context}['initial']"),
                        maintenance=_finite_number(raw["maintenance"], f"{context}['maintenance']"),
                    ),
                ),
            )
        except ValueError as exc:
            raise ValueError(f"{context}: {exc}") from exc

    def terms_at(self, at: datetime) -> MarginTerms:
        """The terms in force at ``at``; raises before the first entry."""
        index = bisect_right(self._starts, at)
        if index == 0:
            raise ValueError(
                f"no margin terms cover {at.isoformat()}: the first take effect at "
                f"{self.terms[0].effective_at.isoformat()}; a run outside the spec's coverage "
                "is refused rather than priced with terms from another period"
            )
        return self.terms[index - 1]

    def as_of(self, at: datetime) -> MarginSpec:
        """This spec held at the terms in force at ``at``, for every time.

        For a caller that prices each symbol at its own instant through
        functions that take one.
        """
        return replace(self, terms=(replace(self.terms_at(at), effective_at=START_OF_TIME),))

    def max_leverage(self) -> float:
        """The highest leverage every rate-basis entry allows: one over its largest initial rate."""
        if self.basis != "rate":
            raise ValueError("leverage applies to a rate-basis margin spec only")
        return 1.0 / max(entry.initial for entry in self.terms)

    def with_leverage(self, leverage: float) -> MarginSpec:
        """This spec with each initial rate raised to ``1 / leverage``.

        Leverage only tightens the rate: one above ``max_leverage`` would
        loosen the venue's terms and is refused. Maintenance stays the spec's,
        so no setting can leave a position without a liquidation level. Under
        brackets a lower leverage reaches later brackets, so it raises the
        notional a position may be opened to (``MarginTerms.notional_cap``).
        """
        maximum = self.max_leverage()
        if (
            isinstance(leverage, bool)
            or not isinstance(leverage, Real)
            or not isfinite(leverage)
            or leverage < 1
        ):
            raise ValueError(f"leverage must be a finite number of at least 1, got {leverage!r}")
        if leverage > maximum * (1 + EPSILON):
            raise ValueError(
                f"leverage {leverage:g} exceeds the {maximum:g} the margin terms allow (one over "
                "their initial rate); a run may only tighten margin, so set at most that"
            )
        floor = 1.0 / leverage
        return replace(
            self,
            terms=tuple(replace(entry, initial=max(entry.initial, floor)) for entry in self.terms),
        )


@dataclass(frozen=True)
class BracketComparison:
    """Where declared brackets differ from a venue's, each naming the declared bracket and field.

    ``looser`` lists where the declaration is less conservative than the
    venue (a higher cap at its leverage, a higher max leverage, lower
    maintenance), ``stricter`` where it is more: at most one entry per field
    and direction, at the lowest notional it occurs.
    """

    looser: tuple[str, ...]
    stricter: tuple[str, ...]


def notional_cap_at(brackets: Sequence[MarginBracket], initial: float) -> float:
    """The notional a position at the initial rate ``initial`` may be opened to under ``brackets``.

    It is the cap of the last bracket whose ``max_leverage`` reaches the
    leverage ``initial`` stands for, zero when none does. The inequality is
    taken on initial rates, the form ``MarginTerms`` validation admits by.
    """
    reaching = [b.notional_cap for b in brackets if initial >= b.initial * (1 - EPSILON)]
    return reaching[-1] if reaching else 0.0


def compare_brackets(terms: MarginTerms, venue: Sequence[MarginBracket]) -> BracketComparison:
    """Compare ``terms``' brackets with the ``venue``'s, up to the cap their leverage allows.

    That cap (``terms.notional_cap()``) bounds the notional an entry may
    reach. Both maintenance margins are linear in notional wherever neither
    table changes bracket, so comparing them at both ends of each such
    stretch, under that stretch's brackets, covers every notional in range,
    either side of a cap where the venue's maintenance jumps included. The
    venue's brackets are read as ``MarginTerms.brackets`` are, each floor the
    previous cap; caps that do not ascend or a max leverage that rises are
    refused.
    """
    cap = terms.notional_cap()
    if cap is None:
        raise ValueError("compare_brackets needs terms with brackets")
    if not venue:
        raise ValueError("compare_brackets needs the venue's brackets")
    # The stretches below are found by bisection, which needs ascending caps.
    for number, (earlier, later) in enumerate(pairwise(venue), start=2):
        if later.notional_cap <= earlier.notional_cap:
            raise ValueError(f"venue bracket {number}: notional caps must ascend strictly")
        if later.max_leverage > earlier.max_leverage:
            raise ValueError(f"venue bracket {number}: max_leverage must not rise with notional")
    declared_caps = list(terms._caps)
    venue_caps = [bracket.notional_cap for bracket in venue]
    looser: dict[str, str] = {}
    stricter: dict[str, str] = {}

    def record(
        field_name: str,
        ours: float,
        theirs: float,
        tolerance: float,
        text: str,
        *,
        higher_is_looser: bool = True,
    ) -> None:
        if abs(ours - theirs) <= tolerance:
            return
        higher = ours > theirs
        found = looser if higher == higher_is_looser else stricter
        found.setdefault(field_name, text.format(side="above" if higher else "below"))

    venue_cap = notional_cap_at(venue, terms.initial)
    record(
        "notional_cap",
        cap,
        venue_cap,
        cap * EPSILON,
        f"brackets[{declared_caps.index(cap)}].notional_cap lets an entry reach {cap:.12g} of "
        f"notional at leverage {1.0 / terms.initial:.12g}, {{side}} the {venue_cap:.12g} the venue "
        "allows at that leverage",
    )
    points = sorted({0.0, cap, *(c for c in (*declared_caps, *venue_caps) if c < cap)})
    for start, end in pairwise(points):
        position = bisect_left(venue_caps, end)
        if position == len(venue_caps):
            break  # past the venue's last cap, which the cap comparison reports
        index = bisect_left(declared_caps, end)
        ours, theirs = terms.brackets[index], venue[position]
        record(
            "max_leverage",
            ours.max_leverage,
            theirs.max_leverage,
            theirs.max_leverage * EPSILON,
            f"brackets[{index}].max_leverage {ours.max_leverage:.12g} between {start:.12g} and "
            f"{end:.12g} of notional is {{side}} the {theirs.max_leverage:.12g} of venue bracket "
            f"{position + 1}",
        )
        for notional in (start, end):
            held, required = ours.maintenance_of(notional), theirs.maintenance_of(notional)
            record(
                "maintenance",
                held,
                required,
                _CONTINUITY_TOLERANCE * max(1.0, abs(required)),
                f"brackets[{index}] holds {held:.12g} of maintenance margin at {notional:.12g} of "
                f"notional, {{side}} the {required:.12g} venue bracket {position + 1} requires "
                f"(rate {theirs.maintenance:.12g}, amount {theirs.maintenance_amount:.12g})",
                higher_is_looser=False,
            )
    return BracketComparison(looser=tuple(looser.values()), stricter=tuple(stricter.values()))


_BISECTION_STEPS = 80
# A reduction must exceed the engine's quantity resolution (EPSILON) to fill.
_SMALLEST_REDUCTION = 10 * EPSILON


@dataclass(frozen=True)
class AccountMargin:
    """One account's equity and margin requirements at one set of marks."""

    equity: float
    initial_margin: float
    maintenance_margin: float

    @property
    def required_margin(self) -> float:
        """What equity must cover: initial margin, or maintenance margin when larger.

        Initial margin is the larger while every position stays within the
        cap its leverage allows. A position grown past it by price can need
        more maintenance under its bracket than its initial rate asks; equity
        between the two then neither admits an entry nor escapes a call.
        """
        return max(self.initial_margin, self.maintenance_margin)

    @property
    def available_margin(self) -> float:
        """Equity left over ``required_margin``: what an entry may use."""
        return self.equity - self.required_margin

    @property
    def below_maintenance(self) -> bool:
        """Whether equity no longer covers the maintenance requirement."""
        return self.equity < self.maintenance_margin - _tolerance(self.maintenance_margin)

    @property
    def bankrupt(self) -> bool:
        """Whether equity is gone: the account cannot meet any call."""
        return self.equity <= 0.0


@dataclass(frozen=True)
class MarginEvaluation:
    """What one equity point means for an account's margin call.

    ``reductions`` are quantities to queue on top of exits already queued.
    ``in_margin_call`` is the account's state after this point, and
    ``bankrupt`` asks the engine to close everything and stop trading.
    """

    account: AccountMargin
    reductions: dict[str, float] = field(default_factory=dict)
    in_margin_call: bool = False
    bankrupt: bool = False


def _tolerance(amount: float) -> float:
    return EPSILON * max(1.0, abs(amount))


def _is_fully_paid(side: PositionSide, *, spot: bool) -> bool:
    """A spot long is paid in full; anything else is held on margin.

    It orders a margin call's reductions (margin positions go first);
    ``_backed_in_full`` decides how much a position requires.
    """
    return spot and side == "long"


def _backed_in_full(side: PositionSide, spec: MarginSpec | None, *, spot: bool) -> bool:
    """Whether a position requires its whole market value at both levels.

    A spot long is paid in full. A spot short without short-sale terms (one
    that cannot be opened here, such as a crypto spot short restored from
    elsewhere) has no terms lending against it, so it is backed in full too.
    """
    return _is_fully_paid(side, spot=spot) or (spot and spec is None)


def _time_of(at: TermsTime, symbol: str) -> datetime:
    return at if isinstance(at, datetime) else at[symbol]


def _terms(spec: MarginSpec | None, at: datetime) -> tuple[MarginBasis, MarginTerms]:
    if spec is None:
        raise ValueError(
            "a contract has no margin spec; one is refused when its instrument is resolved, "
            "so this position should not exist"
        )
    return spec.basis, spec.terms_at(at)


def initial_requirement(
    side: PositionSide,
    quantity: float,
    price: float,
    cost_model: CostModel,
    spec: MarginSpec | None,
    *,
    spot: bool,
    at: datetime,
) -> float:
    """Initial margin of ``quantity`` at ``price`` under the terms in force at ``at``.

    A fully paid spot long requires its market value; every other position
    its spec's initial rate of mark notional, or its initial amount per
    contract.
    """
    notional = price * quantity * cost_model.multiplier
    if _backed_in_full(side, spec, spot=spot):
        return notional
    basis, terms = _terms(spec, at)
    return notional * terms.initial if basis == "rate" else quantity * terms.initial


def _maintenance_requirement(
    side: PositionSide,
    quantity: float,
    price: float,
    cost_model: CostModel,
    spec: MarginSpec | None,
    *,
    spot: bool,
    at: datetime,
) -> float:
    """Maintenance margin of a position of ``quantity`` at ``price`` under the terms at ``at``.

    Under notional brackets it is not additive: ``quantity`` is the whole
    position, whose notional picks the bracket.
    """
    notional = price * quantity * cost_model.multiplier
    if _backed_in_full(side, spec, spot=spot):
        return notional
    basis, terms = _terms(spec, at)
    return terms.rate_maintenance(notional) if basis == "rate" else quantity * terms.maintenance


def entry_requirement(
    side: PositionSide,
    quantity: float,
    price: float,
    cost_model: CostModel,
    spec: MarginSpec | None,
    *,
    spot: bool,
    at: datetime,
    bar_volume: float | None = None,
) -> float:
    """What an entry takes from available margin: its initial margin plus its costs.

    It is not the entry's cash flow: a contract entry pays only its costs from
    cash.
    """
    return initial_requirement(
        side, quantity, price, cost_model, spec, spot=spot, at=at
    ) + cost_model.total_cost(price, quantity, bar_volume=bar_volume)


def bracket_room(
    side: PositionSide,
    spec: MarginSpec | None,
    price: float,
    cost_model: CostModel,
    *,
    spot: bool,
    held_quantity: float,
    at: datetime,
) -> float | None:
    """Quantity a rate-basis position may still add before passing its notional cap.

    The cap is the one its leverage allows under the terms in force at
    ``at`` (``MarginTerms.notional_cap``). None when the terms have no
    brackets, or for a fully paid spot long, which borrows nothing a bracket
    could limit. ``held_quantity`` is the same-side quantity the position
    already holds.
    """
    if _is_fully_paid(side, spot=spot) or spec is None:
        return None
    cap = spec.terms_at(at).notional_cap()
    if cap is None:
        return None
    return cap / (price * cost_model.multiplier) - held_quantity


def calc_account_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    at: TermsTime,
) -> AccountMargin:
    """Equity, initial and maintenance margin of an account at the given marks.

    ``get_margin(symbol)`` is the symbol's margin spec, and ``at`` the time
    whose terms apply, or each symbol's.
    """
    from .executor import calc_equity

    equity, _ = calc_equity(
        cash,
        dict(positions),
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )
    initial = 0.0
    maintenance = 0.0
    for symbol, position in positions.items():
        price = get_price(symbol, position)
        cost_model = get_cost_model(symbol)
        spec = get_margin(symbol)
        spot = is_spot(symbol)
        when = _time_of(at, symbol)
        initial += initial_requirement(
            position.side, position.quantity, price, cost_model, spec, spot=spot, at=when
        )
        maintenance += _maintenance_requirement(
            position.side, position.quantity, price, cost_model, spec, spot=spot, at=when
        )
    return AccountMargin(equity=equity, initial_margin=initial, maintenance_margin=maintenance)


def calc_available_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    at: TermsTime,
) -> float:
    """``calc_account_margin(...).available_margin``."""
    return calc_account_margin(
        cash,
        positions,
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        at=at,
    ).available_margin


def _project_close(
    cash: float,
    positions: dict[str, PositionState],
    symbol: str,
    quantity: float,
    price: float,
    cost_model: CostModel,
    *,
    spot: bool,
) -> float:
    """Close ``quantity`` of ``symbol`` at ``price`` on a projected book; return its cash."""
    from .executor import close_position, reduce_position

    position = positions[symbol]
    _, proceeds, fully_closed = close_position(
        position, price, cost_model, spot=spot, quantity=quantity
    )
    if fully_closed:
        del positions[symbol]
    else:
        reduce_position(position, quantity)
    return cash + proceeds


def _smallest_sufficient_quantity(
    state: AccountMargin,
    held: float,
    price: float,
    side: PositionSide,
    cost_model: CostModel,
    spec: MarginSpec | None,
    *,
    spot: bool,
    at: datetime,
) -> float:
    """Smallest quantity whose close at ``price`` lets equity cover ``state``'s required margin.

    Closing at the mark costs the quantity's exit costs, releases its
    initial requirement, and leaves the rest of the position's maintenance;
    the result is ``held`` when no close of this position suffices.

    The surplus this leaves is concave in the quantity, not monotone: under
    brackets each unit closed releases its bracket's maintenance rate, which
    falls as the position shrinks, so past some point exit costs outweigh
    what a close releases. The search climbs to that peak before bisecting,
    so a close that would suffice part way is not mistaken for none.
    """
    held_maintenance = _maintenance_requirement(
        side, held, price, cost_model, spec, spot=spot, at=at
    )

    def surplus_after(quantity: float) -> float:
        released = initial_requirement(side, quantity, price, cost_model, spec, spot=spot, at=at)
        left = _maintenance_requirement(
            side, held - quantity, price, cost_model, spec, spot=spot, at=at
        )
        equity = state.equity - cost_model.total_cost(price, quantity)
        return equity - max(
            state.initial_margin - released,
            state.maintenance_margin - held_maintenance + left,
        )

    high = held
    if surplus_after(held) < 0.0:
        low = 0.0
        for _ in range(_BISECTION_STEPS):
            left, right = low + (high - low) / 3.0, high - (high - low) / 3.0
            if surplus_after(left) < surplus_after(right):
                low = left
            else:
                high = right
        if surplus_after(high) < 0.0:
            return held
    low = 0.0
    for _ in range(_BISECTION_STEPS):
        middle = (low + high) / 2.0
        if surplus_after(middle) >= 0.0:
            high = middle
        else:
            low = middle
    return high


def evaluate_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    at: TermsTime,
    round_up_quantity: Callable[[str, float], float],
    in_margin_call: bool,
) -> MarginEvaluation:
    """Judge one equity point and size the reductions a margin call needs.

    ``prices`` are the marks the equity point records and ``at`` the time
    whose margin terms apply, or each symbol's. A call is met by
    reductions that restore equity to ``AccountMargin.required_margin``
    (initial margin, maintenance when larger) on a projected copy of the
    account, each close at its mark less estimated exit costs. Exits
    already queued count as closed (a queued full exit is never shrunk).
    Margin positions go first, worst unrealized PnL first, each by the
    smallest executable quantity that suffices; fully paid spot longs are
    sold, again worst first, only when every margin position is closed and
    projected cash is still negative. A projected equity at or below zero
    closes everything as a bankrupt account.

    ``round_up_quantity(symbol, quantity)`` gives the smallest executable
    quantity not below ``quantity``. A reduction that would leave less than
    an executable quantity closes the position instead, so no remainder is
    left that no order could close. The state is cleared at the first point
    where equity covers maintenance and no ``liquidation`` exit is queued.
    """

    def mark(symbol: str, _position: PositionState) -> float:
        return prices[symbol]

    account = calc_account_margin(
        cash,
        positions,
        get_price=mark,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        at=at,
    )
    if account.bankrupt:
        return MarginEvaluation(account=account, bankrupt=True)
    liquidation_queued = any(
        position.pending_market_exit_reason == REASON_LIQUIDATION for position in positions.values()
    )
    if not account.below_maintenance:
        return MarginEvaluation(
            account=account, in_margin_call=in_margin_call and liquidation_queued
        )

    projected = deepcopy(dict(positions))
    projected_cash = cash
    # A queued exit is already on its way out: project it first.
    closable: list[str] = []
    for symbol, position in list(projected.items()):
        reason = position.pending_market_exit_reason
        queued = position.pending_market_exit_quantity
        if reason is not None and (queued is None or queued >= position.quantity - EPSILON):
            projected_cash = _project_close(
                projected_cash,
                projected,
                symbol,
                position.quantity,
                prices[symbol],
                get_cost_model(symbol),
                spot=is_spot(symbol),
            )
            continue
        if reason is not None and queued is not None and queued > EPSILON:
            projected_cash = _project_close(
                projected_cash,
                projected,
                symbol,
                queued,
                prices[symbol],
                get_cost_model(symbol),
                spot=is_spot(symbol),
            )
        closable.append(symbol)

    def projected_account() -> AccountMargin:
        return calc_account_margin(
            projected_cash,
            projected,
            get_price=mark,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            at=at,
        )

    def unrealized(symbol: str) -> float:
        position = projected[symbol]
        direction = -1.0 if position.side == "short" else 1.0
        return (
            get_cost_model(symbol).calc_pnl(position.entry_price, prices[symbol], position.quantity)
            * direction
        )

    margin_symbols = sorted(
        (
            symbol
            for symbol in closable
            if not _is_fully_paid(projected[symbol].side, spot=is_spot(symbol))
        ),
        key=lambda symbol: (unrealized(symbol), symbol),
    )
    paid_symbols = sorted(
        (
            symbol
            for symbol in closable
            if _is_fully_paid(projected[symbol].side, spot=is_spot(symbol))
        ),
        key=lambda symbol: (unrealized(symbol), symbol),
    )
    reductions: dict[str, float] = {}
    for symbol in [*margin_symbols, *paid_symbols]:
        state = projected_account()
        if state.bankrupt:
            break
        if state.available_margin >= -_tolerance(state.required_margin):
            break
        position = projected[symbol]
        cost_model = get_cost_model(symbol)
        if position.quantity <= EPSILON:
            continue
        quantity = _smallest_sufficient_quantity(
            state,
            position.quantity,
            prices[symbol],
            position.side,
            cost_model,
            get_margin(symbol),
            spot=is_spot(symbol),
            at=_time_of(at, symbol),
        )
        quantity = min(
            round_up_quantity(symbol, max(quantity, _SMALLEST_REDUCTION)), position.quantity
        )
        if not _executable(round_up_quantity, symbol, position.quantity - quantity):
            quantity = position.quantity
        if quantity <= EPSILON:
            continue
        projected_cash = _project_close(
            projected_cash,
            projected,
            symbol,
            quantity,
            prices[symbol],
            cost_model,
            spot=is_spot(symbol),
        )
        reductions[symbol] = quantity
    if projected_account().bankrupt:
        return MarginEvaluation(account=account, bankrupt=True)
    return MarginEvaluation(
        account=account,
        reductions=reductions,
        in_margin_call=in_margin_call or bool(reductions),
    )


def _executable(
    round_up_quantity: Callable[[str, float], float], symbol: str, quantity: float
) -> bool:
    """Whether a remainder of ``quantity`` is nothing, or an order could close it."""
    if quantity <= EPSILON:
        return True
    return round_up_quantity(symbol, quantity) <= quantity + _tolerance(quantity)


def queue_margin_reductions(
    positions: Mapping[str, PositionState],
    reductions: Mapping[str, float],
) -> None:
    """Queue ``reductions`` as ``liquidation`` market exits on top of queued ones."""
    for symbol, quantity in reductions.items():
        position = positions[symbol]
        queued = (
            position.pending_market_exit_quantity
            if position.pending_market_exit_reason == REASON_LIQUIDATION
            else None
        )
        total = on_quantity_grid((queued or 0.0) + quantity, position.quantity_step)
        position.pending_market_exit_reason = REASON_LIQUIDATION
        position.pending_market_exit_quantity = (
            None if total >= position.quantity - EPSILON else total
        )


def count_closes_toward_call(
    positions: Mapping[str, PositionState],
    closed: Mapping[str, float],
    *,
    round_up_quantity: Callable[[str, float], float] | None,
) -> None:
    """Take what the strategy just closed of each symbol off its queued ``liquidation``.

    The strategy's close fills first on the bar, and meets the call as far
    as it goes: the position ends where the larger of the two reductions
    leaves it, not where both together would. A queued exit of the whole
    position takes whatever is left and stays as it is. A remainder too
    small for an order is rounded up to one that can fill, or to the whole
    position when the rest would be too small to close, as
    ``evaluate_margin`` sizes a reduction.
    """
    for symbol, quantity in closed.items():
        position = positions.get(symbol)
        if position is None or position.pending_market_exit_reason != REASON_LIQUIDATION:
            continue
        queued = position.pending_market_exit_quantity
        if queued is None:
            continue
        left = on_quantity_grid(queued - quantity, position.quantity_step)
        if left <= EPSILON:
            position.pending_market_exit_reason = None
            position.pending_market_exit_quantity = None
            continue
        if round_up_quantity is not None:
            left = min(round_up_quantity(symbol, left), position.quantity)
            if not _executable(round_up_quantity, symbol, position.quantity - left):
                left = position.quantity
        position.pending_market_exit_quantity = (
            None if left >= position.quantity - EPSILON else left
        )


def margin_call_detail(evaluation: MarginEvaluation) -> dict[str, object]:
    """The ``margin_call`` runtime event's detail for one evaluation."""
    account = evaluation.account
    return {
        "equity": account.equity,
        "initial_margin": account.initial_margin,
        "maintenance_margin": account.maintenance_margin,
        "reductions": [
            {"symbol": symbol, "quantity": quantity}
            for symbol, quantity in sorted(evaluation.reductions.items())
        ],
        "bankrupt": evaluation.bankrupt,
    }
