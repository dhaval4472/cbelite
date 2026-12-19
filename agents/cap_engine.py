"""Canonical commission-cap engine for the Dec 2026 client specification.

This is the single calculation service used by the opt-in live mode
(``BusinessConfig.cap_trigger_mode == 'condition_or_offer'``), billing
preview, payout Push, statements and reports.  Legacy ``CapContribution`` /
``FileCapPosting`` history remains untouched and continues to work when the
configuration has not been activated.

All authoritative money is integer cents and percentages/GST use Decimal with
the project's ROUND_HALF_UP helpers.  No display or JavaScript code owns a
competing calculation.
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from agents.models import (
    AgentProfile, CapDealOverride, CapLedgerEntry, CapObligation,
    CapObligationSettlement, CapPayoutReceipt, CapPlanPeriod,
    CommissionPlanHistory, LegacyCapReconciliation,
)
from core.models import AuditLog, BusinessConfig
from core.money import (
    apply_percentage, format_cad_cents, from_cents, round_money, to_cents,
)

DEADLINE_FIELDS = (
    'mortgage_condition_date', 'inspection_condition_date',
    'lawyer_condition_date', 'other_condition_date',
)
CAP_SPEC_TRIGGER_MODE = 'condition_or_offer'
DEFAULT_GST_RATE = Decimal('0.0500')


def cap_spec_enabled(config=None):
    """True only for the controlled live cap-spec activation value.

    ``unconfirmed`` and ``billing_push`` remain explicit legacy-compatible
    modes and never silently drive a new-mode settlement.
    """
    config = config or BusinessConfig.get_singleton()
    return config.cap_trigger_mode == CAP_SPEC_TRIGGER_MODE


def _config():
    return BusinessConfig.get_singleton()


def _json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    return str(value)


def _period_end_for_start(start):
    return date(start.year, 12, 31)


def _period_range(period):
    if isinstance(period, dict):
        start = period.get('effective_from')
        end = period.get('effective_to') or _period_end_for_start(start)
        return start, end
    start = period.effective_from
    end = period.effective_to or _period_end_for_start(start)
    return start, end


def _period_value(period, key):
    if isinstance(period, dict):
        return period.get(key)
    return getattr(period, key, None)


def _period_snapshot(period):
    if period is None:
        return {}
    start, end = _period_range(period)
    requested = _period_value(period, 'requested_on')
    return {
        'plan': _period_value(period, 'plan'),
        'split_percentage': (
            str(_period_value(period, 'split_percentage'))
            if _period_value(period, 'split_percentage') is not None else None
        ),
        'fixed_fee_cents': int(_period_value(period, 'fixed_fee_cents') or 0),
        'annual_cap_cents': int(_period_value(period, 'annual_cap_cents') or 0),
        'fee_after_cap_cents': int(_period_value(period, 'fee_after_cap_cents') or 0),
        'gst_rate': str(
            _period_value(period, 'gst_rate')
            if _period_value(period, 'gst_rate') is not None else DEFAULT_GST_RATE
        ),
        'effective_from': start.isoformat() if start else '',
        'effective_to': end.isoformat() if end else '',
        'requested_on': requested.isoformat() if requested else '',
        'change_reason': _period_value(period, 'change_reason') or '',
    }


def _gst_rate_for(period):
    value = _period_value(period, 'gst_rate')
    if value is None:
        return DEFAULT_GST_RATE
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return DEFAULT_GST_RATE


def _validate_terms(plan, split_percentage, fixed_fee_cents, annual_cap_cents,
                    fee_after_cap_cents, gst_rate):
    if plan not in dict(AgentProfile.PLAN_CHOICES):
        raise ValueError('Unknown plan type.')
    if split_percentage is not None:
        try:
            split_percentage = Decimal(str(split_percentage))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError('Enter a valid split percentage.') from exc
        if not split_percentage.is_finite() or split_percentage < 0 or split_percentage > 100:
            raise ValueError('Split percentage must be between 0 and 100.')
    if plan == 'split' and split_percentage is None:
        raise ValueError('A split percentage is required for a Split plan.')
    for label, amount in (
        ('Fixed fee', fixed_fee_cents),
        ('Annual cap', annual_cap_cents),
        ('Fee after cap', fee_after_cap_cents),
    ):
        if amount is None:
            raise ValueError(f'{label} is required (use an explicit zero if intended).')
        try:
            amount = int(amount)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{label} must be a valid amount.') from exc
        if amount < 0:
            raise ValueError(f'{label} cannot be negative.')
    if plan == 'fixed' and fixed_fee_cents is None:
        raise ValueError('A fixed fee is required for a Fixed plan.')
    if gst_rate is None:
        gst_rate = _config().gst_rate
    try:
        gst_rate = Decimal(str(gst_rate))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Enter a valid GST rate.') from exc
    if not gst_rate.is_finite() or gst_rate < 0 or gst_rate > 1:
        raise ValueError('GST rate must be between 0 and 1 (for example 0.05 for 5%).')
    return split_percentage, gst_rate


def _overlap_error(agent, effective_from, effective_to, *, exclude_pk=None):
    query = CapPlanPeriod.objects.filter(agent=agent)
    if exclude_pk:
        query = query.exclude(pk=exclude_pk)
    for existing in query:
        existing_end = existing.effective_to or _period_end_for_start(existing.effective_from)
        if not (effective_to < existing.effective_from or effective_from > existing_end):
            raise ValueError(
                'This plan period overlaps an existing period '
                f'({existing.effective_from} – {existing_end}). Review prior and '
                'scheduled plan terms before scheduling another change.'
            )


def create_plan_period(agent, *, plan, effective_from, split_percentage=None,
                       fixed_fee_cents=0, annual_cap_cents=1_000_000,
                       fee_after_cap_cents=25_000, gst_rate=None,
                       effective_to=None, requested_on=None, change_reason='',
                       source_key='', actor=None):
    """Create one validated plan/cap period (dates and money in cents)."""
    if effective_from is None:
        raise ValueError('A plan effective start date is required.')
    split_percentage, gst_rate = _validate_terms(
        plan, split_percentage, fixed_fee_cents, annual_cap_cents,
        fee_after_cap_cents, gst_rate,
    )
    if effective_to is None:
        effective_to = _period_end_for_start(effective_from)
    if effective_to < effective_from:
        raise ValueError('Plan period end cannot be before its start.')
    if effective_to > _period_end_for_start(effective_from):
        raise ValueError(
            'A commission cap plan period must end by December 31 of its start year.'
        )
    _overlap_error(agent, effective_from, effective_to)
    period = CapPlanPeriod.objects.create(
        agent=agent,
        plan=plan,
        split_percentage=split_percentage,
        fixed_fee_cents=int(fixed_fee_cents or 0),
        annual_cap_cents=int(annual_cap_cents or 0),
        fee_after_cap_cents=int(fee_after_cap_cents or 0),
        gst_rate=gst_rate,
        effective_from=effective_from,
        effective_to=effective_to,
        requested_on=requested_on,
        change_reason=(change_reason or '').strip(),
        source_key=(source_key or '').strip(),
        created_by=actor,
    )
    AuditLog.record(
        actor, 'Commission plan period created', 'CapPlanPeriod', period.pk,
        f'{agent.full_name}: {period.get_plan_display()} {effective_from} – '
        f'{effective_to}; cap {format_cad_cents(period.annual_cap_cents)}, '
        f'fee {format_cad_cents(period.fee_after_cap_cents)}, '
        f'GST {period.gst_rate}.',
    )
    return period


def plan_change_effective_date(requested_date):
    """Spec: the new plan starts on the 1st of the month after the request.

    A request on day one is interpreted literally as next month too.  An
    explicitly scheduled effective date is stored separately and never passed
    through this function a second time.
    """
    if requested_date.month == 12:
        return date(requested_date.year + 1, 1, 1)
    return date(requested_date.year, requested_date.month + 1, 1)


def preview_plan_change(agent, requested_date, *, plan, split_percentage=None,
                        fixed_fee_cents=0, annual_cap_cents=1_000_000,
                        fee_after_cap_cents=25_000, gst_rate=None,
                        effective_from=None, requested_on=None):
    """Read-only preview of a scheduled plan change and fresh cap boundary."""
    if effective_from is not None:
        scheduled_from = effective_from
        request_date = requested_on or requested_date or timezone.localdate()
    else:
        scheduled_from = plan_change_effective_date(requested_date)
        request_date = requested_on or requested_date
    try:
        split_percentage, gst_rate = _validate_terms(
            plan, split_percentage, fixed_fee_cents, annual_cap_cents,
            fee_after_cap_cents, gst_rate,
        )
        term_error = ''
    except ValueError as exc:
        term_error = str(exc)
        if gst_rate is None:
            gst_rate = _config().gst_rate
    scheduled_to = _period_end_for_start(scheduled_from)
    if scheduled_from.day != 1:
        term_error = 'A scheduled effective date must be the 1st of a month.'
        error = term_error
    else:
        error = term_error
    previous = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__lt=scheduled_from,
    ).order_by('-effective_from').first()
    previous_end = None
    if previous is not None:
        previous_end = min(
            previous.effective_to or _period_end_for_start(previous.effective_from),
            scheduled_from - timedelta(days=1),
        )
    existing_same = CapPlanPeriod.objects.filter(
        agent=agent, effective_from=scheduled_from,
    ).first()
    error = term_error
    if not error:
        if previous is None or previous_end is None or previous_end < scheduled_from - timedelta(days=1):
            error = (
                'There is a plan coverage gap before the scheduled start. '
                'Schedule changes from an existing period or confirm opening terms first.'
            )
    if not error:
        overlapping = []
        for period in CapPlanPeriod.objects.filter(agent=agent).exclude(
            effective_from=scheduled_from,
        ):
            if previous is not None and period.pk == previous.pk:
                # The prior period is shortened to the day before the new start.
                continue
            period_end = period.effective_to or _period_end_for_start(period.effective_from)
            if not (scheduled_to < period.effective_from or scheduled_from > period_end):
                overlapping.append(period)
        if overlapping:
            error = (
                'The scheduled period would overlap another plan period. '
                'Review prior and scheduled terms.'
            )
        if existing_same is not None and (
            CapLedgerEntry.objects.filter(agent=agent, plan_period=existing_same).exists()
            or CapLedgerEntry.objects.filter(
                agent=agent, cap_period_start=scheduled_from,
                cap_period_end=existing_same.effective_to
                or _period_end_for_start(scheduled_from),
            ).exists()
        ):
            error = 'That future plan period already has posted ledger entries and cannot be rewritten.'
    return {
        'agent': agent,
        'requested_on': request_date,
        'effective_from': scheduled_from,
        'effective_to': scheduled_to,
        'previous': previous,
        'previous_effective_to': previous_end,
        'existing_same_period': existing_same,
        'is_revision': existing_same is not None,
        'plan': plan,
        'split_percentage': split_percentage,
        'fixed_fee_cents': int(fixed_fee_cents or 0),
        'annual_cap_cents': int(annual_cap_cents or 0),
        'fee_after_cap_cents': int(fee_after_cap_cents or 0),
        'gst_rate': gst_rate,
        'fresh_cap_cents': int(annual_cap_cents or 0),
        'error': error,
        'can_schedule': not error,
    }


def change_plan(agent, requested_date, *, plan, split_percentage=None,
                fixed_fee_cents=0, annual_cap_cents=1_000_000,
                fee_after_cap_cents=25_000, gst_rate=None, actor=None,
                effective_from=None, requested_on=None, reason=''):
    """Schedule or revise one plan change with an audited boundary.

    ``requested_date`` is the request date; ``effective_from`` is an explicit
    already-scheduled date.  Passing an explicit effective_from avoids shifting
    it twice and stores requested_on separately.
    """
    if effective_from is not None:
        scheduled_from = effective_from
        request_date = requested_on or requested_date or timezone.localdate()
    else:
        if requested_date is None:
            raise ValueError('A request date is required to schedule a plan change.')
        scheduled_from = plan_change_effective_date(requested_date)
        request_date = requested_on or requested_date
    if scheduled_from.day != 1:
        raise ValueError('A scheduled effective date must be the 1st of a month.')
    split_percentage, gst_rate = _validate_terms(
        plan, split_percentage, fixed_fee_cents, annual_cap_cents,
        fee_after_cap_cents, gst_rate,
    )
    effective_to = _period_end_for_start(scheduled_from)
    reason = (reason or '').strip()
    with transaction.atomic():
        existing_same = CapPlanPeriod.objects.select_for_update().filter(
            agent=agent, effective_from=scheduled_from,
        ).first()
        if existing_same is not None:
            if (
                CapLedgerEntry.objects.filter(agent=agent, plan_period=existing_same).exists()
                or CapLedgerEntry.objects.filter(
                    agent=agent,
                    cap_period_start=existing_same.effective_from,
                    cap_period_end=existing_same.effective_to or effective_to,
                ).exists()
            ):
                raise ValueError(
                    'That plan period already has posted ledger entries. '
                    'Preserve posted history and review the change manually.'
                )
            old_summary = _period_snapshot(existing_same)
            existing_same.plan = plan
            existing_same.split_percentage = split_percentage
            existing_same.fixed_fee_cents = int(fixed_fee_cents or 0)
            existing_same.annual_cap_cents = int(annual_cap_cents or 0)
            existing_same.fee_after_cap_cents = int(fee_after_cap_cents or 0)
            existing_same.gst_rate = gst_rate
            existing_same.effective_to = effective_to
            existing_same.requested_on = request_date
            existing_same.change_reason = reason or existing_same.change_reason
            existing_same.created_by = actor or existing_same.created_by
            existing_same.save()
            AuditLog.record(
                actor, 'Commission plan change revised', 'CapPlanPeriod',
                existing_same.pk,
                f'{agent.full_name}: scheduled {scheduled_from} revised from '
                f'{old_summary.get("plan")} {old_summary.get("split_percentage")} / '
                f'{old_summary.get("fixed_fee_cents")} cents to {plan} '
                f'{split_percentage} / {int(fixed_fee_cents or 0)} cents; '
                f'requested {request_date}; fresh cap {format_cad_cents(annual_cap_cents)} '
                f'through {effective_to}; reason: {reason or "not provided"}.',
            )
            return existing_same

        # A future period starting inside the new period would overlap it.
        later_overlap = [
            period for period in CapPlanPeriod.objects.filter(
                agent=agent, effective_from__gt=scheduled_from,
            ) if period.effective_from <= effective_to
        ]
        if later_overlap:
            raise ValueError(
                'A later scheduled plan period overlaps the proposed period. '
                'Review prior and scheduled terms before scheduling another change.'
            )
        previous = CapPlanPeriod.objects.select_for_update().filter(
            agent=agent, effective_from__lt=scheduled_from,
        ).order_by('-effective_from').first()
        old_snapshot = _period_snapshot(previous) if previous is not None else {}
        if previous is not None and (
            previous.plan == plan
            and previous.split_percentage == split_percentage
            and int(previous.fixed_fee_cents or 0) == int(fixed_fee_cents or 0)
            and int(previous.annual_cap_cents or 0) == int(annual_cap_cents or 0)
            and int(previous.fee_after_cap_cents or 0) == int(fee_after_cap_cents or 0)
            and Decimal(previous.gst_rate) == Decimal(gst_rate)
        ):
            raise ValueError(
                'These terms are identical to the current plan. Resubmitting '
                'identical terms does not schedule a change or reset the cap.'
            )
        if previous is not None:
            previous_end = previous.effective_to or _period_end_for_start(previous.effective_from)
            if previous_end >= scheduled_from:
                previous.effective_to = scheduled_from - timedelta(days=1)
                previous.save(update_fields=['effective_to'])
                # Revalidate after shortening the old period.
        _overlap_error(agent, scheduled_from, effective_to)
        period = create_plan_period(
            agent,
            plan=plan,
            effective_from=scheduled_from,
            split_percentage=split_percentage,
            fixed_fee_cents=fixed_fee_cents,
            annual_cap_cents=annual_cap_cents,
            fee_after_cap_cents=fee_after_cap_cents,
            gst_rate=gst_rate,
            effective_to=effective_to,
            requested_on=request_date,
            change_reason=reason,
            actor=actor,
        )
        AuditLog.record(
            actor, 'Commission plan change scheduled', 'CapPlanPeriod', period.pk,
            f'{agent.full_name}: requested {request_date}; old period '
            f'{previous.effective_from if previous else "none"} – '
            f'{previous.effective_to if previous else "none"} '
            f'({old_snapshot.get("plan", "no prior period")}); new period '
            f'{scheduled_from} – {effective_to} {plan}; fresh cap '
            f'{format_cad_cents(annual_cap_cents)}; reason: {reason or "not provided"}.',
        )
        return period


def strict_plan_for_date(agent, on_date):
    """Return only a real, effective-dated CapPlanPeriod covering on_date."""
    if on_date is None:
        return None
    periods = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__lte=on_date,
    ).order_by('-effective_from')
    for period in periods:
        end = period.effective_to or _period_end_for_start(period.effective_from)
        if period.effective_from <= on_date <= end:
            return period
    return None


def carryforward_plan_for_date(agent, on_date, *, create=False, actor=None):
    """Resolve a date to an effective plan period, carrying terms to a new year.

    A new calendar year starts with a fresh full cap using the latest prior
    effective-dated terms.  Previews use a read-only dict; posting with
    ``create=True`` persists the new January 1 – December 31 period once.
    """
    strict = strict_plan_for_date(agent, on_date)
    if strict is not None:
        return strict
    if on_date is None:
        return None
    year_start = date(on_date.year, 1, 1)
    year_end = date(on_date.year, 12, 31)
    # Never fill a mid-year gap with guessed carry-forward terms.
    same_year = CapPlanPeriod.objects.filter(
        agent=agent,
        effective_from__lte=year_end,
        effective_to__gte=year_start,
    )
    same_year_start = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__gte=year_start, effective_from__lte=year_end,
    )
    if same_year.exists() or same_year_start.exists():
        return None
    prior = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__lt=year_start,
    ).order_by('-effective_from').first()
    if prior is None:
        return None
    terms = {
        'plan': prior.plan,
        'split_percentage': prior.split_percentage,
        'fixed_fee_cents': prior.fixed_fee_cents,
        'annual_cap_cents': prior.annual_cap_cents,
        'fee_after_cap_cents': prior.fee_after_cap_cents,
        'gst_rate': prior.gst_rate,
        'effective_from': year_start,
        'effective_to': year_end,
        'requested_on': None,
        'change_reason': (
            f'Carried forward from plan period starting {prior.effective_from} '
            'with a fresh full calendar-year cap.'
        ),
        'carryforward_from_period_id': prior.pk,
    }
    if not create:
        return terms
    with transaction.atomic():
        existing = strict_plan_for_date(agent, on_date)
        if existing is not None:
            return existing
        period = create_plan_period(
            agent,
            plan=prior.plan,
            effective_from=year_start,
            split_percentage=prior.split_percentage,
            fixed_fee_cents=prior.fixed_fee_cents,
            annual_cap_cents=prior.annual_cap_cents,
            fee_after_cap_cents=prior.fee_after_cap_cents,
            gst_rate=prior.gst_rate,
            effective_to=year_end,
            change_reason=terms['change_reason'],
            actor=actor,
        )
        AuditLog.record(
            actor, 'Commission plan carried forward', 'CapPlanPeriod', period.pk,
            f'{agent.full_name}: carried forward from period #{prior.pk} into a '
            f'fresh {year_start} – {year_end} cap of '
            f'{format_cad_cents(period.annual_cap_cents)}.',
        )
        return period


def plan_for_date(agent, on_date):
    """Plan for a date; fallback history/profile is read-only legacy support."""
    period = strict_plan_for_date(agent, on_date)
    if period is not None:
        return period
    history = CommissionPlanHistory.objects.filter(
        agent=agent, effective_from__lte=on_date,
    ).order_by('-effective_from', '-id').first()
    if history is not None:
        return {
            'plan': history.plan,
            'split_percentage': history.split_percentage,
            'fixed_fee_cents': history.fixed_fee_cents,
            'annual_cap_cents': history.annual_cap_cents,
            'fee_after_cap_cents': history.fee_after_cap_cents,
            'gst_rate': _config().gst_rate,
            'effective_from': history.effective_from,
            'effective_to': _period_end_for_start(history.effective_from),
            'fallback': True,
        }
    return {
        'plan': agent.plan,
        'split_percentage': agent.split_percentage,
        'fixed_fee_cents': agent.fixed_fee_cents,
        'annual_cap_cents': agent.annual_cap_cents,
        'fee_after_cap_cents': agent.fee_after_cap_cents,
        'gst_rate': _config().gst_rate,
        'effective_from': date(on_date.year, 1, 1),
        'effective_to': date(on_date.year, 12, 31),
        'fallback': True,
    }


def models_q_or_none(on_date):
    return Q(effective_to__isnull=True) | Q(effective_to__gte=on_date)


def plan_schedule_summary(agent, as_of=None):
    """Current, scheduled and prior terms plus deterministic schedule warnings."""
    as_of = as_of or timezone.localdate()
    periods = list(
        CapPlanPeriod.objects.filter(agent=agent).order_by('effective_from', 'pk')
    )
    rows = []
    current = None
    scheduled = []
    history = []
    for period in periods:
        end = period.effective_to or _period_end_for_start(period.effective_from)
        if period.effective_from <= as_of <= end:
            is_current = True
            current = period
        else:
            is_current = False
        is_scheduled = period.effective_from > as_of
        is_past = end < as_of
        row = {
            'period': period,
            'effective_from': period.effective_from,
            'effective_to': end,
            'requested_on': period.requested_on,
            'change_reason': period.change_reason,
            'is_current': is_current,
            'is_scheduled': is_scheduled,
            'is_past': is_past,
        }
        rows.append(row)
        if is_scheduled:
            scheduled.append(row)
        if is_past:
            history.append(row)
    warnings = []
    for previous, following in zip(periods, periods[1:]):
        previous_end = previous.effective_to or _period_end_for_start(previous.effective_from)
        if previous_end >= following.effective_from:
            warnings.append(
                f'Plan periods overlap: {previous.effective_from}–{previous_end} '
                f'and {following.effective_from}.'
            )
        elif following.effective_from > previous_end + timedelta(days=1):
            warnings.append(
                f'Gap in plan coverage after {previous_end} until '
                f'{following.effective_from}.'
            )
    if current is None:
        warnings.append('No plan period covers today; schedule/confirm terms before posting.')
    return {
        'agent': agent,
        'as_of': as_of,
        'current': current,
        'current_row': next((r for r in rows if r['is_current']), None),
        'scheduled': scheduled,
        'history': history,
        'rows': rows,
        'warnings': warnings,
    }


# -- normalized per-agent deal loader ------------------------------------

def _billing_side_values(side, override_values=None):
    if override_values is not None:
        values = override_values
        state = values.get('state', 'draft')
        if (
            state == 'draft'
            and values.get('commission_cents') is not None
            and values.get('gst_cents') is not None
            and values.get('total_cents') is not None
        ):
            return {
                'commission_cents': int(values['commission_cents']),
                'gst_cents': int(values['gst_cents']),
                'total_cents': int(values['total_cents']),
            }
        return None
    if side is None or side.calculation_state != 'draft':
        return None
    if (
        side.commission_amount_cents is None or side.gst_cents is None
        or side.total_cents is None
    ):
        return None
    return {
        'commission_cents': int(side.commission_amount_cents),
        'gst_cents': int(side.gst_cents),
        'total_cents': int(side.total_cents),
    }


def compute_side_allocation_amounts(agent_ids, allocation_by_agent_id, available_cents):
    """Deterministic pre-GST allocation amounts for one side.

    When every assigned agent has a percentage allocation and the percentages
    total exactly 100, rounded shares are assigned in agent order and the last
    agent receives the deterministic residual so allocated cents always equal
    the side commission. Fixed or partial allocations use each saved amount and
    let callers validate the total.
    """
    if available_cents is None:
        return {agent_id: None for agent_id in agent_ids}
    amounts = {}
    entries = [(agent_id, allocation_by_agent_id.get(agent_id)) for agent_id in agent_ids]
    if entries and all(allocation is not None for _aid, allocation in entries):
        all_percent = all(
            allocation.allocation_type == 'percentage'
            and allocation.percentage is not None
            for _aid, allocation in entries
        )
        if all_percent:
            try:
                percentage_total = sum(
                    Decimal(str(allocation.percentage))
                    for _aid, allocation in entries
                )
            except (InvalidOperation, TypeError, ValueError):
                percentage_total = None
            if percentage_total == Decimal('100'):
                running = 0
                last_index = len(entries) - 1
                for index, (agent_id, allocation) in enumerate(entries):
                    if index == last_index:
                        amount = int(available_cents) - running
                    else:
                        amount = to_cents(round_money(
                            from_cents(int(available_cents))
                            * Decimal(str(allocation.percentage))
                            / Decimal('100')
                        ))
                        running += amount
                    amounts[agent_id] = amount
                return amounts
    for agent_id, allocation in entries:
        if allocation is None:
            amounts[agent_id] = None
        elif allocation.allocation_type == 'fixed':
            amounts[agent_id] = int(allocation.fixed_amount_cents or 0)
        elif allocation.percentage is None:
            amounts[agent_id] = None
        else:
            amounts[agent_id] = to_cents(round_money(
                from_cents(int(available_cents))
                * Decimal(str(allocation.percentage))
                / Decimal('100')
            ))
    return amounts


def get_deal_share(transaction_file, agent, sides=None):
    """Canonical per-agent share of one file's represented BillingSide data.

    ``sides`` may be the unsaved preview summary mapping produced by billing
    preview (side name -> values dict).  Saved BillingSide rows are used when
    omitted.  Multi-agent sides require explicit reconciled allocations; the
    GST residual is assigned deterministically to the last assigned agent.
    """
    from billing.models import BillingSide
    from transactions.models import FileAgentAllocation, SplitWaiver
    from transactions.services import side_agent_lists

    side_lists = side_agent_lists(transaction_file)
    own_sides = [
        side_name for side_name in ('buyer', 'seller')
        if agent in side_lists.get(side_name, [])
    ]
    if not own_sides:
        return {
            'participates': False,
            'sides': [], 'used_sides': [], 'incomplete_sides': [],
            'allocation_pending': False, 'allocation_errors': [],
            'waived_sides': [],
            'gross_before_gst_cents': None, 'gst_cents': None,
            'total_cents': None, 'complete': False,
        }

    saved_sides = {
        side.side: side for side in BillingSide.objects.filter(file=transaction_file)
    }
    own_side_set = set(own_sides)
    waived_sides = sorted(
        side for side in SplitWaiver.objects.filter(
            file=transaction_file, agent=agent, active=True,
            side__in=own_sides,
        ).values_list('side', flat=True)
    )

    gross = gst = total = 0
    used_sides = []
    incomplete_sides = []
    allocation_errors = []
    allocation_lines = []

    for side_name in own_sides:
        values = None
        if sides is not None:
            raw = sides.get(side_name) or {}
            values = _billing_side_values(None, raw.get('values', raw))
        else:
            values = _billing_side_values(saved_sides.get(side_name))
        if values is None:
            incomplete_sides.append(side_name)
            continue
        side_gross = values['commission_cents']
        side_gst = values['gst_cents']
        side_total = values['total_cents']
        agents_on_side = side_lists.get(side_name, [])
        if len(agents_on_side) > 1:
            allocations = {
                item.agent_id: item for item in FileAgentAllocation.objects.filter(
                    file=transaction_file, side=side_name,
                )
            }
            missing = [member for member in agents_on_side if member.pk not in allocations]
            if missing:
                allocation_errors.append(
                    f'{side_name.title()} side needs an explicit allocation for every '
                    'assigned agent before the cap can be settled.'
                )
                continue
            shares = []
            computed_amounts = compute_side_allocation_amounts(
                sorted(member.pk for member in agents_on_side), allocations, side_gross,
            )
            for member in agents_on_side:
                allocation = allocations[member.pk]
                amount = computed_amounts.get(member.pk)
                if amount is None:
                    allocation_errors.append(
                        f'{side_name.title()} side allocation for {member.full_name} '
                        'is missing its percentage.'
                    )
                    amount = 0
                shares.append((member, amount))
            allocated_total = sum(amount for _, amount in shares)
            if allocated_total != side_gross:
                allocation_errors.append(
                    f'{side_name.title()} side allocations total '
                    f'{format_cad_cents(allocated_total)} but the saved side commission is '
                    f'{format_cad_cents(side_gross)}; reconcile the cents before payout.'
                )
                continue
            share_total_pre = allocated_total or 1
            remaining_gst = side_gst
            agent_gross = agent_gst = None
            allocation_bits = []
            for idx, (member, amount) in enumerate(shares):
                if idx == len(shares) - 1:
                    member_gst = remaining_gst
                else:
                    member_gst = to_cents(round_money(
                        from_cents(side_gst) * Decimal(amount)
                        / Decimal(share_total_pre)
                    ))
                    remaining_gst -= member_gst
                allocation = allocations[member.pk]
                if allocation.allocation_type == 'fixed':
                    allocation_bits.append(
                        f'{member.full_name}: fixed {format_cad_cents(amount)}'
                    )
                else:
                    allocation_bits.append(
                        f'{member.full_name}: {allocation.percentage}%'
                    )
                if member.pk == agent.pk:
                    agent_gross = amount
                    agent_gst = member_gst
            allocation_lines.append(
                f'{side_name.title()} side — ' + '; '.join(allocation_bits)
            )
            if agent_gross is None:
                continue
            gross += agent_gross
            gst += agent_gst
            total += agent_gross + agent_gst
            used_sides.append(side_name)
        else:
            allocation_lines.append(
                f'{side_name.title()} side — full side (single agent)'
            )
            gross += side_gross
            gst += side_gst
            total += side_total if side_total is not None else side_gross + side_gst
            used_sides.append(side_name)

    complete = (
        bool(own_sides) and not incomplete_sides and not allocation_errors
        and len(used_sides) == len(own_sides)
    )
    return {
        'participates': True,
        'sides': own_sides,
        'represented_sides': own_sides,
        'used_sides': used_sides,
        'incomplete_sides': incomplete_sides,
        'allocation_pending': bool(allocation_errors),
        'allocation_errors': allocation_errors,
        'waived_sides': waived_sides,
        'allocation_lines': allocation_lines,
        'allocation_summary': '; '.join(allocation_lines),
        'gross_before_gst_cents': gross if complete else None,
        'gst_cents': gst if complete else None,
        'total_cents': total if complete else None,
        'complete': complete,
    }


def _cap_date_for_file(transaction_file, agent, override=None):
    """Return (date, source, warning) with strict removal/acceptance rules.

    A confirmed condition removal/finalization date always wins over any
    separately recorded condition deadlines (even future deadlines).  If only
    deadlines exist, the date is ambiguous and blocks posting.  An unconditional
    deal needs a confirmed offer-acceptance date; the offer-written date alone
    is never treated as acceptance.
    """
    if override is not None and override.qualifying_date is not None:
        return (
            override.qualifying_date,
            override.qualifying_date_source or 'admin_confirmed',
            '',
        )
    removal = getattr(transaction_file, 'condition_removal_date', None)
    if removal is not None:
        return removal, 'condition_removal', ''
    deadlines = [
        getattr(transaction_file, field_name, None)
        for field_name in DEADLINE_FIELDS
    ]
    if any(value is not None for value in deadlines):
        return (
            None, '',
            f'{transaction_file.file_number}: condition deadlines are present but '
            'there is no confirmed condition removal/finalization date. Condition '
            'deadlines are not removal dates; enter the confirmed qualifying date '
            'in Billing → Cap deal details.',
        )
    from transactions.models import TrustFileProfile

    profile = TrustFileProfile.objects.filter(file=transaction_file).only(
        'acceptance_date',
    ).first()
    if profile is not None and profile.acceptance_date is not None:
        return profile.acceptance_date, 'offer_acceptance', ''
    return (
        None, '',
        f'{transaction_file.file_number}: missing confirmed offer acceptance date '
        'for an unconditional deal. The offer written date is not acceptance; '
        'enter the Offer acceptance date in the Trust profile or Billing → Cap '
        'deal details before posting.',
    )


def load_cap_deals(agent, period, *, trigger_mode=CAP_SPEC_TRIGGER_MODE,
                   override_file=None, sides_override=None):
    """Single normalized per-agent deal loader for one agent/cap period.

    Reuses saved BillingSide/allocation records and cap overrides, includes
    previously charged deals that have moved out of the active scope with a zero
    target, and reports actionable blockers for missing dates/amounts or
    unresolved waiver treatment.
    """
    from transactions.models import (
        AgentPayout, SplitWaiver, TransactionFile, TrustFileProfile,
    )
    from transactions.services import files_for_agent

    period_start, period_end = _period_range(period)
    blockers = []
    warnings = []
    missing_dates = []
    missing_commissions = []

    period_entries = list(
        CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start=period_start,
        ).select_related('deal').order_by('posted_at', 'pk')
    )
    ledger_deal_ids = {entry.deal_id for entry in period_entries if entry.deal_id}

    files = list(
        files_for_agent(agent).filter(
            review_status='approved',
            status__in=['active', 'sold', 'cancelled'],
        ).exclude(status='void').select_related(
            'agent', 'buyer_agent', 'seller_agent',
        ).distinct()
    )
    if override_file is not None and override_file.pk not in {f.pk for f in files}:
        files.append(override_file)

    overrides = {
        item.file_id: item for item in CapDealOverride.objects.filter(
            agent=agent, file_id__in=[f.pk for f in files],
        )
    }
    profiles = {
        item.file_id: item for item in TrustFileProfile.objects.filter(
            file_id__in=[f.pk for f in files],
        ).only('file_id', 'acceptance_date')
    }
    paid_file_ids = set(
        AgentPayout.objects.filter(
            agent=agent, kind='payout',
            file_id__in=[f.pk for f in files],
        ).values_list('file_id', flat=True)
    )

    deals = []
    for transaction_file in files:
        override = overrides.get(transaction_file.pk)
        is_override_file = override_file is not None and transaction_file.pk == override_file.pk
        share = get_deal_share(
            transaction_file, agent,
            sides=sides_override if is_override_file else None,
        )
        if not share['participates']:
            continue
        if share['allocation_errors']:
            blockers.extend(
                f'{transaction_file.file_number}: {error}'
                for error in share['allocation_errors']
            )
        if share['waived_sides']:
            blockers.append(
                f'{transaction_file.file_number}: split waiver for '
                f'{", ".join(share["waived_sides"])} side(s) has unresolved GST/cap '
                'treatment. Resolve the waiver policy before this posting; no cap '
                'credit was invented and no waived share was silently billed.'
            )
        cap_date, date_source, date_warning = _cap_date_for_file(
            transaction_file, agent, override=override,
        )
        if cap_date is None and profiles.get(transaction_file.pk):
            # _cap_date_for_file already queried, keep local lookup fallback
            pass
        if cap_date is None and transaction_file.pk in ledger_deal_ids:
            entry_for_file = next(
                (e for e in period_entries if e.deal_id == transaction_file.pk), None
            )
            if entry_for_file is not None and transaction_file.status == 'cancelled':
                cap_date = entry_for_file.source_date or period_start
                date_source = 'existing_ledger_reversal'
                date_warning = ''
        if cap_date is None:
            if date_warning:
                blockers.append(date_warning)
                missing_dates.append(transaction_file.pk)
            continue
        in_period = period_start <= cap_date <= period_end
        if not in_period:
            if transaction_file.pk in ledger_deal_ids:
                # Represented as a moved-out zero-target deal below.
                continue
            continue

        expected_override = (
            override.expected_commission_cents if override is not None else None
        )
        actual_override = (
            override.actual_commission_cents if override is not None else None
        )
        expected_base = (
            expected_override if expected_override is not None
            else share['gross_before_gst_cents']
        )
        actual = actual_override
        if share['allocation_errors']:
            # Allocation already reported; cannot invent a commission share.
            expected_base = expected_override
        if (expected_base is None and actual is None):
            plan_type = _period_value(period, 'plan')
            msg = (
                f'{transaction_file.file_number}: missing expected and actual '
                'pre-tax commission. Enter Billing figures or a capped actual '
                'commission in Billing → Cap deal details.'
            )
            blockers.append(msg)
            missing_commissions.append(transaction_file.pk)
            if plan_type == 'split':
                continue
        for label, amount in (
            ('expected', expected_base), ('actual', actual),
        ):
            if amount is not None and int(amount) < 0:
                blockers.append(
                    f'{transaction_file.file_number}: {label} pre-tax commission '
                    'cannot be negative.'
                )
        collapsed = transaction_file.status == 'cancelled'
        deals.append({
            'key': transaction_file.pk,
            'deal_key': str(transaction_file.pk),
            'deal': transaction_file,
            'file': transaction_file,
            'file_id': transaction_file.pk,
            'file_number': transaction_file.file_number,
            'address': transaction_file.address,
            'agent_id': agent.pk,
            'expected_commission_cents': (
                int(expected_base) if expected_base is not None else None
            ),
            'actual_commission_cents': int(actual) if actual is not None else None,
            'commission_cents': (
                int(actual) if actual is not None
                else (int(expected_base) if expected_base is not None else None)
            ),
            'commission_gst_cents': share['gst_cents'],
            'commission_total_cents': share['total_cents'],
            'cap_date': cap_date,
            'cap_date_source': date_source,
            'date_warning': date_warning,
            'created_at': transaction_file.created_at,
            'collapsed': collapsed,
            'removed': False,
            'paid': transaction_file.pk in paid_file_ids,
            'status': (
                'collapsed' if collapsed
                else ('paid' if transaction_file.pk in paid_file_ids else 'pending')
            ),
            'sides': share['sides'],
            'used_sides': share['used_sides'],
            'incomplete_sides': share['incomplete_sides'],
            'allocation_pending': share['allocation_pending'],
            'allocation_errors': share['allocation_errors'],
            'waived_sides': share['waived_sides'],
            'share_complete': share['complete'],
            'share_gst_cents': share['gst_cents'],
            'share_total_cents': share['total_cents'],
            'share_expected_commission_cents': share['gross_before_gst_cents'],
        })

    active_key_strings = {str(deal['key']) for deal in deals}
    removed_by_key = {}
    for entry in period_entries:
        if entry.deal_id is None:
            continue
        key_string = str(entry.deal_id)
        if key_string in active_key_strings:
            continue
        if key_string in removed_by_key:
            continue
        file_obj = entry.deal
        if file_obj is None:
            file_obj = TransactionFile.objects.filter(pk=entry.deal_id).first()
        if file_obj is None:
            continue
        # A previously charged deal no longer in this active scope has target 0.
        removed_by_key[key_string] = {
            'key': entry.deal_id,
            'deal_key': entry.deal_key or key_string,
            'deal': file_obj,
            'file': file_obj,
            'file_id': file_obj.pk,
            'file_number': file_obj.file_number,
            'address': file_obj.address,
            'agent_id': agent.pk,
            'expected_commission_cents': 0,
            'actual_commission_cents': 0,
            'commission_cents': 0,
            'commission_gst_cents': 0,
            'commission_total_cents': 0,
            'cap_date': entry.source_date or period_start,
            'cap_date_source': 'existing_ledger_scope',
            'date_warning': '',
            'created_at': file_obj.created_at,
            'collapsed': True,
            'removed': True,
            'paid': file_obj.pk in paid_file_ids,
            'status': 'removed',
            'sides': [],
            'used_sides': [],
            'incomplete_sides': [],
            'allocation_pending': False,
            'allocation_errors': [],
            'waived_sides': [],
            'share_complete': False,
            'share_gst_cents': None,
            'share_total_cents': None,
            'share_expected_commission_cents': None,
        }
    deals.extend(removed_by_key.values())

    return {
        'agent': agent,
        'period': period,
        'period_start': period_start,
        'period_end': period_end,
        'deals': deals,
        'period_entries': period_entries,
        'blockers': list(dict.fromkeys(blockers)),
        'warnings': list(dict.fromkeys(warnings)),
        'missing_dates': missing_dates,
        'missing_commissions': missing_commissions,
    }


def _created_sort_value(value):
    if value is None:
        return datetime.min.replace(tzinfo=dt_timezone.utc)
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value.astimezone(dt_timezone.utc)


def normalize_deal_input(deal, trigger_mode=CAP_SPEC_TRIGGER_MODE):
    """Normalize a dict/model deal identically for deterministic ordering."""
    if isinstance(deal, dict):
        key = deal.get('key', deal.get('pk', deal.get('id')))
        cap_date = deal.get('cap_date')
        if cap_date is None:
            if deal.get('qualifying_date') is not None:
                cap_date = deal['qualifying_date']
            elif trigger_mode == 'billing_push' and deal.get('billing_pushed_on'):
                cap_date = deal['billing_pushed_on']
            elif deal.get('condition_removal_date'):
                cap_date = deal['condition_removal_date']
            elif any(deal.get(field_name) is not None for field_name in DEADLINE_FIELDS):
                cap_date = None
            elif deal.get('acceptance_date'):
                cap_date = deal['acceptance_date']
            elif deal.get('offer_acceptance_date'):
                cap_date = deal['offer_acceptance_date']
        created = deal.get('created_at')
        collapsed = bool(deal.get('collapsed') or deal.get('status') in {'collapsed', 'cancelled'})
        if deal.get('actual_commission_cents') is not None:
            commission = int(deal['actual_commission_cents'])
            commission_source = 'actual'
        elif deal.get('commission_cents') is not None:
            commission = int(deal['commission_cents'])
            commission_source = 'actual' if deal.get('actual_commission_cents') is not None else 'expected'
        elif deal.get('expected_commission_cents') is not None:
            commission = int(deal['expected_commission_cents'])
            commission_source = 'expected'
        else:
            commission = None
            commission_source = 'missing'
        return {
            'key': key,
            'cap_date': cap_date,
            'cap_date_source': deal.get('cap_date_source', ''),
            'created_at': created,
            'collapsed': collapsed,
            'commission_cents': commission,
            'commission_source': commission_source,
            'raw': deal,
            'deal': deal.get('deal'),
        }

    key = getattr(deal, 'pk', None)
    cap_date = getattr(deal, 'cap_date', None)
    if cap_date is None:
        cap_date = getattr(deal, 'qualifying_date', None)
    if cap_date is None:
        if trigger_mode == 'billing_push' and getattr(deal, 'billing_pushed_on', None):
            cap_date = deal.billing_pushed_on
        elif getattr(deal, 'condition_removal_date', None):
            cap_date = deal.condition_removal_date
        elif any(getattr(deal, field_name, None) is not None for field_name in DEADLINE_FIELDS):
            cap_date = None
        elif getattr(deal, 'acceptance_date', None):
            cap_date = deal.acceptance_date
    created = getattr(deal, 'created_at', None)
    collapsed = getattr(deal, 'status', None) in {'collapsed', 'cancelled'}
    actual = getattr(deal, 'actual_commission_cents', None)
    if actual is not None:
        commission = int(actual)
        commission_source = 'actual'
    else:
        commission_value = getattr(deal, 'commission_cents', None)
        if commission_value is None:
            commission_value = getattr(deal, 'expected_commission_cents', None)
        if commission_value is not None:
            commission = int(commission_value)
            commission_source = 'expected'
        else:
            commission = None
            commission_source = 'missing'
    return {
        'key': key,
        'cap_date': cap_date,
        'cap_date_source': getattr(deal, 'cap_date_source', ''),
        'created_at': created,
        'collapsed': collapsed,
        'commission_cents': commission,
        'commission_source': commission_source,
        'raw': deal,
        'deal': deal,
    }


def _lookup_target(target_by_key, key):
    if key in target_by_key:
        return target_by_key[key]
    key_string = str(key)
    if key_string in target_by_key:
        return target_by_key[key_string]
    if key_string.isdigit() and int(key_string) in target_by_key:
        return target_by_key[int(key_string)]
    for candidate, value in target_by_key.items():
        if str(candidate) == key_string:
            return value
    return None


def gst_for(amount_cents, gst_rate):
    """GST on one signed charge/adjustment line using project rounding."""
    if amount_cents is None:
        return 0
    rate = Decimal('0') if gst_rate is None else Decimal(str(gst_rate))
    return to_cents(round_money(from_cents(int(amount_cents)) * rate))


def effective_commission_amounts(share, override, period=None):
    """Canonical effective pre-GST/GST/total commission for one agent share.

    Explicit actual commission wins, then an explicit expected override, then
    the saved billing share.  ``actual_commission_cents == 0`` is a known zero
    and is never replaced by the expected amount.  GST is taken from the saved
    billing share when the basis is unchanged, otherwise proportionally from
    the saved billing GST rate (or the applicable plan period/config rate when
    the saved billing commission is zero).
    """
    base_gross = share.get('gross_before_gst_cents')
    base_gst = share.get('gst_cents')
    actual = getattr(override, 'actual_commission_cents', None) if override is not None else None
    expected_override = (
        getattr(override, 'expected_commission_cents', None)
        if override is not None else None
    )
    if actual is not None:
        source = 'actual'
        effective_gross = int(actual)
    elif expected_override is not None:
        source = 'expected_override'
        effective_gross = int(expected_override)
    elif base_gross is not None:
        source = 'billing'
        effective_gross = int(base_gross)
    else:
        return {
            'gross_cents': None,
            'gst_cents': None,
            'total_cents': None,
            'source': 'missing',
            'expected_cents': (
                int(expected_override) if expected_override is not None else None
            ),
            'actual_cents': None if actual is None else int(actual),
            'gst_rate': None,
        }
    if base_gross is not None and effective_gross == int(base_gross) and base_gst is not None:
        effective_gst = int(base_gst)
        rate = (
            Decimal(int(base_gst)) / Decimal(int(base_gross))
            if int(base_gross) else None
        )
    else:
        if base_gross:
            rate = Decimal(int(base_gst or 0)) / Decimal(int(base_gross))
        elif period is not None:
            rate = _gst_rate_for(period)
        else:
            rate = _config().gst_rate
        effective_gst = gst_for(effective_gross, rate)
    return {
        'gross_cents': effective_gross,
        'gst_cents': int(effective_gst),
        'total_cents': effective_gross + int(effective_gst),
        'source': source,
        'expected_cents': (
            int(expected_override) if expected_override is not None else (
                int(base_gross) if base_gross is not None else None
            )
        ),
        'actual_cents': None if actual is None else int(actual),
        'gst_rate': str(rate) if rate is not None else None,
    }


def calculate_targets(deals, period=None, *, cap_start=None, cap_end=None,
                      trigger_mode=CAP_SPEC_TRIGGER_MODE):
    """Run the client cap algorithm over one agent's cap period.

    Sorted by (qualifying date, created timestamp, stable unique key).  The
    target at or above remaining is ``max(remaining, configured_fee)``; toward
    cap is the consumed portion only.  Collapsed deals retain zero target and
    consume zero cap (never a fee).
    """
    if period is None:
        raise ValueError('A plan period is required.')
    period_start, period_end = _period_range(period)
    cap_start = cap_start or period_start
    cap_end = cap_end or period_end
    annual_cap = int(_period_value(period, 'annual_cap_cents') or 0)
    fee = int(_period_value(period, 'fee_after_cap_cents') or 0)
    plan = _period_value(period, 'plan')
    rate_raw = _period_value(period, 'split_percentage')
    rate = Decimal(str(rate_raw)) if rate_raw is not None else Decimal('0')
    fixed = int(_period_value(period, 'fixed_fee_cents') or 0)
    gst_rate = _gst_rate_for(period)

    prepared = []
    for index, deal in enumerate(deals):
        normalized = normalize_deal_input(deal, trigger_mode=trigger_mode)
        cap_date = normalized['cap_date']
        if cap_date is None:
            continue
        if cap_start is not None and cap_date < cap_start:
            continue
        if cap_end is not None and cap_date > cap_end:
            continue
        sort_created = _created_sort_value(normalized['created_at'])
        key = normalized['key']
        prepared.append((
            cap_date, sort_created, str(key) if key is not None else str(index),
            normalized, key, sort_created,
        ))
    prepared.sort(key=lambda row: (row[0], row[1], row[2]))

    remaining = annual_cap
    results = []
    for cap_date, _sort_created, key_sort, normalized, key, original_created in prepared:
        collapsed = normalized['collapsed']
        commission = normalized['commission_cents']
        if commission is None and not collapsed and plan == 'split':
            raise ValueError(
                'Missing expected or actual pre-tax commission for a Split-plan '
                f'deal (key {key}); enter the commission before calculating the cap.'
            )
        if commission is not None and commission < 0:
            raise ValueError('Pre-tax commission cannot be negative.')
        if plan == 'fixed':
            normal = fixed
        else:
            normal = to_cents(apply_percentage(
                from_cents(commission or 0), rate,
            ))
        if collapsed:
            target = 0
            toward = 0
        elif remaining <= 0:
            target = fee
            toward = 0
        elif normal < remaining:
            target = normal
            toward = normal
        else:
            target = max(remaining, fee)
            toward = min(target, remaining)
        remaining_before = remaining
        if not collapsed and remaining > 0:
            remaining = remaining - toward
        line_gst = gst_for(target, gst_rate)
        results.append({
            'key': key,
            'deal_key': str(key) if key is not None else '',
            'deal': normalized['deal'],
            'raw': normalized['raw'],
            'cap_date': cap_date,
            'cap_date_source': normalized['cap_date_source'],
            'created_at': normalized['created_at'],
            'collapsed': collapsed,
            'commission_cents': commission or 0,
            'commission_source': normalized['commission_source'],
            'normal_cents': normal,
            'target_cents': target,
            'toward_cap_cents': toward,
            'gst_cents': line_gst,
            'total_with_gst_cents': target + line_gst,
            'remaining_before_cents': remaining_before,
            'remaining_after_cents': remaining,
            'gst_rate': gst_rate,
        })
    return results


def preview_charge(plan_period, commission_cents, prior_accumulated_cents=0):
    """Compute one charge/toward-cap preview under the spec rules."""
    cap = int(_period_value(plan_period, 'annual_cap_cents') or 0)
    remaining = max(0, cap - int(prior_accumulated_cents or 0))
    if _period_value(plan_period, 'plan') == 'fixed':
        normal = int(_period_value(plan_period, 'fixed_fee_cents') or 0)
    else:
        rate_raw = _period_value(plan_period, 'split_percentage')
        normal = to_cents(apply_percentage(
            from_cents(commission_cents),
            Decimal(str(rate_raw)) if rate_raw is not None else Decimal('0'),
        ))
    fee = int(_period_value(plan_period, 'fee_after_cap_cents') or 0)
    if remaining <= 0:
        target = fee
        toward = 0
    elif normal < remaining:
        target = normal
        toward = normal
    else:
        target = max(remaining, fee)
        toward = min(target, remaining)
    gst_rate = _gst_rate_for(plan_period)
    return {
        'normal_cents': normal,
        'target_cents': target,
        'toward_cap_cents': toward,
        'remaining_after_cents': remaining - toward,
        'gst_cents': gst_for(target, gst_rate),
        'gst_rate': gst_rate,
    }


def ledger_totals_for_period(agent, cap_start, cap_end):
    """Aggregate posted ledger by source deal, retaining zero-net presence."""
    totals = {}
    rows = CapLedgerEntry.objects.filter(
        agent=agent, cap_period_start=cap_start,
    ).values('deal_id', 'deal_key').annotate(
        total=Sum('amount_cents'), gst=Sum('gst_cents'), count=Count('id'),
    )
    for row in rows:
        deal_key = row['deal_key']
        if row['deal_id'] is not None:
            key = row['deal_id']
        elif deal_key and str(deal_key).isdigit():
            key = int(deal_key)
        else:
            key = deal_key
        current = totals.setdefault(key, {
            'amount_cents': 0, 'gst_cents': 0, 'count': 0,
        })
        current['amount_cents'] += int(row['total'] or 0)
        current['gst_cents'] += int(row['gst'] or 0)
        current['count'] += int(row['count'] or 0)
    return totals


def _ledger_lookup(ledger_totals, key):
    if ledger_totals is None:
        return None
    if key in ledger_totals:
        return ledger_totals[key]
    key_string = str(key)
    if key_string in ledger_totals:
        return ledger_totals[key_string]
    if key_string.isdigit() and int(key_string) in ledger_totals:
        return ledger_totals[int(key_string)]
    for candidate, value in ledger_totals.items():
        if str(candidate) == key_string:
            return value
    return None


def calculate_payout_adjustment(targets, ledger_totals, payout_deal_key,
                                commission_payout_cents=None,
                                gst_rate=DEFAULT_GST_RATE):
    """Spec payout reconciliation with signed per-deal lines and GST.

    For the payout deal, take target less all signed pre-tax ledger amounts
    attributed to it.  For each OTHER deal with ledger history in this period,
    add its recalculated target less signed posted amounts.  Uncharged future
    deals are never deducted merely because they appear in the target list.
    GST is calculated separately on each charge/adjustment line and summed;
    full reversals reverse original remaining GST exactly.
    """
    target_by_key = {row['key']: row for row in targets}
    payout_row = _lookup_target(target_by_key, payout_deal_key)
    if payout_row is None:
        raise ValueError('The payout deal is not in this cap period.')
    payout_key = payout_row['key']
    payout_ledger = _ledger_lookup(ledger_totals, payout_key)
    payout_has_ledger = payout_ledger is not None
    payout_target = 0 if payout_row['collapsed'] else int(payout_row['target_cents'])
    payout_target_gst = 0 if payout_row['collapsed'] else int(payout_row.get('gst_cents') or 0)
    payout_already = int((payout_ledger or {}).get('amount_cents') or 0)
    payout_already_gst = int((payout_ledger or {}).get('gst_cents') or 0)
    payout_diff = payout_target - payout_already
    payout_gst_diff = payout_target_gst - payout_already_gst
    payout_gst_rate = payout_row.get('gst_rate')
    if payout_gst_rate is None:
        payout_gst_rate = gst_rate

    lines = []
    payout_line = None
    if payout_diff or payout_gst_diff:
        payout_line = {
            'key': payout_key,
            'deal': payout_row.get('deal'),
            'kind': 'payout',
            'cap_date': payout_row['cap_date'],
            'target_cents': payout_target,
            'target_gst_cents': payout_target_gst,
            'already_charged_cents': payout_already,
            'already_charged_gst_cents': payout_already_gst,
            'amount_cents': payout_diff,
            'gst_cents': payout_gst_diff,
            'total_with_gst_cents': payout_diff + payout_gst_diff,
            'difference_cents': payout_diff,
            'gst_rate': payout_gst_rate,
            'collapsed': payout_row['collapsed'],
            'ledger_existed': payout_has_ledger,
            'reason': (
                'Payout cap charge' if payout_diff > 0
                else 'Payout cap adjustment / reversal'
            ),
        }
        lines.append(payout_line)

    adjustments = []
    adjustment_total = 0
    adjustment_gst_total = 0
    for row in targets:
        if row['key'] == payout_key:
            continue
        ledger = _ledger_lookup(ledger_totals, row['key'])
        if ledger is None:
            # Uncharged future/pending deal: never deduct merely for being in sequence.
            continue
        target = 0 if row['collapsed'] else int(row['target_cents'])
        target_gst = 0 if row['collapsed'] else int(row.get('gst_cents') or 0)
        already = int(ledger.get('amount_cents') or 0)
        already_gst = int(ledger.get('gst_cents') or 0)
        diff = target - already
        gst_diff = target_gst - already_gst
        if diff == 0 and gst_diff == 0:
            continue
        row_gst_rate = row.get('gst_rate')
        if row_gst_rate is None:
            row_gst_rate = gst_rate
        adjustment = {
            'key': row['key'],
            'deal': row.get('deal'),
            'cap_date': row['cap_date'],
            'target_cents': target,
            'target_gst_cents': target_gst,
            'already_charged_cents': already,
            'already_charged_gst_cents': already_gst,
            'difference_cents': diff,
            'amount_cents': diff,
            'gst_cents': gst_diff,
            'total_with_gst_cents': diff + gst_diff,
            'gst_rate': row_gst_rate,
            'collapsed': row['collapsed'],
            'ledger_existed': True,
            'reason': (
                'Collapsed deal reversal' if row['collapsed']
                else 'Cap recalculation adjustment on previously charged deal'
            ),
        }
        adjustments.append(adjustment)
        lines.append({
            **adjustment,
            'kind': 'adjustment',
        })
        adjustment_total += diff
        adjustment_gst_total += gst_diff

    deduction = sum(int(line['amount_cents']) for line in lines)
    deduction_gst = sum(int(line['gst_cents']) for line in lines)
    deduction_with_gst = sum(
        int(line['amount_cents']) + int(line['gst_cents']) for line in lines
    )
    invoice = 0
    invoice_gst = 0
    if commission_payout_cents is not None and deduction > commission_payout_cents:
        invoice = deduction - commission_payout_cents
        # Corresponding GST shortfall is the remaining GST after crediting the
        # commission GST, kept deterministic from rounded line sums.
        commission_gst = gst_for(commission_payout_cents, payout_gst_rate)
        # Callers comparing pre-tax commission use the matching commission GST
        # supplied separately; this helper's backward-compatible invoice_cents
        # remains pre-tax.  New settlement code calculates invoice GST from the
        # actual commission GST and cap line GST sums.
        invoice_gst = max(0, deduction_gst - commission_gst)
    return {
        'deal_key': payout_key,
        'target_cents': payout_target,
        'target_gst_cents': payout_target_gst,
        'already_charged_cents': payout_already,
        'already_charged_gst_cents': payout_already_gst,
        'payout_line': payout_line,
        'adjustments': adjustments,
        'adjustment_total_cents': adjustment_total,
        'adjustment_gst_cents': adjustment_gst_total,
        'lines': lines,
        'deduction_cents': deduction,
        'deduction_gst_cents': deduction_gst,
        'deduction_with_gst_cents': deduction_with_gst,
        'deduction_total_cents': deduction_with_gst,
        'credit_cents': max(0, -deduction),
        'credit_gst_cents': max(0, -deduction_gst),
        'credit_total_cents': max(0, -deduction_with_gst),
        'invoice_cents': invoice,
        'invoice_gst_cents': invoice_gst,
        'invoice_total_cents': invoice + invoice_gst if invoice else 0,
    }


def recompute_period(agent, period, *, override_file=None, sides_override=None,
                     trigger_mode=CAP_SPEC_TRIGGER_MODE):
    """Read-only authoritative recomputation for one agent and plan period."""
    loaded = load_cap_deals(
        agent, period, trigger_mode=trigger_mode,
        override_file=override_file, sides_override=sides_override,
    )
    blockers = list(loaded['blockers'])
    targets = []
    if not blockers:
        try:
            targets = calculate_targets(
                loaded['deals'], period,
                cap_start=loaded['period_start'], cap_end=loaded['period_end'],
                trigger_mode=trigger_mode,
            )
        except ValueError as exc:
            blockers.append(str(exc))
    period_start, period_end = loaded['period_start'], loaded['period_end']
    ledger = ledger_totals_for_period(agent, period_start, period_end)
    return {
        **loaded,
        'targets': targets,
        'target_by_key': {row['key']: row for row in targets},
        'ledger': ledger,
        'blockers': list(dict.fromkeys(blockers)),
        'plan_snapshot': _period_snapshot(period),
    }


def preview_cap_deal_for_file(transaction_file, agent, *, sides=None,
                              period=None):
    """Read-only cap row for one file/agent used by billing preview/UI."""

    override = CapDealOverride.objects.filter(
        file=transaction_file, agent=agent,
    ).first()
    share = get_deal_share(transaction_file, agent, sides=sides)
    blockers = []
    warnings = []
    if not share['participates']:
        return {
            'agent': agent, 'share': share, 'blockers': ['This agent does not '
            'represent a side of this file.'], 'warnings': [],
            'target_row': None, 'posted': False, 'period': None,
        }
    blockers.extend(share['allocation_errors'])
    if share['waived_sides']:
        blockers.append(
            'Split waiver has unresolved GST/cap treatment; posting is blocked '
            'until the policy gap is resolved.'
        )
    cap_date, date_source, date_warning = _cap_date_for_file(
        transaction_file, agent, override=override,
    )
    if cap_date is None:
        if date_warning:
            blockers.append(date_warning)
        return {
            'agent': agent, 'share': share, 'blockers': blockers,
            'warnings': warnings, 'cap_date': None, 'cap_date_source': '',
            'target_row': None, 'posted': False, 'period': period,
            'qualifying_date': None, 'expected_commission_cents': share['gross_before_gst_cents'],
            'actual_commission_cents': override.actual_commission_cents if override else None,
        }
    if period is None:
        period = carryforward_plan_for_date(agent, cap_date)
    if period is None:
        blockers.append(
            f'No effective-dated commission plan period covers {cap_date:%B} '
            f'{cap_date.day}, {cap_date.year}. Schedule a plan change before posting.'
        )
        return {
            'agent': agent, 'share': share, 'blockers': blockers,
            'warnings': warnings, 'cap_date': cap_date,
            'cap_date_source': date_source, 'target_row': None,
            'posted': False, 'period': None,
            'qualifying_date': cap_date,
            'expected_commission_cents': share['gross_before_gst_cents'],
            'actual_commission_cents': override.actual_commission_cents if override else None,
        }
    recomputed = recompute_period(
        agent, period, override_file=transaction_file, sides_override=sides,
    )
    blockers.extend(recomputed['blockers'])
    warnings.extend(recomputed['warnings'])
    target_row = recomputed['target_by_key'].get(transaction_file.pk)
    if target_row is None:
        if not recomputed['blockers']:
            blockers.append(
                f'{transaction_file.file_number}: not included in the active '
                'eligible deal scope for this cap period.'
            )
    ledger = ledger_totals_for_period(
        agent, recomputed['period_start'], recomputed['period_end'],
    )
    ledger_row = _ledger_lookup(ledger, transaction_file.pk)
    posted = ledger_row is not None
    remaining_before = target_row['remaining_before_cents'] if target_row else None
    normal = target_row['normal_cents'] if target_row else None
    target = target_row['target_cents'] if target_row else None
    target_gst = target_row['gst_cents'] if target_row else None
    toward = target_row['toward_cap_cents'] if target_row else None
    remaining_after = target_row['remaining_after_cents'] if target_row else None
    expected = target_row['commission_cents'] if target_row else share['gross_before_gst_cents']
    return {
        'agent': agent,
        'share': share,
        'period': period,
        'period_snapshot': _period_snapshot(period),
        'cap_date': cap_date,
        'cap_date_source': date_source,
        'qualifying_date': cap_date,
        'date_source_label': date_source.replace('_', ' ').title(),
        'expected_commission_cents': (
            target_row['commission_cents'] if target_row and target_row['commission_source'] == 'expected'
            else share['gross_before_gst_cents']
        ),
        'actual_commission_cents': override.actual_commission_cents if override else None,
        'commission_source': target_row['commission_source'] if target_row else 'missing',
        'allocation_label': share.get('allocation_summary', ''),
        'remaining_before_cents': remaining_before,
        'normal_cents': normal,
        'target_cents': target,
        'gst_cents': target_gst,
        'toward_cap_cents': toward,
        'remaining_after_cents': remaining_after,
        'target_row': target_row,
        'ledger_row': ledger_row,
        'posted': posted,
        'posted_amount_cents': int((ledger_row or {}).get('amount_cents') or 0),
        'posted_gst_cents': int((ledger_row or {}).get('gst_cents') or 0),
        'blockers': list(dict.fromkeys(blockers)),
        'warnings': list(dict.fromkeys(warnings)),
        'recomputed': recomputed,
    }


def build_payout_settlement_plan(transaction_file, agent):
    """Authoritative read (fresh from DB) for one file/agent payout settlement.

    Returns the target sequence, posted ledger totals and signed GST-correct
    adjustment lines.  Callers re-run this inside the locked payout transaction.
    """

    share = get_deal_share(transaction_file, agent)
    blockers = []
    warnings = []
    if not share['participates']:
        return {
            'share': share, 'blockers': ['This agent does not represent a side of this file.'],
            'warnings': [], 'period': None, 'target_row': None,
            'adjustment': None, 'targets': [], 'ledger': {},
            'cap_date': None, 'cap_date_source': '',
        }
    blockers.extend(share['allocation_errors'])
    if share['waived_sides']:
        blockers.append(
            f'{transaction_file.file_number}: split waiver for '
            f'{", ".join(share["waived_sides"])} side(s) has unresolved GST/cap '
            'treatment; resolve the waiver policy before payout.'
        )
    if not share['complete']:
        if share['incomplete_sides']:
            blockers.append(
                f'{transaction_file.file_number}: Billing figures are incomplete for '
                f'{", ".join(share["incomplete_sides"])} side(s).'
            )
        if not blockers:
            blockers.append(
                f'{transaction_file.file_number}: this agent has no complete '
                'represented billing share.'
            )
    override = CapDealOverride.objects.filter(
        file=transaction_file, agent=agent,
    ).first()
    cap_date, date_source, date_warning = _cap_date_for_file(
        transaction_file, agent, override=override,
    )
    if cap_date is None:
        if date_warning:
            blockers.append(date_warning)
        return {
            'share': share, 'blockers': list(dict.fromkeys(blockers)),
            'warnings': warnings, 'period': None, 'target_row': None,
            'adjustment': None, 'targets': [], 'ledger': {},
            'cap_date': None, 'cap_date_source': '', 'override': override,
        }
    period = carryforward_plan_for_date(agent, cap_date)
    if period is None:
        blockers.append(
            f'No effective-dated commission plan period covers {cap_date:%B} '
            f'{cap_date.day}, {cap_date.year} for {agent.full_name}. Schedule or '
            'confirm the applicable plan terms before payout.'
        )
        return {
            'share': share, 'blockers': list(dict.fromkeys(blockers)),
            'warnings': warnings, 'period': None, 'target_row': None,
            'adjustment': None, 'targets': [], 'ledger': {},
            'cap_date': cap_date, 'cap_date_source': date_source,
            'override': override,
        }
    recomputed = recompute_period(agent, period)
    blockers.extend(recomputed['blockers'])
    warnings.extend(recomputed['warnings'])
    target_row = recomputed['target_by_key'].get(transaction_file.pk)
    if target_row is None:
        if not recomputed['blockers']:
            blockers.append(
                f'{transaction_file.file_number}: not included in the eligible '
                'deal scope for its cap period.'
            )
    effective = effective_commission_amounts(share, override, period)
    effective_gross = effective['gross_cents']
    effective_gst = effective['gst_cents']
    effective_total = effective['total_cents']
    adjustment = None
    if target_row is not None and not blockers:
        try:
            adjustment = calculate_payout_adjustment(
                recomputed['targets'], recomputed['ledger'], transaction_file.pk,
                commission_payout_cents=effective_gross,
                gst_rate=_gst_rate_for(period),
            )
        except ValueError as exc:
            blockers.append(str(exc))
    period_start, period_end = recomputed['period_start'], recomputed['period_end']
    ledger = recomputed['ledger']
    ledger_row = _ledger_lookup(ledger, transaction_file.pk)
    return {
        'share': share,
        'blockers': list(dict.fromkeys(blockers)),
        'warnings': list(dict.fromkeys(warnings)),
        'period': period,
        'period_start': period_start,
        'period_end': period_end,
        'period_snapshot': _period_snapshot(period),
        'effective_gross_commission_cents': effective_gross,
        'effective_gst_cents': effective_gst,
        'effective_total_commission_cents': effective_total,
        'commission_source': target_row.get('commission_source') if target_row else 'missing',
        'targets': recomputed['targets'],
        'target_row': target_row,
        'ledger': ledger,
        'ledger_row': ledger_row,
        'posted': ledger_row is not None,
        'adjustment': adjustment,
        'cap_date': cap_date,
        'cap_date_source': date_source,
        'override': override,
        'recomputed_targets_count': len(recomputed['targets']),
    }


# -- GST-correct low-level posting helpers -------------------------------


def _line_idempotency_key(agent, payout_reference, settlement_type, row):
    deal_key = str(row.get('deal_key') or row.get('key') or 'unknown')
    line_kind = row.get('kind') or row.get('line_kind') or 'adjustment'
    if settlement_type == 'payout':
        return f'cap-payout:{agent.pk}:{payout_reference}:{deal_key}:{line_kind}'
    return f'cap-{settlement_type}:{agent.pk}:{payout_reference}:{deal_key}:{line_kind}'


def _create_ledger_line(agent, period, target_row, line, *, payout_reference,
                        actor, settling_payout=None, obligation=None,
                        settlement_type='payout', reason=''):
    deal_obj = target_row.get('deal') if target_row else line.get('deal')
    deal_id = getattr(deal_obj, 'pk', None)
    if deal_id is None and isinstance(target_row.get('key') if target_row else line.get('key'), int):
        deal_id = target_row.get('key') if target_row else line.get('key')
    deal_key = str(deal_id if deal_id is not None else (line.get('key') or ''))
    period_start, period_end = _period_range(period)
    entry_type = (
        'charge' if line.get('kind') == 'payout' and int(line.get('amount_cents') or 0) > 0
        else 'adjustment'
    )
    calculation_detail = _json_safe({
        'line_kind': line.get('kind') or line.get('line_kind') or 'adjustment',
        'deal_key': deal_key,
        'cap_date': line.get('cap_date') or (target_row or {}).get('cap_date'),
        'target_cents': line.get('target_cents', (target_row or {}).get('target_cents')),
        'target_gst_cents': line.get('target_gst_cents', (target_row or {}).get('gst_cents')),
        'already_charged_cents': line.get('already_charged_cents', 0),
        'already_charged_gst_cents': line.get('already_charged_gst_cents', 0),
        'amount_cents': int(line.get('amount_cents') or 0),
        'gst_cents': int(line.get('gst_cents') or 0),
        'total_with_gst_cents': (
            int(line.get('amount_cents') or 0) + int(line.get('gst_cents') or 0)
        ),
        'gst_rate': line.get('gst_rate'),
        'commission_cents': (
            target_row or {}
        ).get('commission_cents'),
        'commission_source': (target_row or {}).get('commission_source'),
        'cap_date_source': (target_row or {}).get('cap_date_source'),
        'collapsed': bool((target_row or {}).get('collapsed', line.get('collapsed'))),
        'reason': reason or line.get('reason') or '',
    })
    return CapLedgerEntry.objects.create(
        agent=agent,
        deal_id=deal_id,
        deal_key=deal_key,
        plan_period=period if isinstance(period, CapPlanPeriod) else (
            period.get('plan_period') if isinstance(period, dict) else None
        ),
        cap_period_start=period_start,
        cap_period_end=period_end,
        source_date=line.get('cap_date') or (target_row or {}).get('cap_date'),
        entry_type=entry_type,
        amount_cents=int(line.get('amount_cents') or 0),
        gst_cents=int(line.get('gst_cents') or 0),
        reason=reason or line.get('reason') or '',
        plan_snapshot=_period_snapshot(period),
        calculation_detail=calculation_detail,
        settlement_type=settlement_type,
        settling_payout=settling_payout,
        obligation=obligation,
        payout_key=payout_reference,
        idempotency_key=_line_idempotency_key(
            agent, payout_reference, settlement_type, {
                **line, 'deal_key': deal_key,
            },
        ),
        created_by=actor,
    )


def post_cap_plan_entries(agent, period, targets, payout_deal_key,
                          payout_reference, *, payout_commission_cents,
                          actor=None, lines=None, settling_payout=None,
                          obligation=None, settlement_type='payout',
                          trigger_mode=CAP_SPEC_TRIGGER_MODE):
    """Post prepared signed lines inside the caller's atomic transaction.

    If ``lines`` is omitted the adjustment is recalculated from the current
    ledger.  Duplicate payout keys are re-read inside the transaction.
    """
    if isinstance(period, dict) and period.get('carryforward_from_period_id'):
        period = carryforward_plan_for_date(
            agent, period['effective_from'], create=True, actor=actor,
        ) or period
    period_start, period_end = _period_range(period)
    existing = list(CapLedgerEntry.objects.filter(
        agent=agent, payout_key=payout_reference,
        settlement_type=settlement_type,
    ))
    if existing:
        pre = sum(entry.amount_cents for entry in existing)
        gst = sum(entry.gst_cents for entry in existing)
        return {
            'already_posted': True,
            'entries': existing,
            'deduction_cents': pre,
            'deduction_gst_cents': gst,
            'deduction_with_gst_cents': pre + gst,
            'credit_cents': max(0, -pre),
            'invoice_cents': 0,
        }
    target_by_key = {row['key']: row for row in targets}
    if lines is None:
        ledger = ledger_totals_for_period(agent, period_start, period_end)
        adjustment = calculate_payout_adjustment(
            targets, ledger, payout_deal_key,
            commission_payout_cents=payout_commission_cents,
            gst_rate=_gst_rate_for(period),
        )
        lines = adjustment['lines']
    created = []
    for line in lines:
        target_row = _lookup_target(target_by_key, line['key']) or {}
        created.append(_create_ledger_line(
            agent, period, target_row, line,
            payout_reference=payout_reference, actor=actor,
            settling_payout=settling_payout, obligation=obligation,
            settlement_type=settlement_type,
            reason=line.get('reason') or '',
        ))
    pre_gst = sum(entry.amount_cents for entry in created)
    gst = sum(entry.gst_cents for entry in created)
    if settlement_type == 'payout':
        AuditLog.record(
            actor, 'Commission cap payout posted', 'AgentProfile', agent.pk,
            f'Payout reference {payout_reference}: {pre_gst} cents pre-GST cap '
            f'change, {gst} cents GST; cap period {period_start} – {period_end}; '
            f'lines: {len(created)}.',
        )
    return {
        'already_posted': False,
        'entries': created,
        'deduction_cents': pre_gst,
        'deduction_gst_cents': gst,
        'deduction_with_gst_cents': pre_gst + gst,
        'credit_cents': max(0, -pre_gst),
        'invoice_cents': 0,
    }


def post_cap_payout(agent, period, payout_deal_key, deals, payout_reference, *,
                    payout_commission_cents=None,
                    trigger_mode=CAP_SPEC_TRIGGER_MODE, actor=None,
                    collapsed_keys=None, settling_payout=None):
    """Post one payout's charges/adjustments atomically and idempotently.

    Backwards-compatible service entry point; the live workflow uses the
    normalized loader + ``post_cap_plan_entries`` inside its outer transaction.
    """
    if not payout_reference:
        raise ValueError('A payout reference is required.')
    period_start, period_end = _period_range(period)
    existing = list(CapLedgerEntry.objects.filter(
        agent=agent, payout_key=payout_reference,
        settlement_type='payout',
    ))
    if existing:
        pre = sum(entry.amount_cents for entry in existing)
        gst = sum(entry.gst_cents for entry in existing)
        return {
            'already_posted': True,
            'entries': existing,
            'deduction_cents': pre,
            'deduction_gst_cents': gst,
            'deduction_with_gst_cents': pre + gst,
            'credit_cents': max(0, -pre),
            'invoice_cents': 0,
        }
    collapsed_keys = set(collapsed_keys or ())
    normalized_deals = []
    for deal in deals:
        if isinstance(deal, dict):
            item = dict(deal)
            if item.get('key', item.get('pk')) in collapsed_keys:
                item['collapsed'] = True
            normalized_deals.append(item)
        else:
            normalized_deals.append(deal)
    targets = calculate_targets(
        normalized_deals, period, cap_start=period_start, cap_end=period_end,
        trigger_mode=trigger_mode,
    )
    if _lookup_target({row['key']: row for row in targets}, payout_deal_key) is None:
        raise ValueError('The payout deal is not in this plan cap period.')
    with transaction.atomic():
        # Recheck after acquiring the write transaction.
        existing = list(CapLedgerEntry.objects.filter(
            agent=agent, payout_key=payout_reference,
            settlement_type='payout',
        ))
        if existing:
            pre = sum(entry.amount_cents for entry in existing)
            gst = sum(entry.gst_cents for entry in existing)
            return {
                'already_posted': True, 'entries': existing,
                'deduction_cents': pre, 'deduction_gst_cents': gst,
                'deduction_with_gst_cents': pre + gst,
                'credit_cents': max(0, -pre), 'invoice_cents': 0,
            }
        ledger = ledger_totals_for_period(agent, period_start, period_end)
        adjustment = calculate_payout_adjustment(
            targets, ledger, payout_deal_key,
            commission_payout_cents=payout_commission_cents,
            gst_rate=_gst_rate_for(period),
        )
        posted = post_cap_plan_entries(
            agent, period, targets, payout_deal_key, payout_reference,
            payout_commission_cents=payout_commission_cents, actor=actor,
            lines=adjustment['lines'], settling_payout=settling_payout,
            settlement_type='payout', trigger_mode=trigger_mode,
        )
    posted['adjustment'] = adjustment
    posted['invoice_cents'] = (
        max(0, adjustment['deduction_cents'] - (payout_commission_cents or 0))
        if payout_commission_cents is not None else adjustment['invoice_cents']
    )
    return posted


# -- obligations / invoices / credits / collection policy ----------------


def _obligation_due_date(origin_date, config=None):
    config = config or _config()
    days = config.cap_collection_due_days
    if days is None:
        days = 30
    return origin_date + timedelta(days=int(days))


def create_cap_obligation(agent, *, origin_file, cap_period_start, cap_period_end,
                          direction, principal_cents, gst_cents, origin_date,
                          reason='', reference='', idempotency_key,
                          origin_payout=None, actor=None):
    """Create one immutable invoice/credit record, idempotently."""
    if direction not in {'receivable', 'payable'}:
        raise ValueError('Choose invoice (receivable) or credit (payable).')
    principal_cents = int(principal_cents or 0)
    gst_cents = int(gst_cents or 0)
    if principal_cents < 0 or gst_cents < 0:
        raise ValueError('Invoice/credit principal and GST cannot be negative.')
    total_cents = principal_cents + gst_cents
    if total_cents <= 0:
        raise ValueError('An invoice/credit must have a non-zero amount.')
    if origin_file is None:
        raise ValueError('The originating file is required for an invoice/credit.')
    if not idempotency_key:
        raise ValueError('An idempotency key is required for an invoice/credit.')
    existing = CapObligation.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        return existing, False
    due_date = _obligation_due_date(origin_date)
    with transaction.atomic():
        existing = CapObligation.objects.filter(idempotency_key=idempotency_key).first()
        if existing is not None:
            return existing, False
        obligation = CapObligation.objects.create(
            agent=agent,
            origin_file=origin_file,
            origin_payout=origin_payout,
            cap_period_start=cap_period_start,
            cap_period_end=cap_period_end,
            direction=direction,
            principal_cents=principal_cents,
            gst_cents=gst_cents,
            total_cents=total_cents,
            origin_date=origin_date,
            due_date=due_date,
            reason=(reason or '').strip(),
            reference=(reference or '').strip(),
            idempotency_key=idempotency_key,
            created_by=actor,
        )
        AuditLog.record(
            actor,
            'Cap invoice created' if direction == 'receivable' else 'Cap credit created',
            'CapObligation', obligation.pk,
            f'{agent.full_name} · {origin_file.file_number} · cap period '
            f'{cap_period_start} – {cap_period_end} · pre-GST '
            f'{format_cad_cents(principal_cents)} + GST {format_cad_cents(gst_cents)} '
            f'= {format_cad_cents(total_cents)} · created {origin_date}, due {due_date} · '
            f'reference {reference or "none"}.',
        )
    return obligation, True


def record_cap_obligation_settlement(obligation, amount_cents, settled_on, *,
                                     method, reference='', note='', payout=None,
                                     actor=None, idempotency_key=None):
    """Record a partial/full settlement; never re-assesses cap or GST."""
    amount_cents = int(amount_cents or 0)
    if amount_cents <= 0:
        raise ValueError('Settlement amount must be greater than zero.')
    if settled_on is None:
        raise ValueError('Enter the settlement date.')
    if not idempotency_key:
        idempotency_key = (
            f'cap-settlement:{obligation.pk}:{settled_on.isoformat()}:'
            f'{amount_cents}:{(reference or "").strip()}:'
            f'{payout.pk if payout is not None else "manual"}'
        )
    existing = CapObligationSettlement.objects.filter(
        idempotency_key=idempotency_key,
    ).first()
    if existing is not None:
        return existing, True
    with transaction.atomic():
        obligation_locked = CapObligation.objects.select_for_update().get(pk=obligation.pk)
        existing = CapObligationSettlement.objects.filter(
            idempotency_key=idempotency_key,
        ).first()
        if existing is not None:
            return existing, True
        settled = CapObligationSettlement.objects.filter(
            obligation=obligation_locked,
        ).aggregate(
            total=Sum('amount_cents'), principal=Sum('principal_cents'),
            gst=Sum('gst_cents'),
        )
        settled_total = int(settled['total'] or 0)
        settled_principal = int(settled['principal'] or 0)
        settled_gst = int(settled['gst'] or 0)
        remaining_total = max(0, obligation_locked.total_cents - settled_total)
        remaining_principal = max(0, obligation_locked.principal_cents - settled_principal)
        remaining_gst = max(0, obligation_locked.gst_cents - settled_gst)
        if remaining_total <= 0:
            raise ValueError('This cap invoice/credit is already fully settled.')
        if amount_cents > remaining_total:
            raise ValueError(
                'The settlement cannot exceed the remaining balance of '
                f'{format_cad_cents(remaining_total)}.'
            )
        if amount_cents == remaining_total:
            principal_part = remaining_principal
            gst_part = remaining_gst
        else:
            if remaining_total > 0:
                gst_part = to_cents(round_money(
                    from_cents(amount_cents) * from_cents(remaining_gst)
                    / from_cents(remaining_total)
                ))
            else:
                gst_part = 0
            gst_part = min(gst_part, remaining_gst, amount_cents)
            principal_part = amount_cents - gst_part
            if principal_part > remaining_principal:
                excess = principal_part - remaining_principal
                principal_part -= excess
                gst_part += excess
        settlement = CapObligationSettlement.objects.create(
            obligation=obligation_locked,
            amount_cents=amount_cents,
            principal_cents=principal_part,
            gst_cents=gst_part,
            settled_on=settled_on,
            method=method,
            payout=payout,
            reference=(reference or '').strip(),
            note=(note or '').strip(),
            idempotency_key=idempotency_key,
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Cap obligation settled', 'CapObligation', obligation_locked.pk,
            f'{obligation_locked.agent.full_name} · '
            f'{format_cad_cents(amount_cents)} settled {settled_on} '
            f'({method}) · remaining '
            f'{format_cad_cents(max(0, remaining_total - amount_cents))} · '
            f'reference {reference or "none"}. Collection only; cap usage and '
            'GST assessment were not posted again.',
        )
    return settlement, False


def settle_cap_obligation(obligation, amount_cents, settled_on, *, method=None,
                          reference='', note='', actor=None,
                          idempotency_key=None):
    """Administrator manual full/partial settlement (invoice or credit)."""
    if method is None:
        method = (
            'manual_payment' if obligation.direction == 'receivable'
            else 'manual_credit'
        )
    return record_cap_obligation_settlement(
        obligation, amount_cents, settled_on, method=method,
        reference=reference, note=note, actor=actor,
        idempotency_key=idempotency_key,
    )


def reverse_cap_obligation(obligation, *, reason, actor=None, reference='',
                           as_of=None):
    """Reverse an open obligation by adjustment without editing history."""
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason to reverse this invoice/credit.')
    as_of = as_of or timezone.localdate()
    key_suffix = f'{obligation.pk}:{(reference or "").strip() or as_of.isoformat()}'
    reverse_key = f'cap-obligation-reverse:{key_suffix}'
    existing = CapObligation.objects.filter(idempotency_key=reverse_key).first()
    if existing is not None:
        return existing, True
    remaining_total = obligation.remaining_cents
    if remaining_total <= 0:
        raise ValueError('This cap invoice/credit has no open balance to reverse.')
    remaining_principal = obligation.remaining_principal_cents
    remaining_gst = obligation.remaining_gst_cents
    with transaction.atomic():
        existing = CapObligation.objects.filter(idempotency_key=reverse_key).first()
        if existing is not None:
            return existing, True
        record_cap_obligation_settlement(
            obligation, remaining_total, as_of, method='adjustment',
            reference=reference, note=f'Reversed by adjustment: {reason}',
            actor=actor,
            idempotency_key=f'cap-settlement-reverse:{key_suffix}',
        )
        opposite_direction = (
            'payable' if obligation.direction == 'receivable' else 'receivable'
        )
        reversal, _created = create_cap_obligation(
            obligation.agent,
            origin_file=obligation.origin_file,
            cap_period_start=obligation.cap_period_start,
            cap_period_end=obligation.cap_period_end,
            direction=opposite_direction,
            principal_cents=remaining_principal,
            gst_cents=remaining_gst,
            origin_date=as_of,
            reason=f'Reversal adjustment: {reason}',
            reference=(reference or '').strip(),
            idempotency_key=reverse_key,
            origin_payout=obligation.origin_payout,
            actor=actor,
        )
    return reversal, False


def _legacy_record_id(value):
    if value is None or value == '':
        return None
    if hasattr(value, 'pk'):
        return value.pk
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return value


def reconcile_legacy_cap_records(agent, *, source_key, reason, operator,
                                 disposition='opening_balance',
                                 amount_cents=0, gst_cents=0,
                                 evidence_reference='', source_date=None,
                                 plan_period=None, source_transaction=None,
                                 source_reference='', legacy_contribution=None,
                                 legacy_file_cap_posting=None, legacy_payout=None,
                                 actor=None, dry_run=False):
    """Single audited mapping for legacy cap source records.

    Recognizes a paired ``CapContribution`` and ``FileCapPosting`` as one
    economic event, preventing double counting. ``opening_balance`` appends one
    immutable imported ledger entry; the non-financial dispositions
    (``forecast``, ``uncollected_charge``, ``duplicate_reference``,
    ``zero_value``, ``cancelled_transaction``) create only an immutable audited
    mapping and never create ledger charges, credits/invoices, payouts, Trust
    entries or refunds. Existing legacy records are never updated or deleted.
    """
    from transactions.models import AgentPayout, TransactionFile
    from transactions.services import side_agent_lists
    from agents.models import CapContribution, FileCapPosting

    disposition = (disposition or 'opening_balance').strip()
    valid_dispositions = dict(LegacyCapReconciliation.DISPOSITION_CHOICES)
    if disposition not in valid_dispositions:
        raise ValueError('Choose a valid legacy reconciliation disposition.')
    source_key = (source_key or '').strip()
    reason = (reason or '').strip()
    operator = (operator or '').strip()
    source_reference = (source_reference or '').strip()
    evidence_reference = (evidence_reference or '').strip()
    if not source_key:
        raise ValueError('A stable source key is required for a legacy reconciliation mapping.')
    if len(source_key) > 160:
        raise ValueError('The source key must be 160 characters or fewer.')
    if not reason:
        raise ValueError('A reconciliation reason is required for a legacy reconciliation mapping.')
    if not operator:
        raise ValueError('Operator details are required for a legacy reconciliation mapping.')
    if agent is None or getattr(agent, 'pk', None) is None:
        raise ValueError('An agent is required for a legacy reconciliation mapping.')
    if dry_run and actor is not None and getattr(actor, 'role', None) != 'admin':
        raise PermissionError('Only an administrator can reconcile legacy cap records.')
    try:
        amount_cents = int(amount_cents or 0)
        gst_cents = int(gst_cents or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError('Opening amount and GST must be integer cents.') from exc
    if disposition != 'opening_balance':
        if amount_cents != 0 or gst_cents != 0:
            raise ValueError(
                'Non-financial legacy reconciliation cannot carry a pre-GST amount '
                'or GST. Use disposition=opening_balance only for genuinely '
                'collected cap funds with evidence and approval.'
            )
    else:
        if (amount_cents < 0 and gst_cents > 0) or (amount_cents > 0 and gst_cents < 0):
            raise ValueError('GST must have the same sign as the pre-GST opening amount.')
        if amount_cents == 0 and gst_cents != 0:
            raise ValueError('A zero opening amount cannot carry GST.')

    def _get_legacy(model, value, label):
        record_id = _legacy_record_id(value)
        if record_id is None:
            return None
        record = model.objects.filter(pk=record_id).first()
        if record is None:
            raise ValueError(f'{label} not found.')
        if getattr(record, 'agent_id', None) != agent.pk:
            raise ValueError(f'{label} does not belong to this agent.')
        return record

    contribution_obj = _get_legacy(CapContribution, legacy_contribution, 'Legacy cap contribution')
    posting_obj = _get_legacy(FileCapPosting, legacy_file_cap_posting, 'Legacy file cap posting')
    payout_obj = _get_legacy(AgentPayout, legacy_payout, 'Legacy agent payout')
    if contribution_obj is None and posting_obj is None and payout_obj is None:
        if not source_reference and source_transaction is None:
            raise ValueError(
                'Supply a legacy record reference, source transaction or source reference text.'
            )

    if disposition == 'opening_balance' and amount_cents == 0 and gst_cents == 0:
        if payout_obj is None:
            raise ValueError('An opening cap balance cannot be zero; supply the confirmed amount.')

    ref_file_ids = set()
    if contribution_obj is not None and contribution_obj.transaction_id:
        ref_file_ids.add(contribution_obj.transaction_id)
    if posting_obj is not None and posting_obj.file_id:
        ref_file_ids.add(posting_obj.file_id)
    if payout_obj is not None and payout_obj.file_id:
        ref_file_ids.add(payout_obj.file_id)
    if len(ref_file_ids) > 1:
        raise ValueError(
            'Referenced legacy records point to different transaction files; '
            'review ambiguous history manually.'
        )
    transaction_file = None
    if source_transaction is not None:
        if isinstance(source_transaction, TransactionFile):
            transaction_file = source_transaction
        elif isinstance(source_transaction, int):
            transaction_file = TransactionFile.objects.filter(pk=source_transaction).first()
        else:
            token = str(source_transaction).strip()
            if token.isdigit():
                transaction_file = TransactionFile.objects.filter(pk=int(token)).first()
            else:
                transaction_file = TransactionFile.objects.filter(
                    file_number__iexact=token,
                ).first()
        if transaction_file is None:
            raise ValueError('Source transaction file was not found. Check the reference; no guess was made.')
        if ref_file_ids and transaction_file.pk not in ref_file_ids:
            raise ValueError('Source transaction conflicts with the referenced legacy record(s).')
    elif ref_file_ids:
        transaction_file = TransactionFile.objects.filter(pk=next(iter(ref_file_ids))).first()
        if transaction_file is None:
            raise ValueError('The transaction referenced by the legacy record was not found.')

    if transaction_file is not None:
        side_lists = side_agent_lists(transaction_file)
        participant_ids = {
            member.pk for members in side_lists.values() for member in members
        }
        if agent.pk not in participant_ids and transaction_file.agent_id != agent.pk:
            raise ValueError(
                'The source transaction is not assigned to this agent; review ambiguous history manually.'
            )
    if disposition == 'cancelled_transaction':
        if transaction_file is None or transaction_file.status != 'cancelled':
            raise ValueError(
                'disposition=cancelled_transaction requires a cancelled source transaction file.'
            )
    if disposition == 'opening_balance' and transaction_file is not None and transaction_file.status == 'cancelled':
        raise ValueError(
            'Cancelled transactions cannot receive a collected opening-balance ledger '
            'charge. Preserve the history and reconcile the legacy records '
            'non-financially (for example disposition=cancelled_transaction).'
        )

    # Pair detection: if both legacy source rows exist for the same agent/file
    # and equal legacy amount, require one paired mapping so they cannot be
    # imported twice as separate economic events.
    def _mapped_contribution_ids():
        ids = set(
            LegacyCapReconciliation.objects.filter(
                legacy_contribution__isnull=False,
            ).values_list('legacy_contribution_id', flat=True)
        )
        for entry in CapLedgerEntry.objects.filter(settlement_type='import'):
            detail = entry.calculation_detail or {}
            if detail.get('legacy_contribution_id'):
                try:
                    ids.add(int(detail['legacy_contribution_id']))
                except (TypeError, ValueError):
                    pass
            if detail.get('legacy_record_type') == 'legacy_contribution' and detail.get('legacy_record_id'):
                try:
                    ids.add(int(detail['legacy_record_id']))
                except (TypeError, ValueError):
                    pass
        return ids

    def _mapped_posting_ids():
        ids = set(
            LegacyCapReconciliation.objects.filter(
                legacy_file_cap_posting__isnull=False,
            ).values_list('legacy_file_cap_posting_id', flat=True)
        )
        for entry in CapLedgerEntry.objects.filter(settlement_type='import'):
            detail = entry.calculation_detail or {}
            if detail.get('legacy_file_cap_posting_id'):
                try:
                    ids.add(int(detail['legacy_file_cap_posting_id']))
                except (TypeError, ValueError):
                    pass
            if detail.get('legacy_record_type') == 'legacy_file_cap_posting' and detail.get('legacy_record_id'):
                try:
                    ids.add(int(detail['legacy_record_id']))
                except (TypeError, ValueError):
                    pass
        return ids

    if disposition != 'duplicate_reference' and transaction_file is not None:
        mapped_contrib_ids = _mapped_contribution_ids()
        mapped_posting_ids = _mapped_posting_ids()
        if contribution_obj is not None and posting_obj is None:
            candidates = [
                item for item in FileCapPosting.objects.filter(
                    agent=agent, file=transaction_file,
                ).order_by('pk')
                if item.pk not in mapped_posting_ids
                and posting_obj is None
                and contribution_obj.amount_cents is not None
                and item.amount_cents == contribution_obj.amount_cents
            ]
            if candidates:
                raise ValueError(
                    f'File {transaction_file.file_number} has paired legacy records '
                    f'CapContribution #{contribution_obj.pk} and FileCapPosting '
                    f'#{candidates[0].pk} for the same economic event; include both '
                    'source records in one reconciliation mapping to avoid double counting.'
                )
        if posting_obj is not None and contribution_obj is None:
            candidates = [
                item for item in CapContribution.objects.filter(
                    agent=agent, transaction=transaction_file,
                ).order_by('pk')
                if item.pk not in mapped_contrib_ids
                and posting_obj.amount_cents is not None
                and item.amount_cents == posting_obj.amount_cents
            ]
            if candidates:
                raise ValueError(
                    f'File {transaction_file.file_number} has paired legacy records '
                    f'CapContribution #{candidates[0].pk} and FileCapPosting '
                    f'#{posting_obj.pk} for the same economic event; include both '
                    'source records in one reconciliation mapping to avoid double counting.'
                )

    if plan_period is not None and not isinstance(plan_period, CapPlanPeriod):
        period_value = _legacy_record_id(plan_period)
        plan_period = CapPlanPeriod.objects.filter(pk=period_value).first() if period_value is not None else None
        if plan_period is None:
            raise ValueError('Plan period not found.')
    if plan_period is not None and getattr(plan_period, 'agent_id', None) != agent.pk:
        raise ValueError('The plan period belongs to another agent.')

    if source_date is not None and not isinstance(source_date, date):
        raise ValueError('Enter the source date as YYYY-MM-DD.')
    if transaction_file is not None:
        override = CapDealOverride.objects.filter(file=transaction_file, agent=agent).first()
        confirmed_cap_date, _cap_source, cap_warning = _cap_date_for_file(
            transaction_file, agent, override=override,
        )
        if source_date is not None:
            if confirmed_cap_date is not None and source_date != confirmed_cap_date:
                raise ValueError(
                    'The supplied source date conflicts with the transaction\'s confirmed '
                    'qualifying date; verify the historical evidence before importing.'
                )
            if confirmed_cap_date is None and disposition != 'opening_balance':
                raise ValueError(
                    'The source transaction has no confirmed qualifying date; leave '
                    'source_date blank or confirm the actual date before recording one. '
                    + (cap_warning or '')
                )
        elif confirmed_cap_date is not None:
            source_date = confirmed_cap_date
    if disposition == 'opening_balance':
        if source_date is None:
            raise ValueError(
                'Enter the source date or reference a source transaction with a confirmed date.'
            )
        if plan_period is None:
            plan_period = strict_plan_for_date(agent, source_date)
            if plan_period is None:
                raise ValueError(
                    'No persisted effective-dated plan period covers the source date; '
                    'confirm the plan period before importing an opening cap balance.'
                )
        period_start, period_end = _period_range(plan_period)
        if not (period_start <= source_date <= period_end):
            raise ValueError('The source date is outside the effective-dated cap period.')
    else:
        period_start = period_end = None
        if plan_period is not None and source_date is not None:
            p_start, p_end = _period_range(plan_period)
            if not (p_start <= source_date <= p_end):
                raise ValueError('The source date is outside the selected cap period.')

    legacy_summary = {
        'legacy_contribution_id': contribution_obj.pk if contribution_obj else None,
        'legacy_file_cap_posting_id': posting_obj.pk if posting_obj else None,
        'legacy_payout_id': payout_obj.pk if payout_obj else None,
        'legacy_contribution_amount_cents': (
            contribution_obj.amount_cents if contribution_obj else None
        ),
        'legacy_contribution_period_label': (
            contribution_obj.period_label if contribution_obj else ''
        ),
        'legacy_file_cap_posting_amount_cents': (
            posting_obj.amount_cents if posting_obj else None
        ),
        'legacy_payout_date': (
            payout_obj.payout_date.isoformat() if payout_obj and payout_obj.payout_date else ''
        ),
        'legacy_payout_net_cents': (
            payout_obj.net_payout_cents if payout_obj else None
        ),
    }
    source_count = sum(1 for obj in (contribution_obj, posting_obj, payout_obj) if obj is not None)
    if contribution_obj is not None and posting_obj is not None:
        legacy_record_type = 'paired_legacy_records'
        legacy_record_id = f'{contribution_obj.pk}+{posting_obj.pk}'
    elif contribution_obj is not None and payout_obj is None:
        legacy_record_type = 'legacy_contribution'
        legacy_record_id = contribution_obj.pk
    elif posting_obj is not None and payout_obj is None:
        legacy_record_type = 'legacy_file_cap_posting'
        legacy_record_id = posting_obj.pk
    elif payout_obj is not None and contribution_obj is None and posting_obj is None:
        legacy_record_type = 'legacy_payout'
        legacy_record_id = payout_obj.pk
    elif source_count > 1:
        legacy_record_type = 'compound_legacy_records'
        legacy_record_id = '+'.join(
            str(obj.pk) for obj in (contribution_obj, posting_obj, payout_obj) if obj is not None
        )
    else:
        legacy_record_type = ''
        legacy_record_id = None
    legacy_summary['legacy_record_type'] = legacy_record_type
    legacy_summary['legacy_record_id'] = legacy_record_id

    payout_push_recorded = bool(
        transaction_file is not None and AgentPayout.objects.filter(
            file=transaction_file, kind='payout',
        ).exists()
    )
    warnings = []
    if transaction_file is not None and not payout_push_recorded:
        if disposition == 'opening_balance':
            warnings.append(
                f'No recorded Payout Push exists for {transaction_file.file_number}; do not '
                'assume legacy contributions are collected commission. Confirm evidence '
                'and approval, or use a non-financial disposition such as uncollected_charge.'
            )
        else:
            warnings.append(
                f'No recorded Payout Push exists for {transaction_file.file_number}; '
                f'recording {disposition} as an audited non-financial disposition with '
                'no collected-commission ledger charge or refund/credit.'
            )
    if (
        contribution_obj is not None and posting_obj is not None
        and contribution_obj.amount_cents != posting_obj.amount_cents
    ):
        warnings.append(
            'Paired legacy CapContribution and FileCapPosting source amounts differ; '
            'the single mapping records the explicitly confirmed pre-GST/GST amounts once.'
        )

    equivalent = {
        'agent_id': agent.pk,
        'source_key': source_key,
        'disposition': disposition,
        'amount_cents': amount_cents,
        'gst_cents': gst_cents,
        'source_date': source_date.isoformat() if source_date else '',
        'plan_period_id': plan_period.pk if isinstance(plan_period, CapPlanPeriod) else None,
        'transaction_file_id': transaction_file.pk if transaction_file else None,
        'legacy_contribution_id': contribution_obj.pk if contribution_obj else None,
        'legacy_file_cap_posting_id': posting_obj.pk if posting_obj else None,
        'legacy_payout_id': payout_obj.pk if payout_obj else None,
        'source_reference': source_reference,
        'evidence_reference': evidence_reference,
    }
    existing_mapping = LegacyCapReconciliation.objects.filter(source_key=source_key).first()
    if existing_mapping is not None:
        existing_equiv = {
            'agent_id': existing_mapping.agent_id,
            'source_key': existing_mapping.source_key,
            'disposition': existing_mapping.disposition,
            'amount_cents': existing_mapping.pre_gst_cents,
            'gst_cents': existing_mapping.gst_cents,
            'source_date': existing_mapping.source_date.isoformat() if existing_mapping.source_date else '',
            'plan_period_id': existing_mapping.plan_period_id,
            'transaction_file_id': existing_mapping.transaction_file_id,
            'legacy_contribution_id': existing_mapping.legacy_contribution_id,
            'legacy_file_cap_posting_id': existing_mapping.legacy_file_cap_posting_id,
            'legacy_payout_id': existing_mapping.legacy_payout_id,
            'source_reference': existing_mapping.source_reference,
            'evidence_reference': existing_mapping.evidence_reference,
        }
        if existing_equiv != equivalent:
            raise ValueError(
                'That source key was already imported with different details; '
                'use a new source key for a separate audited mapping.'
            )
        return {
            'already_imported': True,
            'dry_run': bool(dry_run),
            'entry': existing_mapping.ledger_entry,
            'mapping': existing_mapping,
            'values': equivalent,
            'disposition': disposition,
            'warnings': warnings,
            'message': 'This legacy reconciliation mapping already exists; no duplicate created.',
        }

    # Prevent double mapping of either source record through any other key
    # (including old import metadata stored only in calculation_detail).
    def _legacy_already_mapped():
        checks = []
        if contribution_obj is not None:
            checks.append(('legacy contribution', contribution_obj.pk,
                           LegacyCapReconciliation.objects.filter(
                               legacy_contribution=contribution_obj,
                           ).first()))
        if posting_obj is not None:
            checks.append(('legacy file cap posting', posting_obj.pk,
                           LegacyCapReconciliation.objects.filter(
                               legacy_file_cap_posting=posting_obj,
                           ).first()))
        if payout_obj is not None:
            checks.append(('legacy agent payout', payout_obj.pk,
                           LegacyCapReconciliation.objects.filter(
                               legacy_payout=payout_obj,
                           ).first()))
        for label, pk, mapping_obj in checks:
            if mapping_obj is not None:
                raise ValueError(
                    f'That {label} is already mapped by audited reconciliation '
                    f'mapping #{mapping_obj.pk} ({mapping_obj.source_key}); do not '
                    'double-map it.'
                )
        for entry in CapLedgerEntry.objects.filter(settlement_type='import'):
            prior = entry.calculation_detail or {}
            if prior.get('source_key') == source_key:
                raise ValueError('That source key is already used by another opening import.')
            if contribution_obj is not None and (
                str(prior.get('legacy_contribution_id') or '') == str(contribution_obj.pk)
                or (
                    prior.get('legacy_record_type') == 'legacy_contribution'
                    and str(prior.get('legacy_record_id') or '') == str(contribution_obj.pk)
                )
            ):
                raise ValueError(
                    f'That legacy contribution is already mapped by opening import '
                    f'#{entry.pk} ({prior.get("source_key")}); do not double-map it.'
                )
            if posting_obj is not None and (
                str(prior.get('legacy_file_cap_posting_id') or '') == str(posting_obj.pk)
                or (
                    prior.get('legacy_record_type') == 'legacy_file_cap_posting'
                    and str(prior.get('legacy_record_id') or '') == str(posting_obj.pk)
                )
            ):
                raise ValueError(
                    f'That legacy file cap posting is already mapped by opening import '
                    f'#{entry.pk} ({prior.get("source_key")}); do not double-map it.'
                )
            if payout_obj is not None and (
                str(prior.get('legacy_payout_id') or '') == str(payout_obj.pk)
                or (
                    prior.get('legacy_record_type') == 'legacy_payout'
                    and str(prior.get('legacy_record_id') or '') == str(payout_obj.pk)
                )
            ):
                raise ValueError(
                    f'That legacy payout is already mapped by opening import '
                    f'#{entry.pk} ({prior.get("source_key")}); do not double-map it.'
                )
    _legacy_already_mapped()
    idempotency_key = f'cap-opening-import:{source_key}'
    if disposition == 'opening_balance':
        existing_entry = CapLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
        if existing_entry is not None:
            raise ValueError(
                'That source key is already used by an existing imported ledger entry; '
                'review the mapping before creating another.'
            )
    detail = _json_safe({
        'source_key': source_key,
        'source_type': (
            legacy_record_type or 'manual_opening'
            if disposition == 'opening_balance' else disposition
        ),
        'disposition': disposition,
        'source_reference': source_reference,
        'evidence_reference': evidence_reference,
        'source_transaction_id': transaction_file.pk if transaction_file else None,
        'source_transaction_number': transaction_file.file_number if transaction_file else '',
        'payout_push_recorded': payout_push_recorded,
        'operator': operator,
        'reason': reason,
        'pre_gst_cents': amount_cents if disposition == 'opening_balance' else 0,
        'gst_cents': gst_cents if disposition == 'opening_balance' else 0,
        'period_start': period_start.isoformat() if period_start else None,
        'period_end': period_end.isoformat() if period_end else None,
        **legacy_summary,
    })
    proposed_values = {**equivalent, 'detail': detail}
    if dry_run:
        return {
            'already_imported': False,
            'dry_run': True,
            'entry': None,
            'mapping': None,
            'values': equivalent,
            'detail': detail,
            'disposition': disposition,
            'warnings': warnings,
            'message': (
                'Dry run only: no ledger entry or reconciliation mapping was created. '
                'Re-run with --confirm to import.'
            ),
        }
    with transaction.atomic():
        existing_mapping = LegacyCapReconciliation.objects.filter(source_key=source_key).first()
        if existing_mapping is not None:
            return {
                'already_imported': True,
                'dry_run': False,
                'entry': existing_mapping.ledger_entry,
                'mapping': existing_mapping,
                'values': equivalent,
                'disposition': disposition,
                'warnings': warnings,
                'message': 'This legacy reconciliation mapping already exists; no duplicate created.',
            }
        _legacy_already_mapped()
        entry = None
        if disposition == 'opening_balance':
            entry = CapLedgerEntry.objects.create(
                agent=agent,
                deal=transaction_file,
                deal_key=(str(transaction_file.pk) if transaction_file is not None else f'import:{source_key}')[:120],
                plan_period=plan_period,
                cap_period_start=period_start,
                cap_period_end=period_end,
                source_date=source_date,
                entry_type='charge' if amount_cents > 0 else 'adjustment',
                amount_cents=amount_cents,
                gst_cents=gst_cents,
                reason=f'Opening historical cap balance mapping [{source_key}]: {reason}',
                plan_snapshot=_period_snapshot(plan_period),
                calculation_detail=detail,
                settlement_type='import',
                payout_key=f'import:{source_key}'[:160],
                idempotency_key=idempotency_key,
                created_by=actor,
            )
        mapping = LegacyCapReconciliation.objects.create(
            agent=agent,
            transaction_file=transaction_file,
            plan_period=plan_period,
            legacy_contribution=contribution_obj,
            legacy_file_cap_posting=posting_obj,
            legacy_payout=payout_obj,
            ledger_entry=entry,
            source_key=source_key,
            disposition=disposition,
            pre_gst_cents=amount_cents if disposition == 'opening_balance' else 0,
            gst_cents=gst_cents if disposition == 'opening_balance' else 0,
            source_date=source_date,
            reason=reason,
            operator=operator,
            evidence_reference=evidence_reference,
            source_reference=source_reference,
            detail=detail,
            created_by=actor,
        )
        refs_text = ', '.join(
            item for item in (
                f'CapContribution #{contribution_obj.pk}' if contribution_obj else '',
                f'FileCapPosting #{posting_obj.pk}' if posting_obj else '',
                f'AgentPayout #{payout_obj.pk}' if payout_obj else '',
            ) if item
        ) or (transaction_file.file_number if transaction_file else source_reference or 'manual reference')
        if disposition == 'opening_balance':
            AuditLog.record(
                actor, 'Cap opening balance imported', 'CapLedgerEntry', entry.pk,
                f'{agent.full_name}: source {source_key}; disposition opening_balance; '
                f'sources {refs_text}; pre-GST {format_cad_cents(amount_cents)} + GST '
                f'{format_cad_cents(gst_cents)}; period {period_start} – {period_end}; '
                f'source date {source_date}; transaction '
                f'{transaction_file.file_number if transaction_file else source_reference or "reference"} · '
                f'operator {operator}; reason: {reason}. Legacy history was not changed.',
            )
        else:
            AuditLog.record(
                actor, 'Legacy cap records reconciled', 'LegacyCapReconciliation', mapping.pk,
                f'{agent.full_name}: source {source_key}; disposition {disposition}; '
                f'sources {refs_text}; transaction '
                f'{transaction_file.file_number if transaction_file else source_reference or "reference"} · '
                f'operator {operator}; evidence {evidence_reference or "not provided"}; '
                f'reason: {reason}. Non-financial reconciliation only: no ledger, '
                'obligation, payout, Trust entry, credit or refund was created.',
            )
    message = (
        'Opening cap balance mapping imported as one immutable ledger entry and '
        'audited reconciliation mapping.'
        if disposition == 'opening_balance' else
        'Legacy records reconciled with an immutable non-financial audited mapping; '
        'no financial entry was created.'
    )
    return {
        'already_imported': False,
        'dry_run': False,
        'entry': entry,
        'mapping': mapping,
        'values': equivalent,
        'disposition': disposition,
        'warnings': warnings,
        'message': message,
    }


def import_opening_cap_balance(agent, *, source_key, amount_cents=0, gst_cents=0,
                               reason, operator, source_date=None,
                               plan_period=None, source_transaction=None,
                               source_reference='', legacy_record_type='',
                               legacy_record_id=None, legacy_payout_id=None,
                               legacy_contribution_id=None,
                               legacy_file_cap_posting_id=None,
                               evidence_reference='', actor=None, dry_run=False):
    """Backward-compatible financial opening-balance mapping wrapper."""
    legacy_record_type = (legacy_record_type or '').strip()
    if legacy_contribution_id is None and legacy_file_cap_posting_id is None:
        if legacy_record_type == 'legacy_contribution':
            legacy_contribution_id = legacy_record_id
        elif legacy_record_type == 'legacy_file_cap_posting':
            legacy_file_cap_posting_id = legacy_record_id
        elif legacy_record_type == 'legacy_payout':
            legacy_payout_id = legacy_payout_id or legacy_record_id
        elif legacy_record_type not in {'', 'legacy_contribution', 'legacy_file_cap_posting', 'legacy_payout'}:
            raise ValueError('Choose a supported legacy record type.')
        elif legacy_record_type == '' and legacy_record_id not in (None, ''):
            raise ValueError('Provide both legacy_record_type and legacy_record_id together.')
        elif legacy_record_type != '' and legacy_record_id in (None, ''):
            raise ValueError('Provide both legacy_record_type and legacy_record_id together.')
    return reconcile_legacy_cap_records(
        agent,
        source_key=source_key,
        reason=reason,
        operator=operator,
        disposition='opening_balance',
        amount_cents=amount_cents,
        gst_cents=gst_cents,
        evidence_reference=evidence_reference,
        source_date=source_date,
        plan_period=plan_period,
        source_transaction=source_transaction,
        source_reference=source_reference,
        legacy_contribution=legacy_contribution_id,
        legacy_file_cap_posting=legacy_file_cap_posting_id,
        legacy_payout=legacy_payout_id,
        actor=actor,
        dry_run=dry_run,
    )


def simulate_obligations_for_payout(agent, available_net_cents, payout_date=None):
    """Plan automatic application of open invoices/credits on the next payout."""
    config = _config()
    result = {
        'policy_enabled': bool(config.cap_collection_policy_enabled),
        'applications': [],
        'net_adjustment_cents': 0,
        'applied_payable_cents': 0,
        'applied_receivable_cents': 0,
        'preview_only': True,
    }
    if not config.cap_collection_policy_enabled:
        return result
    obligations = list(
        CapObligation.objects.filter(agent=agent).annotate(
            settled_total=Sum('settlements__amount_cents'),
            settled_principal=Sum('settlements__principal_cents'),
            settled_gst=Sum('settlements__gst_cents'),
        ).order_by('origin_date', 'pk')
    )
    # Compute remaining values; apply payable credits first, then receivables.
    open_rows = []
    for obligation in obligations:
        settled = int(obligation.settled_total or 0)
        remaining = max(0, obligation.total_cents - settled)
        if remaining <= 0:
            continue
        open_rows.append((obligation, remaining, settled))
    net_available = int(available_net_cents or 0)
    applications = []
    payable_applied = 0
    receivable_applied = 0
    for obligation, remaining, _settled in open_rows:
        if obligation.direction != 'payable':
            continue
        amount = remaining
        applications.append({
            'obligation': obligation,
            'amount_cents': amount,
            'direction': obligation.direction,
            'method': 'payout_offset',
        })
        net_available += amount
        payable_applied += amount
    for obligation, remaining, _settled in open_rows:
        if obligation.direction != 'receivable':
            continue
        if net_available <= 0:
            continue
        amount = min(remaining, net_available)
        if amount <= 0:
            continue
        applications.append({
            'obligation': obligation,
            'amount_cents': amount,
            'direction': obligation.direction,
            'method': 'payout_offset',
        })
        net_available -= amount
        receivable_applied += amount
    result.update({
        'applications': applications,
        'net_adjustment_cents': payable_applied - receivable_applied,
        'applied_payable_cents': payable_applied,
        'applied_receivable_cents': receivable_applied,
        'available_after_cents': net_available,
    })
    return result


def cap_collection_due_list(as_of=None, *, flag_overdue=False, actor=None):
    """Repeatable outstanding invoice/credit due list with idempotent flagging.

    Day 29 is not yet due; day 30 and later flag the unpaid balance once.  A
    flag is a reminder/status only and never changes the remaining balance or
    treats a message as a payment.
    """
    as_of = as_of or timezone.localdate()
    obligations = list(
        CapObligation.objects.select_related(
            'agent', 'agent__user', 'origin_file', 'origin_payout',
        ).annotate(
            settled_total=Sum('settlements__amount_cents'),
        ).order_by('due_date', 'origin_date', 'pk')
    )
    rows = []
    open_count = overdue_count = newly_flagged = 0
    opened_total = overdue_total = 0
    for obligation in obligations:
        settled = int(obligation.settled_total or 0)
        remaining = max(0, obligation.total_cents - settled)
        if remaining <= 0:
            continue
        open_count += 1
        opened_total += remaining
        is_overdue = as_of >= obligation.due_date
        days_overdue = max(0, (as_of - obligation.due_date).days) if is_overdue else 0
        flagged_now = False
        if is_overdue:
            overdue_count += 1
            overdue_total += remaining
            if flag_overdue and obligation.overdue_flagged_on is None:
                obligation.overdue_flagged_on = as_of
                obligation.save(update_fields=['overdue_flagged_on'])
                AuditLog.record(
                    actor, 'Cap collection due flagged', 'CapObligation',
                    obligation.pk,
                    f'{obligation.agent.full_name} · {obligation.origin_file.file_number} · '
                    f'{obligation.get_direction_display()} · remaining '
                    f'{format_cad_cents(remaining)} · due {obligation.due_date} · '
                    f'flagged {as_of}; reminder/status only, not a payment.',
                )
                newly_flagged += 1
                flagged_now = True
        rows.append({
            'obligation': obligation,
            'agent': obligation.agent,
            'agent_status': obligation.agent.status,
            'agent_departed': obligation.agent.status != 'active',
            'origin_file': obligation.origin_file,
            'cap_period_start': obligation.cap_period_start,
            'cap_period_end': obligation.cap_period_end,
            'direction': obligation.direction,
            'principal_cents': obligation.principal_cents,
            'gst_cents': obligation.gst_cents,
            'total_cents': obligation.total_cents,
            'settled_cents': settled,
            'remaining_cents': remaining,
            'settled_principal_cents': obligation.settled_principal_cents,
            'remaining_principal_cents': obligation.remaining_principal_cents,
            'remaining_gst_cents': obligation.remaining_gst_cents,
            'origin_date': obligation.origin_date,
            'due_date': obligation.due_date,
            'status': 'overdue' if is_overdue else 'open',
            'status_label': 'Overdue — flag for invoicing' if is_overdue else 'Open',
            'days_overdue': days_overdue,
            'overdue_flagged_on': obligation.overdue_flagged_on,
            'flagged_now': flagged_now,
            'reference': obligation.reference,
            'reason': obligation.reason,
        })
    return {
        'as_of': as_of,
        'rows': rows,
        'open_count': open_count,
        'overdue_count': overdue_count,
        'outstanding_total_cents': opened_total,
        'overdue_total_cents': overdue_total,
        'newly_flagged_count': newly_flagged,
        'policy_enabled': bool(_config().cap_collection_policy_enabled),
        'due_days': int(_config().cap_collection_due_days or 30),
    }


# -- standalone reconciliation / collapse --------------------------------


def _reconciliation_lines(agent, period, targets, ledger):
    target_by_key = {row['key']: row for row in targets}
    lines = []
    for row in targets:
        ledger_row = _ledger_lookup(ledger, row['key'])
        if ledger_row is None:
            continue
        target = 0 if row['collapsed'] else int(row['target_cents'])
        target_gst = 0 if row['collapsed'] else int(row.get('gst_cents') or 0)
        already = int(ledger_row.get('amount_cents') or 0)
        already_gst = int(ledger_row.get('gst_cents') or 0)
        diff = target - already
        gst_diff = target_gst - already_gst
        if diff == 0 and gst_diff == 0:
            continue
        row_gst_rate = row.get('gst_rate')
        lines.append({
            'key': row['key'],
            'deal': row.get('deal'),
            'kind': 'adjustment',
            'line_kind': 'standalone_adjustment',
            'cap_date': row['cap_date'],
            'target_cents': target,
            'target_gst_cents': target_gst,
            'already_charged_cents': already,
            'already_charged_gst_cents': already_gst,
            'difference_cents': diff,
            'amount_cents': diff,
            'gst_cents': gst_diff,
            'total_with_gst_cents': diff + gst_diff,
            'gst_rate': row_gst_rate,
            'collapsed': row['collapsed'],
            'reason': (
                'Collapsed deal reversal' if row['collapsed']
                else 'Standalone cap reconciliation adjustment'
            ),
        })
    # Ledger keys that are no longer in current targets still reverse to zero.
    target_key_strings = {str(row['key']) for row in targets}
    for key, ledger_row in ledger.items():
        if str(key) in target_key_strings:
            continue
        if not isinstance(key, int):
            continue
        already = int(ledger_row.get('amount_cents') or 0)
        already_gst = int(ledger_row.get('gst_cents') or 0)
        if not already and not already_gst:
            continue
        lines.append({
            'key': key,
            'deal': None,
            'kind': 'adjustment',
            'line_kind': 'standalone_adjustment',
            'cap_date': _period_range(period)[0],
            'target_cents': 0,
            'target_gst_cents': 0,
            'already_charged_cents': already,
            'already_charged_gst_cents': already_gst,
            'difference_cents': -already,
            'amount_cents': -already,
            'gst_cents': -already_gst,
            'total_with_gst_cents': -(already + already_gst),
            'gst_rate': _gst_rate_for(period),
            'collapsed': True,
            'reason': 'Removed-out deal reversal',
        })
    return lines


def preview_cap_period_reconciliation(agent, period, *, as_of=None):
    """Read-only preview of posted, forecast and pending cap differences."""
    recomputed = recompute_period(agent, period)
    period_start, period_end = _period_range(period)
    lines = _reconciliation_lines(
        agent, period, recomputed['targets'], recomputed['ledger'],
    )
    pending_lines = [
        {
            **line,
            'reason': line['reason'] or 'Pending cap adjustment on next settlement',
        }
        for line in lines
    ]
    net_pre = sum(int(line['amount_cents']) for line in lines)
    net_gst = sum(int(line['gst_cents']) for line in lines)
    return {
        **recomputed,
        'targets_count': len(recomputed['targets']),
        'ledger_count': len(recomputed['period_entries']),
        'ledger_total_cents': sum(e.amount_cents for e in recomputed['period_entries']),
        'ledger_gst_cents': sum(e.gst_cents for e in recomputed['period_entries']),
        'pending_lines': pending_lines,
        'pending_count': len(pending_lines),
        'pending_pre_gst_cents': net_pre,
        'pending_gst_cents': net_gst,
        'pending_total_cents': net_pre + net_gst,
    }


def post_standalone_cap_reconciliation(agent, period, reference, reason, *,
                                       actor=None, trigger_file=None, as_of=None,
                                       deals_override=None):
    """Post standalone adjustments for a collapse/removal and create invoice/credit.

    One atomic outer transaction; repeated reference returns original result
    without duplicates.  Offsetting lines are preserved even when net is zero.
    """
    reference = (reference or '').strip()
    reason = (reason or '').strip()
    if not reference:
        raise ValueError('A standalone cap adjustment reference is required.')
    if not reason:
        raise ValueError('A reason is required for a standalone cap adjustment.')
    period_start, period_end = _period_range(period)
    existing_entries = list(CapLedgerEntry.objects.filter(
        agent=agent, payout_key=reference, settlement_type='standalone',
    ).select_related('deal'))
    if existing_entries:
        obligation = CapObligation.objects.filter(
            idempotency_key=f'cap-obligation-standalone:{agent.pk}:{reference}',
        ).first()
        net_pre = sum(entry.amount_cents for entry in existing_entries)
        net_gst = sum(entry.gst_cents for entry in existing_entries)
        return {
            'already_posted': True,
            'entries': existing_entries,
            'entry': existing_entries[0],
            'obligation': obligation,
            'amount_cents': net_pre,
            'gst_cents': net_gst,
            'total_cents': net_pre + net_gst,
            'agreement': {
                'status': 'invoice_or_credit_required',
                'amount_cents': net_pre,
            },
        }
    if deals_override is not None:
        targets = calculate_targets(
            deals_override, period, cap_start=period_start, cap_end=period_end,
        )
        ledger = ledger_totals_for_period(agent, period_start, period_end)
        blockers = []
    else:
        recomputed = recompute_period(agent, period)
        blockers = recomputed['blockers']
        targets = recomputed['targets']
        ledger = recomputed['ledger']
    if blockers:
        raise ValueError(' '.join(blockers))
    lines = _reconciliation_lines(agent, period, targets, ledger)
    if not lines:
        return {
            'already_posted': False, 'entries': [], 'entry': None,
            'obligation': None, 'amount_cents': 0, 'gst_cents': 0,
            'total_cents': 0, 'lines': [],
            'agreement': {'status': 'no_adjustment_required', 'amount_cents': 0},
        }
    net_pre = sum(int(line['amount_cents']) for line in lines)
    net_gst = sum(int(line['gst_cents']) for line in lines)
    net_total = net_pre + net_gst
    target_by_key = {row['key']: row for row in targets}
    origin_file = trigger_file
    if origin_file is None:
        for line in lines:
            if line.get('deal') is not None:
                origin_file = line['deal']
                break
    if origin_file is None:
        from transactions.models import TransactionFile
        first_key = lines[0]['key']
        origin_file = TransactionFile.objects.filter(pk=first_key).first()
    origin_date = as_of or timezone.localdate()
    with transaction.atomic():
        existing_entries = list(CapLedgerEntry.objects.filter(
            agent=agent, payout_key=reference, settlement_type='standalone',
        ).select_related('deal'))
        if existing_entries:
            obligation = CapObligation.objects.filter(
                idempotency_key=f'cap-obligation-standalone:{agent.pk}:{reference}',
            ).first()
            return {
                'already_posted': True, 'entries': existing_entries,
                'entry': existing_entries[0], 'obligation': obligation,
                'amount_cents': sum(e.amount_cents for e in existing_entries),
                'gst_cents': sum(e.gst_cents for e in existing_entries),
                'total_cents': sum(e.amount_cents + e.gst_cents for e in existing_entries),
                'agreement': {
                    'status': 'invoice_or_credit_required',
                    'amount_cents': sum(e.amount_cents for e in existing_entries),
                },
            }
        obligation = None
        if net_total != 0 and origin_file is not None:
            direction = 'payable' if net_total < 0 else 'receivable'
            obligation, _created = create_cap_obligation(
                agent,
                origin_file=origin_file,
                cap_period_start=period_start,
                cap_period_end=period_end,
                direction=direction,
                principal_cents=abs(net_pre),
                gst_cents=abs(net_gst),
                origin_date=origin_date,
                reason=reason,
                reference=reference,
                idempotency_key=f'cap-obligation-standalone:{agent.pk}:{reference}',
                actor=actor,
            )
        created = []
        for line in lines:
            target_row = _lookup_target(target_by_key, line['key']) or {}
            created.append(_create_ledger_line(
                agent, period, target_row, line,
                payout_reference=reference, actor=actor,
                obligation=obligation, settlement_type='standalone',
                reason=line.get('reason') or reason,
            ))
        AuditLog.record(
            actor, 'Standalone commission cap reconciliation posted',
            'AgentProfile', agent.pk,
            f'{agent.full_name}: reference {reference}; {len(created)} line(s); '
            f'net pre-GST {format_cad_cents(net_pre)} + GST {format_cad_cents(net_gst)} '
            f'= {format_cad_cents(net_total)}; cap period {period_start} – '
            f'{period_end}; reason: {reason}.',
        )
    return {
        'already_posted': False,
        'entries': created,
        'entry': created[0] if created else None,
        'obligation': obligation,
        'amount_cents': net_pre,
        'gst_cents': net_gst,
        'total_cents': net_total,
        'lines': lines,
        'agreement': {
            'status': 'invoice_or_credit_required',
            'amount_cents': net_pre,
        },
    }


def reconcile_cancelled_file(transaction_file, *, actor, reason, effective_date=None):
    """Post standalone cap corrections for a valid cancellation/collapse.

    Covers both a previously charged deal and a never-charged earlier deal
    whose removal changes targets of other already-charged deals in the same
    agent/period.  One idempotent reference per agent-period.
    """
    from transactions.services import side_agent_lists

    results = []
    targets_to_reconcile = {}
    period_entries = list(
        CapLedgerEntry.objects.filter(deal=transaction_file).select_related(
            'agent', 'plan_period',
        )
    )
    for entry in period_entries:
        agent = entry.agent
        period = entry.plan_period or strict_plan_for_date(agent, entry.cap_period_start)
        if period is None:
            snapshot = entry.plan_snapshot or {}
            period = {
                'plan': snapshot.get('plan', agent.plan),
                'split_percentage': snapshot.get('split_percentage', agent.split_percentage),
                'fixed_fee_cents': snapshot.get('fixed_fee_cents', agent.fixed_fee_cents),
                'annual_cap_cents': snapshot.get('annual_cap_cents', agent.annual_cap_cents),
                'fee_after_cap_cents': snapshot.get(
                    'fee_after_cap_cents', agent.fee_after_cap_cents,
                ),
                'gst_rate': snapshot.get('gst_rate', _config().gst_rate),
                'effective_from': entry.cap_period_start,
                'effective_to': entry.cap_period_end,
            }
        key = (
            agent.pk,
            _period_range(period)[0].isoformat(),
            _period_range(period)[1].isoformat(),
        )
        targets_to_reconcile[key] = (agent, period)

    # Even if this file was never charged, it may have consumed a forecast
    # target position before later charged deals in the same period.
    agents = []
    for side_agents in side_agent_lists(transaction_file).values():
        for agent in side_agents:
            if agent is not None and agent.pk not in {a.pk for a in agents}:
                agents.append(agent)
    for agent in agents:
        share = get_deal_share(transaction_file, agent)
        if not share['participates']:
            continue
        override = CapDealOverride.objects.filter(
            file=transaction_file, agent=agent,
        ).first()
        cap_date, _source, _warning = _cap_date_for_file(
            transaction_file, agent, override=override,
        )
        if cap_date is None:
            continue
        period = carryforward_plan_for_date(agent, cap_date)
        if period is None:
            continue
        period_start, period_end = _period_range(period)
        has_ledger = CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start=period_start,
        ).exists()
        if not has_ledger:
            continue
        key = (agent.pk, period_start.isoformat(), period_end.isoformat())
        targets_to_reconcile[key] = (agent, period)

    for key in sorted(targets_to_reconcile):
        agent, period = targets_to_reconcile[key]
        period_start, period_end = _period_range(period)
        reference = f'cap-cancel:{transaction_file.pk}:{agent.pk}:{period_start.isoformat()}'
        try:
            result = post_standalone_cap_reconciliation(
                agent, period, reference,
                f'File {transaction_file.file_number} cancelled: {reason}',
                actor=actor, trigger_file=transaction_file,
                as_of=effective_date or timezone.localdate(),
            )
        except ValueError as exc:
            AuditLog.record(
                actor, 'Cap cancellation reconciliation blocked',
                'TransactionFile', transaction_file.pk,
                f'{transaction_file.file_number} · {agent.full_name} · cap period '
                f'{period_start} – {period_end}: {exc}',
            )
            result = {'blocked': str(exc), 'reference': reference}
        result['agent'] = agent
        result['period_start'] = period_start
        result['period_end'] = period_end
        results.append(result)
    return results


def post_collapsed_deal_adjustment(agent, period, collapsed_key, deals, *,
                                   reference, actor=None):
    """Backwards-compatible collapse helper routed through standalone posting."""
    normalized_deals = []
    for deal in deals:
        if isinstance(deal, dict):
            item = dict(deal)
            if item.get('key', item.get('pk')) == collapsed_key:
                item['collapsed'] = True
            normalized_deals.append(item)
        else:
            normalized_deals.append(deal)
    result = post_standalone_cap_reconciliation(
        agent, period, reference,
        'Collapsed deal credit/invoice adjustment',
        actor=actor, as_of=(_period_range(period)[0] if not isinstance(period, dict) else period.get('effective_from')),
        deals_override=normalized_deals,
    )
    if result.get('entry') is None:
        raise ValueError('This collapsed deal has no posted charges to adjust.')
    return result
