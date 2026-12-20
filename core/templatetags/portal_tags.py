from django import template
from django.utils import timezone

from core.money import (
    format_cad, format_cad_cents, format_cad_signed, format_percentage, from_cents,
)

register = template.Library()


@register.filter
def get_item(mapping, key):
    try:
        return mapping[key]
    except (KeyError, TypeError, IndexError):
        return 0


@register.filter
def cad_cents(value):
    if value is None:
        return 'Not entered'
    return format_cad_cents(value)


@register.filter
def cad_amount(value):
    if value is None:
        return 'Not calculated'
    return format_cad(value)


@register.filter
def cad_signed(value):
    if value is None:
        return 'Not calculated'
    return format_cad_signed(value)


@register.filter
def money(value):
    """Report-table amount: two decimals and a dollar sign, without 'CAD'."""
    if value is None:
        return '—'
    return f'${from_cents(value):,.2f}'


@register.filter
def money_signed(value):
    """Amount with the sign outside the dollar sign, e.g. -$1,000.00."""
    if value is None:
        return '—'
    amount = from_cents(value)
    if amount < 0:
        return f'-${abs(amount):,.2f}'
    return f'${amount:,.2f}'


@register.filter
def money_plain(value):
    """Plain two-decimal amount for editable input values (no currency symbol)."""
    if value is None:
        return ''
    return f'{from_cents(value):.2f}'


@register.filter
def percentage(value):
    if value is None:
        return 'Not entered'
    return f'{format_percentage(value)} %'


@register.filter
def display_or_default(value, default='Not entered'):
    if value is None or value == '':
        return default
    return value


@register.filter
def field_value(obj, name):
    """Read one whitelisted model attribute by name (for optional columns)."""
    return getattr(obj, name, None)


@register.simple_tag
def today():
    return timezone.localdate().strftime('%b %-d, %Y') if hasattr(timezone, 'localdate') else ''


@register.filter
def unique_messages(messages):
    """Remove duplicate flash messages while preserving order."""
    seen = set()
    result = []
    for message in messages:
        key = str(message)
        if key in seen:
            continue
        seen.add(key)
        result.append(message)
    return result


@register.filter
def signed_percentage(value):
    if value is None:
        return '—'
    from decimal import Decimal
    amount = Decimal(str(value))
    if amount > 0:
        return f'+{format_percentage(amount)}%'
    return f'{format_percentage(amount)}%'
