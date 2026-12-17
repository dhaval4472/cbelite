"""Reviewable commission-cap engine implementing the client's Dec 2026 spec.

The existing calculator/posting flow remains untouched for existing data.
These services implement the spec's pure calculation, effective-dated plan
periods, append-only ledger entries, payout adjustments and idempotent payout
posting. The cap-period trigger date remains configurable/unconfirmed in
BusinessConfig; callers pass an explicit trigger/date set and the report shows
condition/offer, billing-push, possession and close dates separately.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from agents.models import (
    AgentProfile, CapLedgerEntry, CapPlanPeriod, CommissionPlanHistory,
)
from core.models import AuditLog, BusinessConfig
from core.money import apply_percentage, from_cents, round_money, to_cents


def _period_end_for_start(start):
    return date(start.year, 12, 31)


def create_plan_period(agent, *, plan, effective_from, split_percentage=None,
                       fixed_fee_cents=0, annual_cap_cents=1_000_000,
                       fee_after_cap_cents=25_000, gst_rate=None,
                       effective_to=None, actor=None):
    """Create or validate one plan/cap period (dates and money in cents)."""
    if plan not in dict(AgentProfile.PLAN_CHOICES):
        raise ValueError('Unknown plan type.')
    if split_percentage is not None and (
        split_percentage < 0 or split_percentage > 100
    ):
        raise ValueError('Split percentage must be between 0 and 100.')
    if annual_cap_cents < 0 or fee_after_cap_cents < 0 or fixed_fee_cents < 0:
        raise ValueError('Plan amounts cannot be negative.')
    if gst_rate is None:
        gst_rate = BusinessConfig.get_singleton().gst_rate
    if effective_to is None:
        effective_to = _period_end_for_start(effective_from)
    if effective_to < effective_from:
        raise ValueError('Plan period end cannot be before its start.')
    return CapPlanPeriod.objects.create(
        agent=agent,
        plan=plan,
        split_percentage=split_percentage,
        fixed_fee_cents=fixed_fee_cents,
        annual_cap_cents=annual_cap_cents,
        fee_after_cap_cents=fee_after_cap_cents,
        gst_rate=gst_rate,
        effective_from=effective_from,
        effective_to=effective_to,
        created_by=actor,
    )


def plan_change_effective_date(requested_date):
    """Spec: mid-month changes start on the first day of the next month."""
    if requested_date.day == 1:
        return requested_date
    if requested_date.month == 12:
        return date(requested_date.year + 1, 1, 1)
    return date(requested_date.year, requested_date.month + 1, 1)


def change_plan(agent, requested_date, *, plan, split_percentage=None,
                fixed_fee_cents=0, annual_cap_cents=1_000_000,
                fee_after_cap_cents=25_000, gst_rate=None, actor=None):
    """Schedule a plan change; old plan remains through the end of the month.

    A fresh cap period starts effective_from (with GST rate) and ends Dec 31.
    Previously posted ledger entries are never changed. If a period with the
    same start already has posted ledger entries, this refuses to rewrite it;
    a second change in one month updates an unused future period only.
    """
    effective_from = plan_change_effective_date(requested_date)
    previous = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__lt=effective_from,
    ).order_by('-effective_from').first()
    later = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__gte=effective_from,
    ).order_by('effective_from')
    if later.exists():
        first_later = later.first()
        if first_later.effective_from == effective_from and not CapLedgerEntry.objects.filter(
            agent=agent, plan_period=first_later,
        ).exists() and not CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start__gte=first_later.effective_from,
            cap_period_start__lte=first_later.effective_to or effective_from,
        ).exists():
            # Multiple changes in the same month: update the unused future
            # period rather than creating duplicate concurrent periods.
            first_later.plan = plan
            first_later.split_percentage = split_percentage
            first_later.fixed_fee_cents = fixed_fee_cents
            first_later.annual_cap_cents = annual_cap_cents
            first_later.fee_after_cap_cents = fee_after_cap_cents
            if gst_rate is not None:
                first_later.gst_rate = gst_rate
            first_later.effective_to = _period_end_for_start(effective_from)
            first_later.created_by = actor or first_later.created_by
            first_later.save()
            return first_later
        raise ValueError(
            'A later plan period already has posted ledger entries. '
            'Review the backdated/multiple plan change manually.'
        )
    if previous is not None and (
        previous.effective_to is None or previous.effective_to >= effective_from
    ):
        if CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start=previous.effective_from,
        ).exists() or CapLedgerEntry.objects.filter(
            agent=agent, plan_period=previous,
        ).exists():
            # The old plan is already posted; close it at the day before the
            # new period but never change its terms or posted charges.
            previous.effective_to = effective_from - timedelta(days=1)
            previous.save(update_fields=['effective_to'])
        else:
            previous.effective_to = effective_from - timedelta(days=1)
            previous.save(update_fields=['effective_to'])
    return create_plan_period(
        agent,
        plan=plan,
        effective_from=effective_from,
        split_percentage=split_percentage,
        fixed_fee_cents=fixed_fee_cents,
        annual_cap_cents=annual_cap_cents,
        fee_after_cap_cents=fee_after_cap_cents,
        gst_rate=gst_rate,
        actor=actor,
    )


def plan_for_date(agent, on_date):
    period = CapPlanPeriod.objects.filter(
        agent=agent, effective_from__lte=on_date,
    ).filter(
        models_q_or_none(on_date),
    ).order_by('-effective_from').first()
    if period is not None:
        return period
    # Read-only fallback from existing saved plan history/profile when no spec
    # period has been created yet.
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
            'gst_rate': BusinessConfig.get_singleton().gst_rate,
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
        'gst_rate': BusinessConfig.get_singleton().gst_rate,
        'effective_from': date(on_date.year, 1, 1),
        'effective_to': date(on_date.year, 12, 31),
        'fallback': True,
    }


def models_q_or_none(on_date):
    from django.db.models import Q
    return Q(effective_to__isnull=True) | Q(effective_to__gte=on_date)


def _period_value(period, key):
    if isinstance(period, dict):
        return period.get(key)
    return getattr(period, key)


def _commission_for_deal(deal):
    if isinstance(deal, dict):
        actual = deal.get('actual_commission_cents')
        expected = deal.get('expected_commission_cents')
        return actual if actual is not None else (expected or 0)
    return getattr(deal, 'commission_cents', 0) or 0


def _deal_key(deal):
    if isinstance(deal, dict):
        return deal.get('key', deal.get('pk', deal.get('id')))
    return getattr(deal, 'pk', None)


def _deal_cap_date(deal, trigger_mode='condition_or_offer'):
    if isinstance(deal, dict):
        if deal.get('cap_date') is not None:
            return deal['cap_date']
        if trigger_mode == 'billing_push' and deal.get('billing_pushed_on'):
            return deal['billing_pushed_on']
        if deal.get('condition_removal_date'):
            return deal['condition_removal_date']
        for key in (
            'mortgage_condition_date', 'inspection_condition_date',
            'lawyer_condition_date', 'other_condition_date',
        ):
            if deal.get(key):
                return deal[key]
        return deal.get('offer_date')
    if trigger_mode == 'billing_push' and getattr(deal, 'billing_pushed_on', None):
        return deal.billing_pushed_on
    condition_dates = [
        getattr(deal, field, None) for field in (
            'condition_removal_date', 'mortgage_condition_date',
            'inspection_condition_date', 'lawyer_condition_date',
            'other_condition_date',
        )
    ]
    prepared = [value for value in condition_dates if value is not None]
    if prepared:
        return max(prepared)
    return getattr(deal, 'offer_date', None)


def _deal_created(deal):
    if isinstance(deal, dict):
        return deal.get('created_at') or datetime.min.replace(tzinfo=timezone.get_current_timezone())
    return getattr(deal, 'created_at', None) or datetime.min.replace(tzinfo=timezone.get_current_timezone())


def _deal_collapsed(deal):
    if isinstance(deal, dict):
        return bool(deal.get('collapsed') or deal.get('status') == 'collapsed')
    return getattr(deal, 'status', None) in {'collapsed', 'cancelled'}


def gst_for(amount_cents, gst_rate):
    if amount_cents is None:
        return 0
    return to_cents(round_money(from_cents(amount_cents) * Decimal(str(gst_rate or 0))))


def calculate_targets(deals, period=None, *, cap_start=None, cap_end=None,
                      trigger_mode='condition_or_offer'):
    """Run the client cap algorithm over one agent's cap period.

    Returns a list of target dicts sorted by (cap date, created time, stable
    key). Collapsed deals are excluded from cap consumption and get target 0
    if included by the caller separately.
    """
    cap_start = cap_start or _period_value(period, 'effective_from') or (
        deals[0]['cap_date'] if deals and isinstance(deals[0], dict) else date.today()
    )
    cap_end = cap_end or _period_value(period, 'effective_to') or _period_end_for_start(cap_start)
    if period is None:
        raise ValueError('A plan period is required.')
    annual_cap = int(_period_value(period, 'annual_cap_cents') or 0)
    fee = int(_period_value(period, 'fee_after_cap_cents') or 0)
    plan = _period_value(period, 'plan')
    rate = _period_value(period, 'split_percentage')
    fixed = int(_period_value(period, 'fixed_fee_cents') or 0)
    gst_rate = _period_value(period, 'gst_rate') or Decimal('0.05')

    prepared = []
    for index, deal in enumerate(deals):
        cap_date = _deal_cap_date(deal, trigger_mode)
        if cap_date is None:
            continue
        if cap_date < cap_start or cap_date > cap_end:
            continue
        if _deal_collapsed(deal):
            prepared.append((cap_date, _deal_created(deal), _deal_key(deal), deal, True))
        else:
            prepared.append((cap_date, _deal_created(deal), _deal_key(deal), deal, False))
    prepared.sort(key=lambda row: (
        row[0], row[1], str(row[2]) if row[2] is not None else '',
    ))

    remaining = annual_cap
    results = []
    for cap_date, created_at, key, deal, collapsed in prepared:
        commission_cents = 0 if collapsed else int(_commission_for_deal(deal) or 0)
        if plan == 'fixed':
            normal = fixed
        else:
            normal = to_cents(apply_percentage(from_cents(commission_cents), rate or 0))
        if collapsed:
            target = toward = 0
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
        remaining = remaining - toward
        gst = gst_for(target, gst_rate)
        results.append({
            'key': key,
            'deal': deal if not isinstance(deal, dict) else deal.get('deal'),
            'cap_date': cap_date,
            'created_at': created_at,
            'collapsed': collapsed,
            'commission_cents': commission_cents,
            'normal_cents': normal,
            'target_cents': target,
            'toward_cap_cents': toward,
            'gst_cents': gst,
            'total_with_gst_cents': target + gst,
            'remaining_before_cents': remaining_before,
            'remaining_after_cents': remaining,
        })
    return results


def preview_charge(plan_period, commission_cents, prior_accumulated_cents=0):
    """Compute one charge/toward-cap preview under the spec rules."""
    from decimal import Decimal as _D
    remaining = max(0, int(plan_period['annual_cap_cents']) - prior_accumulated_cents)
    if plan_period['plan'] == 'fixed':
        normal = int(plan_period['fixed_fee_cents'])
    else:
        normal = to_cents(apply_percentage(
            from_cents(commission_cents), plan_period.get('split_percentage') or _D('0'),
        ))
    fee = int(plan_period['fee_after_cap_cents'])
    if remaining <= 0:
        target = fee
        toward = 0
    elif normal < remaining:
        target = normal
        toward = normal
    else:
        target = max(remaining, fee)
        toward = min(target, remaining)
    return {
        'normal_cents': normal,
        'target_cents': target,
        'toward_cap_cents': toward,
        'remaining_after_cents': remaining - toward,
        'gst_cents': gst_for(target, plan_period.get('gst_rate') or _D('0.05')),
    }


def ledger_totals_for_period(agent, cap_start, cap_end):
    totals = {}
    rows = CapLedgerEntry.objects.filter(
        agent=agent, cap_period_start=cap_start, cap_period_end=cap_end,
    ).values('deal_id').annotate(total=Sum('amount_cents'), gst=Sum('gst_cents'))
    for row in rows:
        totals[row['deal_id']] = {
            'amount_cents': row['total'] or 0,
            'gst_cents': row['gst'] or 0,
        }
    return totals


def calculate_payout_adjustment(targets, ledger_totals, payout_deal_key,
                                commission_payout_cents=None, gst_rate=Decimal('0.05')):
    """Spec payout formula: current deal target plus adjustments on charged deals."""
    by_key = {row['key']: row for row in targets}
    if payout_deal_key not in by_key:
        raise ValueError('The payout deal is not in this cap period.')
    payout_target = by_key[payout_deal_key]['target_cents']
    ledger_payout = (ledger_totals.get(payout_deal_key) or {}).get('amount_cents', 0)
    adjustments = []
    diff_total = 0
    for key, target_row in by_key.items():
        if key == payout_deal_key:
            continue
        already = ledger_totals.get(key)
        if already is None:
            continue
        target = 0 if target_row['collapsed'] else target_row['target_cents']
        diff = target - already['amount_cents']
        if diff:
            adjustments.append({
                'key': key,
                'deal': target_row.get('deal'),
                'cap_date': target_row['cap_date'],
                'target_cents': target,
                'already_charged_cents': already['amount_cents'],
                'difference_cents': diff,
                'gst_cents': gst_for(diff, gst_rate),
            })
            diff_total += diff
    deduction = payout_target - ledger_payout + diff_total
    deduction_gst = gst_for(deduction, gst_rate)
    invoice = 0
    if commission_payout_cents is not None and deduction > commission_payout_cents:
        invoice = deduction - commission_payout_cents
    return {
        'deal_key': payout_deal_key,
        'target_cents': payout_target,
        'already_charged_cents': ledger_payout,
        'adjustments': adjustments,
        'adjustment_total_cents': diff_total,
        'deduction_cents': deduction,
        'deduction_gst_cents': deduction_gst,
        'deduction_with_gst_cents': deduction + deduction_gst,
        'credit_cents': max(0, -deduction),
        'invoice_cents': invoice,
    }


def post_cap_payout(agent, period, payout_deal_key, deals, payout_reference, *,
                    payout_commission_cents=None, trigger_mode='condition_or_offer',
                    actor=None, collapsed_keys=None):
    """Post one payout's charges and adjustments atomically and idempotently.

    Previously posted ledger entries are never edited or deleted. Repeating the
    same payout_reference returns the existing result without double-posting.
    Only the payout deal and already-charged deals receive entries; unrelated
    unpaid deals are not posted as if paid.
    """
    if not payout_reference:
        raise ValueError('A payout reference is required.')
    if CapLedgerEntry.objects.filter(
        agent=agent, payout_key=payout_reference,
    ).exists():
        entries = list(CapLedgerEntry.objects.filter(
            agent=agent, payout_key=payout_reference,
        ))
        pre_gst = sum(entry.amount_cents for entry in entries)
        gst = sum(entry.gst_cents for entry in entries)
        return {
            'already_posted': True,
            'entries': entries,
            'deduction_cents': pre_gst,
            'deduction_gst_cents': gst,
            'credit_cents': max(0, -pre_gst),
            'invoice_cents': 0,
        }
    cap_start = period['effective_from'] if isinstance(period, dict) else period.effective_from
    cap_end = period['effective_to'] if isinstance(period, dict) else period.effective_to
    collapsed_keys = set(collapsed_keys or ())
    normalized_deals = []
    for deal in deals:
        if isinstance(deal, dict):
            item = dict(deal)
            if item.get('key', item.get('pk')) in collapsed_keys:
                item['collapsed'] = True
        else:
            item = deal
        normalized_deals.append(item)
    targets = calculate_targets(
        normalized_deals, period, cap_start=cap_start, cap_end=cap_end,
        trigger_mode=trigger_mode,
    )
    target_by_key = {row['key']: row for row in targets}
    if payout_deal_key not in target_by_key:
        raise ValueError('The payout deal is not in this plan cap period.')
    ledger = ledger_totals_for_period(agent, cap_start, cap_end)
    gst_rate = period['gst_rate'] if isinstance(period, dict) else period.gst_rate
    adjustment = calculate_payout_adjustment(
        targets, ledger, payout_deal_key,
        commission_payout_cents=payout_commission_cents, gst_rate=gst_rate,
    )
    rows_to_create = []
    payout_target = target_by_key[payout_deal_key]
    # Charge/credit the payout deal to bring its ledger to target.
    current_payout_ledger = (ledger.get(payout_deal_key) or {}).get('amount_cents', 0)
    payout_diff = payout_target['target_cents'] - current_payout_ledger
    if payout_diff:
        rows_to_create.append({
            'key': payout_deal_key,
            'type': 'charge' if payout_diff > 0 else 'adjustment',
            'amount_cents': payout_diff,
            'reason': 'Payout cap charge' if payout_diff > 0 else 'Payout cap adjustment',
        })
    for adj in adjustment['adjustments']:
        rows_to_create.append({
            'key': adj['key'],
            'type': 'adjustment',
            'amount_cents': adj['difference_cents'],
            'reason': 'Cap recalculation adjustment on previously charged deal',
        })
    deal_by_key = {row['key']: row for row in targets}
    try:
        with transaction.atomic():
            created = []
            for row in rows_to_create:
                target_row = deal_by_key[row['key']]
                deal_obj = target_row.get('deal')
                deal_id = getattr(deal_obj, 'pk', None)
                if deal_id is None and target_row.get('key') is not None:
                    # Dict deal keys are usually TransactionFile pks.
                    deal_id = target_row['key'] if isinstance(target_row['key'], int) else None
                gst = gst_for(row['amount_cents'], gst_rate)
                created.append(CapLedgerEntry.objects.create(
                    agent=agent,
                    deal_id=deal_id,
                    plan_period=period if not isinstance(period, dict) else None,
                    cap_period_start=cap_start,
                    cap_period_end=cap_end,
                    entry_type=row['type'],
                    amount_cents=row['amount_cents'],
                    gst_cents=gst,
                    reason=row['reason'],
                    payout_key=payout_reference,
                    idempotency_key=(
                        f'cap-payout:{agent.pk}:{payout_reference}:'
                        f'{row["key"]}:{row["type"]}'
                    ),
                    created_by=actor,
                ))
            AuditLog.record(
                actor, 'Commission cap payout posted', 'AgentProfile', agent.pk,
                f'Payout reference {payout_reference}: {adjustment["deduction_cents"]} cents '
                f'pre-GST cap deduction, {adjustment["deduction_gst_cents"]} cents GST.',
            )
    except IntegrityError:
        entries = list(CapLedgerEntry.objects.filter(
            agent=agent, payout_key=payout_reference,
        ))
        pre_gst = sum(entry.amount_cents for entry in entries)
        gst = sum(entry.gst_cents for entry in entries)
        return {
            'already_posted': True,
            'entries': entries,
            'deduction_cents': pre_gst,
            'deduction_gst_cents': gst,
            'credit_cents': max(0, -pre_gst),
            'invoice_cents': 0,
        }
    return {
        'already_posted': False,
        'entries': created,
        'deduction_cents': adjustment['deduction_cents'],
        'deduction_gst_cents': adjustment['deduction_gst_cents'],
        'credit_cents': max(0, -adjustment['deduction_cents']),
        'invoice_cents': max(
            0,
            adjustment['deduction_cents'] - (payout_commission_cents or 0),
        ) if payout_commission_cents is not None else adjustment['invoice_cents'],
        'adjustment': adjustment,
    }


def post_collapsed_deal_adjustment(agent, period, collapsed_key, deals, *,
                                   reference, actor=None):
    """Create an explicit credit/adjustment for a collapsed previously charged deal.

    A collapsed deal with no payout is never silently erased from history.
    """
    cap_start = period['effective_from'] if isinstance(period, dict) else period.effective_from
    cap_end = period['effective_to'] if isinstance(period, dict) else period.effective_to
    reason = f'Collapsed deal credit/invoice adjustment'
    idem = f'cap-collapse:{agent.pk}:{reference}:{collapsed_key}'
    existing = CapLedgerEntry.objects.filter(
        agent=agent, idempotency_key=idem,
    ).first()
    if existing is not None:
        return {
            'already_posted': True, 'entry': existing,
            'agreement': {
                'status': 'invoice_or_credit_required',
                'amount_cents': existing.amount_cents,
            },
        }
    ledger = ledger_totals_for_period(agent, cap_start, cap_end)
    already = (ledger.get(collapsed_key) or {}).get('amount_cents', 0)
    if not already:
        raise ValueError('This collapsed deal has no posted charges to adjust.')
    agreement = {'status': 'invoice_or_credit_required', 'amount_cents': -already}
    deal_id = collapsed_key if isinstance(collapsed_key, int) else None
    gst_rate = period['gst_rate'] if isinstance(period, dict) else period.gst_rate
    try:
        with transaction.atomic():
            entry = CapLedgerEntry.objects.create(
                agent=agent,
                deal_id=deal_id,
                plan_period=period if not isinstance(period, dict) else None,
                cap_period_start=cap_start,
                cap_period_end=cap_end,
                entry_type='adjustment',
                amount_cents=-already,
                gst_cents=gst_for(-already, gst_rate),
                reason=reason,
                payout_key=reference,
                idempotency_key=idem,
                created_by=actor,
            )
    except IntegrityError:
        entry = CapLedgerEntry.objects.get(idempotency_key=idem)
        return {'already_posted': True, 'entry': entry, 'agreement': agreement}
    return {'already_posted': False, 'entry': entry, 'agreement': agreement}
