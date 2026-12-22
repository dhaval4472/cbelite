from django import template
from django.utils import timezone
from django.utils.html import format_html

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
def trust_particulars_display(row):
    """Render ledger wording with literal labels and escaped user values."""
    if not isinstance(row, dict):
        return ''
    fallback = (
        row.get('particulars')
        if row.get('particulars') is not None
        else row.get('ledger_description', '')
    )
    kind = row.get('particulars_kind')
    if kind not in {'listing_brokerage', 'seller_lawyer'}:
        return fallback or ''
    entry = row.get('entry')
    payee = getattr(entry, 'paid_to', '') or 'payee'
    reference = getattr(entry, 'reference', '') or ''
    reference_text = f' ({reference})' if reference else ''
    if kind == 'listing_brokerage':
        return format_html(
            'Deposit transferred to Listing Brokerage — {}{}',
            payee, reference_text,
        )
    return format_html(
        "Deposit transferred to Seller's Lawyer — {}{}",
        payee, reference_text,
    )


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
def money_abs(value):
    """Absolute amount formatted as currency (used for debit columns)."""
    if value is None:
        return '—'
    return f'${abs(from_cents(value)):,.2f}'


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


@register.filter
def short_ago(value):
    """Compact relative label such as '1 h ago' for dashboard submission lists."""
    if not value:
        return ''
    from django.utils import timezone

    now = timezone.now()
    delta = now - value
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return 'Just now'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes} min ago'
    hours = minutes // 60
    if hours < 24:
        return f'{hours} h ago'
    days = hours // 24
    if days < 14:
        return f'{days} d ago'
    weeks = days // 7
    if weeks < 8:
        return f'{weeks} w ago'
    return timezone.localtime(value).strftime('%b %-d, %Y')
