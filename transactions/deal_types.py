"""Shared dynamic Deal Type helpers.

Stable internal keys remain in the existing transaction string fields; visible
names, active status and office-only visibility come from DealType rows.
"""
from django.utils.text import slugify

from transactions.models import DealType


def available_deal_types(include_office_only=True, existing_key='', active_only=True):
    qs = DealType.objects.all()
    if active_only:
        qs = qs.filter(is_active=True)
    if not include_office_only:
        qs = qs.filter(office_only=False)
    rows = list(qs.order_by('pk'))
    if existing_key and not any(row.key == existing_key for row in rows):
        current = DealType.objects.filter(key=existing_key).first()
        if current is not None:
            rows.append(current)
    return rows


def deal_type_form_choices(include_office_only=True, existing_key=''):
    choices = []
    for row in available_deal_types(
        include_office_only=include_office_only, existing_key=existing_key,
    ):
        label = row.name + ('' if row.is_active else ' (archived)')
        choices.append((row.key, label))
    return choices


def allowed_deal_type_keys(include_office_only=True, existing_key=''):
    keys = {
        row.key for row in available_deal_types(
            include_office_only=include_office_only, existing_key='',
        )
    }
    if existing_key:
        keys.add(existing_key)
    return keys


def deal_type_filter_choices(agent_mode=False, include_archived=True):
    qs = DealType.objects.all()
    if agent_mode:
        qs = qs.filter(office_only=False)
    if not include_archived:
        qs = qs.filter(is_active=True)
    rows = qs.order_by('pk')
    return [
        (row.key, row.name + ('' if row.is_active else ' (archived)'))
        for row in rows
    ]


def default_deal_type_key():
    """The existing default resale key only while it is an active Deal Type."""
    if DealType.objects.filter(key='resale', is_active=True).exists():
        return 'resale'
    return ''


def active_deal_type(key):
    return DealType.objects.filter(key=key, is_active=True).first()


def unique_deal_type_key(name, exclude_pk=None):
    base = slugify(name or '').replace('-', '_') or 'deal_type'
    base = base[:15]
    qs = DealType.objects.all()
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    candidate = base
    suffix = 2
    while qs.filter(key=candidate).exists():
        tail = f'_{suffix}'
        candidate = base[:15 - len(tail)] + tail
        suffix += 1
    return candidate
