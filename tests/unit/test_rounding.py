"""Public Decimal rounding against the venue rules and the private helpers."""

from decimal import ROUND_HALF_EVEN, Decimal
import random

import pytest

from async_hyperliquid._internal.encoding import _normalize_price, _normalize_size
from async_hyperliquid.rounding import RoundingMode, round_price, round_size


DOWN, UP, NEAREST = RoundingMode.DOWN, RoundingMode.UP, RoundingMode.NEAREST


def _price(value: str, sz_decimals: int = 0, *, is_spot: bool = False) -> list[str]:
    return [
        format(
            round_price(
                Decimal(value), sz_decimals=sz_decimals, is_spot=is_spot, mode=m
            ),
            "f",
        )
        for m in (DOWN, UP, NEAREST)
    ]


@pytest.mark.parametrize(
    ("value", "sz_decimals", "expected"),
    [
        # Five significant figures bind (perp, szDecimals=0 -> 6 decimals).
        ("1.23456", 0, ["1.2345", "1.2346", "1.2346"]),
        ("1.23454", 0, ["1.2345", "1.2346", "1.2345"]),
        ("0.0123456", 0, ["0.012345", "0.012346", "0.012346"]),
        # The decimal limit binds (szDecimals=4 -> 2 decimals).
        ("12.3456", 4, ["12.34", "12.35", "12.35"]),
        # Already on the grid: every direction keeps it.
        ("1.2345", 0, ["1.2345", "1.2345", "1.2345"]),
        ("12.34", 4, ["12.34", "12.34", "12.34"]),
        # Crossing a power of ten.
        ("9.99995", 0, ["9.9999", "10", "10"]),
        ("0.0999999", 0, ["0.099999", "0.1", "0.1"]),
        ("1.00001", 0, ["1", "1.0001", "1"]),
        # At or above 10,000 only integers are valid.
        ("12345.6", 0, ["12345", "12346", "12346"]),
        ("99999.5", 0, ["99999", "100000", "100000"]),
        ("123456.7", 0, ["123456", "123457", "123457"]),
    ],
)
def test_round_price_boundaries_for_each_direction(
    value: str, sz_decimals: int, expected: list[str]
) -> None:
    """Each mode lands on the closest valid tick in its direction."""
    assert _price(value, sz_decimals) == expected


def test_round_price_below_the_first_tick_only_rounds_up() -> None:
    """Below the smallest tick, DOWN and NEAREST would give zero and raise."""
    value = Decimal("0.0049")
    for mode in (DOWN, NEAREST):
        with pytest.raises(ValueError, match="below market precision"):
            round_price(value, sz_decimals=4, mode=mode)
    assert round_price(value, sz_decimals=4, mode=UP) == Decimal("0.01")


def test_round_price_uses_the_spot_decimal_limit() -> None:
    """Spot allows 8 - szDecimals decimals instead of 6 - szDecimals."""
    assert _price("0.000123456", 2) == ["0.0001", "0.0002", "0.0001"]
    assert _price("0.000123456", 2, is_spot=True) == [
        "0.000123",
        "0.000124",
        "0.000123",
    ]


@pytest.mark.parametrize("value", ["1", "7", "95000", "123456789", "100.000", "5E+3"])
def test_round_price_keeps_integers_in_every_direction(value: str) -> None:
    """Integers are always valid prices, whatever their significant figures."""
    expected = format(Decimal(value).quantize(Decimal(1)), "f")
    assert _price(value, 5) == [expected] * 3


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1.50000", "1.5"), ("100.000", "100"), ("0.0012300", "0.00123")],
)
def test_round_price_strips_trailing_zeros(value: str, expected: str) -> None:
    """Results carry no trailing zeros and no exponent once formatted."""
    result = round_price(Decimal(value), sz_decimals=0)
    assert format(result, "f") == expected
    assert str(result) == expected


def test_round_price_nearest_ties_to_even() -> None:
    """NEAREST breaks exact ties toward the even tick."""
    assert round_price(Decimal("1.00005"), sz_decimals=0) == Decimal("1")
    assert round_price(Decimal("1.00015"), sz_decimals=0) == Decimal("1.0002")


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "-0.0"])
def test_round_price_rejects_non_positive_or_non_finite(value: str) -> None:
    """Prices must be finite and greater than zero."""
    with pytest.raises(ValueError):
        round_price(Decimal(value), sz_decimals=0)


