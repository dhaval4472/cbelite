"""Exact money helpers.

All authoritative values are stored as integer cents. Decimal is used for
input, percentages and display. Never use binary floats for money here.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENT = Decimal('0.01')
ZERO = Decimal('0.00')


def to_cents(value) -> int:
    """Convert a Decimal/int/str amount to integer minor units (cents)."""
    return int(Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP) * 100)


def from_cents(value) -> Decimal:
    """Convert integer cents to a two-place Decimal."""
    return (Decimal(int(value or 0)) / 100).quantize(CENT, rounding=ROUND_HALF_UP)


def round_money(value) -> Decimal:
    """Documented rounding policy: ROUND_HALF_UP to two decimals."""
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def apply_percentage(base, percentage) -> Decimal:
    """Return base * percentage / 100, rounded with the documented policy."""
    return round_money(Decimal(base) * Decimal(percentage) / Decimal('100'))


def format_cad(value) -> str:
    """Display format used across the portal, e.g. $10,000.00 CAD."""
    return f"${from_cents(value) if isinstance(value, int) else round_money(value):,.2f} CAD"


def format_cad_cents(cents) -> str:
    return format_cad(from_cents(cents))


def format_cad_signed(value) -> str:
    """CAD display with a leading minus sign, e.g. -$1,000.00 CAD."""
    amount = from_cents(value) if isinstance(value, int) else round_money(value)
    if amount < 0:
        return f'-${abs(amount):,.2f} CAD'
    return f'${amount:,.2f} CAD'


def format_percentage(value) -> str:
    """Display a percentage without trailing zeros, e.g. 13.500 -> 13.5."""
    try:
        return format(Decimal(str(value)).normalize(), 'f')
    except (InvalidOperation, TypeError, ValueError):
        return '' if value is None else str(value)
