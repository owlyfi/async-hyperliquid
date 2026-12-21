"""Decimal price and size rounding that follows Hyperliquid's tick rules.

A valid price is either an integer, or has at most five significant figures and
at most ``MAX_DECIMALS - szDecimals`` decimal places, where ``MAX_DECIMALS`` is
6 for perpetuals and 8 for spot. A valid size has at most ``szDecimals``
decimal places.

These functions never round implicitly: the caller picks ``RoundingMode.DOWN``,
``RoundingMode.UP`` or ``RoundingMode.NEAREST`` (ties to even). The result is
the closest valid value in that direction, returned without trailing zeros.
Format it for the wire with ``format(value, "f")``.

They do not change what ``place_orders`` and the other order methods do; those
keep their own float rounding to nearest.

They do not apply to outcome markets (``#`` coins), whose prices use a fixed
five-decimal grid in ``[0.00001, 0.99999]``; ``round_price`` would give, for
example, ``0.000012`` where an outcome order is encoded as ``0.00001``.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from enum import StrEnum


__all__ = ["RoundingMode", "round_price", "round_size"]

_PERP_MAX_DECIMALS = 6
_SPOT_MAX_DECIMALS = 8
_SIGNIFICANT_FIGURES = 5


class RoundingMode(StrEnum):
    """Direction in which a value is moved onto the venue's grid."""

    DOWN = "down"
    UP = "up"
    NEAREST = "nearest"


_DECIMAL_ROUNDING = {
    RoundingMode.DOWN: ROUND_FLOOR,
    RoundingMode.UP: ROUND_CEILING,
    RoundingMode.NEAREST: ROUND_HALF_EVEN,
}


def _require_decimal(value: Decimal, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _require_decimals(sz_decimals: int) -> None:
    if type(sz_decimals) is not int or sz_decimals < 0:
        raise ValueError("sz_decimals must be a non-negative integer")


def _strip(value: Decimal) -> Decimal:
    if value == value.to_integral_value():
        return value.quantize(Decimal(1))
    return value.normalize()


def round_size(
    size: Decimal, *, sz_decimals: int, mode: RoundingMode = RoundingMode.NEAREST
) -> Decimal:
    """Round a non-negative order size to ``sz_decimals`` decimal places.

    Zero stays zero. A positive size that rounds to zero raises ``ValueError``,
    because the venue would reject it.
    """
    value = _require_decimal(size, "size")
    _require_decimals(sz_decimals)
    if value < 0:
        raise ValueError("size must not be negative")
    if value == 0:
        return Decimal(0)
    rounded = value.quantize(
        Decimal(1).scaleb(-sz_decimals), rounding=_DECIMAL_ROUNDING[mode]
    )
    if rounded == 0:
        raise ValueError("size is below market precision")
    return _strip(rounded)


def round_price(
    price: Decimal,
    *,
    sz_decimals: int,
    is_spot: bool = False,
    mode: RoundingMode = RoundingMode.NEAREST,
) -> Decimal:
    """Round a positive perpetual or spot price to a valid tick in ``mode``.

    Not for outcome markets; see the module documentation.

    Integers are always valid and returned unchanged. Otherwise the tick is
    the coarser of five significant figures and ``6 - sz_decimals`` decimals
    (``8 - sz_decimals`` for spot); at or above 10,000 every valid price is an
    integer. A price that rounds to zero raises ``ValueError``.
    """
    value = _require_decimal(price, "price")
    _require_decimals(sz_decimals)
    if value <= 0:
        raise ValueError("price must be greater than zero")
    if value == value.to_integral_value():
        return _strip(value)

    max_decimals = (_SPOT_MAX_DECIMALS if is_spot else _PERP_MAX_DECIMALS) - sz_decimals
    # adjusted() is the exponent of the leading digit: 1234.5 -> 3, 0.012 -> -2.
    significant_exponent = value.adjusted() - (_SIGNIFICANT_FIGURES - 1)
    exponent = min(0, max(significant_exponent, -max_decimals))
    rounded = value.quantize(
        Decimal(1).scaleb(exponent), rounding=_DECIMAL_ROUNDING[mode]
    )
    if rounded <= 0:
        raise ValueError("price is below market precision")
    return _strip(rounded)