def test_rounding_requires_decimal_inputs() -> None:
    """Floats are rejected so binary rounding error cannot leak in."""
    with pytest.raises(TypeError):
        round_price(1.5, sz_decimals=0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        round_size(1.5, sz_decimals=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="sz_decimals"):
        round_size(Decimal(1), sz_decimals=-1)


@pytest.mark.parametrize(
    ("value", "sz_decimals", "expected"),
    [
        ("0.123456", 3, ["0.123", "0.124", "0.123"]),
        ("0.1235", 3, ["0.123", "0.124", "0.124"]),
        ("0.1245", 3, ["0.124", "0.125", "0.124"]),
        ("2.5", 0, ["2", "3", "2"]),
        ("3.5", 0, ["3", "4", "4"]),
        ("5", 0, ["5", "5", "5"]),
        ("1.2300", 4, ["1.23", "1.23", "1.23"]),
        ("1000", 2, ["1000", "1000", "1000"]),
    ],
)
def test_round_size_boundaries_for_each_direction(
    value: str, sz_decimals: int, expected: list[str]
) -> None:
    """Sizes round to szDecimals places; NEAREST ties to even."""
    assert [
        str(round_size(Decimal(value), sz_decimals=sz_decimals, mode=m))
        for m in (DOWN, UP, NEAREST)
    ] == expected


def test_round_size_zero_and_precision_errors() -> None:
    """Zero stays zero; negatives and sizes that vanish are rejected."""
    assert round_size(Decimal("0.000"), sz_decimals=2) == 0
    with pytest.raises(ValueError, match="negative"):
        round_size(Decimal("-0.1"), sz_decimals=2)
    with pytest.raises(ValueError, match="below market precision"):
        round_size(Decimal("0.004"), sz_decimals=2, mode=DOWN)
    assert round_size(Decimal("0.004"), sz_decimals=2, mode=UP) == Decimal("0.01")


# Agreement with the private float helpers used by place_orders.


def _is_tie(value: Decimal, exponent: int) -> bool:
    quantum = Decimal(1).scaleb(exponent)
    remainder = (value / quantum) % 1
    return abs(remainder - Decimal("0.5")) < Decimal("1e-9")


def _private_price_is_unambiguous(value: Decimal, max_decimals: int) -> bool:
    """True when float rounding cannot differ from exact rounding.

    The private helper rounds to five significant figures and then to
    ``max_decimals`` in binary floating point; near a tie at either step the
    two may legitimately disagree, and above 99,999.5 it keeps a coarser
    five-significant-figure grid than the venue requires.
    """
    if value >= 10_000:
        return value < Decimal("99999.5") and not _is_tie(value, 0)
    significant = value.adjusted() - 4
    if _is_tie(value, significant) or _is_tie(value, -max_decimals):
        return False
    five = value.quantize(Decimal(1).scaleb(significant), rounding=ROUND_HALF_EVEN)
    return not _is_tie(five, -max_decimals)


def _sample_prices() -> list[tuple[Decimal, int, bool]]:
    rng = random.Random(20261221)
    cases: list[tuple[Decimal, int, bool]] = []
    while len(cases) < 400:
        is_spot = rng.random() < 0.3
        sz_decimals = rng.randint(0, 5)
        digits = rng.randint(1, 9)
        exponent = rng.randint(-8, 5)
        value = Decimal(rng.randint(1, 10**digits - 1)).scaleb(exponent - digits + 1)
        max_decimals = (8 if is_spot else 6) - sz_decimals
        if value <= 0 or not _private_price_is_unambiguous(value, max_decimals):
            continue
        if value.quantize(Decimal(1).scaleb(-max_decimals)) == 0:
            continue  # below precision: both reject, checked separately
        cases.append((value, sz_decimals, is_spot))
    return cases


@pytest.mark.parametrize(("value", "sz_decimals", "is_spot"), _sample_prices())
def test_round_price_nearest_agrees_with_the_private_helper(
    value: Decimal, sz_decimals: int, is_spot: bool
) -> None:
    """Where the float helper is unambiguous, both give the same price."""
    max_decimals = (8 if is_spot else 6) - sz_decimals
    private = _normalize_price(
        float(value), max_decimals=max_decimals, is_outcome=False
    )
    public = round_price(value, sz_decimals=sz_decimals, is_spot=is_spot)
    assert Decimal(repr(private)) == public


@pytest.mark.parametrize(
    "value", ["1", "95000", "123456", "100000000", "1.5", "0.25", "4321.5"]
)
def test_round_price_agrees_on_integers_and_short_values(value: str) -> None:
    """Values already on the grid are unchanged by both."""
    private = _normalize_price(float(value), max_decimals=6, is_outcome=False)
    assert Decimal(repr(private)) == round_price(Decimal(value), sz_decimals=0)


def _sample_sizes() -> list[tuple[Decimal, int]]:
    rng = random.Random(1221)
    cases: list[tuple[Decimal, int]] = []
    while len(cases) < 300:
        sz_decimals = rng.randint(0, 6)
        value = Decimal(rng.randint(1, 10**9)).scaleb(-rng.randint(0, 9))
        if _is_tie(value, -sz_decimals):
            continue
        if value.quantize(Decimal(1).scaleb(-sz_decimals)) == 0:
            continue
        cases.append((value, sz_decimals))
    return cases


@pytest.mark.parametrize(("value", "sz_decimals"), _sample_sizes())
def test_round_size_nearest_agrees_with_the_private_helper(
    value: Decimal, sz_decimals: int
) -> None:
    """Away from ties, both round a size to the same value."""
    private = _normalize_size(float(value), sz_decimals)
    assert Decimal(repr(private)) == round_size(value, sz_decimals=sz_decimals)


def test_both_reject_a_price_below_precision() -> None:
    """A positive price that rounds to zero is an error in both."""
    with pytest.raises(ValueError, match="below market precision"):
        _normalize_price(0.0000001, max_decimals=6, is_outcome=False)
    with pytest.raises(ValueError, match="below market precision"):
        round_price(Decimal("0.0000001"), sz_decimals=0)


def test_round_price_does_not_apply_to_outcome_markets() -> None:
    """Outcome prices use a fixed 5-decimal grid that round_price ignores.

    This is the documented limitation: for 0.0000123 the perpetual rule keeps
    five significant figures (0.000012), while an outcome order is encoded
    on the outcome grid (0.00001).
    """
    perp = round_price(Decimal("0.0000123"), sz_decimals=0)
    outcome = _normalize_price(0.0000123, max_decimals=6, is_outcome=True)

    assert perp == Decimal("0.000012")
    assert Decimal(repr(outcome)) == Decimal("0.00001")
    assert perp != Decimal(repr(outcome))
