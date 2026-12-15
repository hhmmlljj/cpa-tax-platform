"""Money helpers. All amounts are Decimal; floats are never used for money."""

from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
CENT = Decimal("0.01")


def D(value) -> Decimal:
    """Convert int, str or Decimal to Decimal. Floats go through str() so
    YAML values such as 0.062 become exactly Decimal('0.062')."""
    if value is None:
        raise ValueError("None is not a money amount")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def cents(value) -> Decimal:
    """Round to whole cents, half up (the IRS rounding convention)."""
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def clamp0(value: Decimal) -> Decimal:
    return value if value > ZERO else ZERO
