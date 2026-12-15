"""Agent commission-plan services. Financial values stay in the service layer."""
import calendar
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from agents.models import (
    AgentCommissionRecord, AgentMonthlyDue, AgentMonthlyDuePayment, AgentProfile,
    CommissionPlanHistory, FileCapPosting,
)
from core.models import AuditLog, BusinessConfig
from core.money import (
    apply_percentage, format_cad_cents, format_percentage, from_cents, to_cents,
)


def plan_terms_snapshot(agent: AgentProfile) -> dict:
    return {
        'plan': agent.plan,
        'fixed_fee_cents': agent.fixed_fee_cents,
        'monthly_fee_cents': agent.monthly_fee_cents,
        'split_percentage': agent.split_percentage,
        'annual_cap_cents': agent.annual_cap_cents,
        'fee_after_cap_cents': agent.fee_after_cap_cents,
    }


def ensure_initial_history(agent: AgentProfile, actor=None):
    if agent.plan_history.exists():
        return None
    return CommissionPlanHistory.objects.create(
        agent=agent,
        effective_from=date.today(),
        changed_by=actor,
        **plan_terms_snapshot(agent),
    )


def record_plan_change(agent: AgentProfile, before: dict, actor=None):
    after = plan_terms_snapshot(agent)
    if before == after:
        return None
    return CommissionPlanHistory.objects.create(
        agent=agent,
        effective_from=date.today(),
        changed_by=actor,
        **after,
    )


def cap_reset_policy(agent: AgentProfile) -> str:
    """Configured reset policy, falling back when a join date is unavailable."""
    policy = BusinessConfig.get_singleton().cap_reset_policy or 'calendar_year'
    if policy == 'joining_anniversary' and not agent.date_joined_cb:
        return 'calendar_year'
    return policy


def cap_period_bounds(agent: AgentProfile, today: date = None) -> tuple:
    """Current yearly cap window for this agent.

    Calendar-year resets every 1 January. Joining-anniversary resets on the
    month/day of Date Joined CB Elite. A missing join date falls back to the
    calendar year rather than guessing.
    """
    today = today or date.today()
    policy = cap_reset_policy(agent)
    if policy == 'joining_anniversary':
        month, day = agent.date_joined_cb.month, agent.date_joined_cb.day
        year = today.year
        start = date(year, month, min(day, calendar.monthrange(year, month)[1]))
        if start > today:
            previous = year - 1
            start = date(previous, month, min(day, calendar.monthrange(previous, month)[1]))
    else:
        start = date(today.year, 1, 1)
    next_year = start.year + 1
    next_start = date(
        next_year, start.month,
        min(start.day, calendar.monthrange(next_year, start.month)[1]),
    )
    return start, next_start - timedelta(days=1)


def effective_cap_accumulated(agent: AgentProfile, today: date = None) -> int:
    """Read the current period's accumulated charges without writing.

    A stored period from an earlier year reads as zero until
    ``ensure_cap_period`` persists the rollover.
    """
    start, _ = cap_period_bounds(agent, today)
    if agent.cap_period_start and agent.cap_period_start < start:
        return 0
    return agent.cap_accumulated_cents or 0


def ensure_cap_period(agent: AgentProfile, today: date = None) -> bool:
    """Persist the yearly rollover. Returns True when a reset was written."""
    start, _ = cap_period_bounds(agent, today)
    if agent.cap_period_start is None:
        agent.cap_period_start = start
        agent.save(update_fields=['cap_period_start'])
        return False
    if agent.cap_period_start < start:
        agent.cap_accumulated_cents = 0
        agent.cap_period_start = start
        agent.save(update_fields=['cap_accumulated_cents', 'cap_period_start'])
        return True
    return False


def draft_cap_charges(agent: AgentProfile, records: list, today: date = None) -> int:
    """Illustrative cap impact of saved commission records not yet posted.

    Mirrors the office breakdown: the percentage charge is limited by the
    remaining room and the after-cap fee is not a cap contribution.
    """
    if agent.plan != 'split' or not agent.annual_cap_cents:
        return 0
    accumulated = effective_cap_accumulated(agent, today)
    annual_cap = agent.annual_cap_cents
    ordered = sorted(records, key=lambda record: (record.transaction.created_at, record.pk))
    total = 0
    for record in ordered:
        if FileCapPosting.objects.filter(
            file_id=record.transaction_id, agent=agent
        ).exists():
            continue
        percentage = record.split_percentage if record.split_percentage is not None else agent.split_percentage
        charge = to_cents(apply_percentage(from_cents(record.commission_cents), percentage))
        room = max(0, annual_cap - accumulated)
        if room <= 0:
            continue
        contribution = min(charge, room)
        total += contribution
        accumulated += contribution
    return total


def cap_snapshot(agent: AgentProfile, draft_charges_cents: int = 0, today: date = None) -> dict:
    """Read-only cap progress for the current yearly period.

    ``draft_charges_cents`` lets an admin page show the illustrative impact of
    finalized files whose charges are recorded but not posted yet. No money is
    posted here.
    """
    start, end = cap_period_bounds(agent, today)
    reset_policy = cap_reset_policy(agent)
    accumulated = effective_cap_accumulated(agent, today)
    annual_cap = agent.annual_cap_cents
    remaining = max(0, annual_cap - accumulated)
    draft = max(0, draft_charges_cents or 0)
    projected = min(annual_cap, accumulated + draft) if annual_cap else accumulated + draft
    return {
        'accumulated_cents': accumulated,
        'annual_cap_cents': annual_cap,
        'remaining_cents': remaining,
        'draft_charges_cents': draft,
        'projected_cents': projected,
        'remaining_after_draft_cents': max(0, annual_cap - projected),
        'accumulated': from_cents(accumulated),
        'annual_cap': from_cents(annual_cap),
        'remaining': from_cents(remaining),
        'draft_charges': from_cents(draft),
        'projected': from_cents(projected),
        'remaining_after_draft': from_cents(max(0, annual_cap - projected)),
        'progress_percent': min(100, round(accumulated / annual_cap * 100, 1)) if annual_cap else 0,
        'projected_progress_percent': min(100, round(projected / annual_cap * 100, 1)) if annual_cap else 0,
        'period_start': start,
        'period_end': end,
        'next_reset': end + timedelta(days=1),
        'reset_policy': reset_policy,
        'reset_policy_label': (
            'Joining anniversary' if reset_policy == 'joining_anniversary' else 'Calendar year'
        ),
    }


def sync_commission_record(transaction_file, breakdown: dict):
    """Replace one agent's draft figures for this file.

    Incomplete drafts have no saved figures; that agent's stale row is removed
    instead. A Dual file with two agents keeps one row per agent.
    """
    agent = breakdown['agent']
    if not breakdown['complete']:
        AgentCommissionRecord.objects.filter(
            transaction=transaction_file, agent=agent
        ).delete()
        return None
    record, _ = AgentCommissionRecord.objects.update_or_create(
        transaction=transaction_file, agent=agent,
        defaults={
            'agent_id': breakdown['agent'].pk,
            'commission_cents': breakdown['commission_cents'],
            'office_split_cents': breakdown['office_split_cents'],
            'final_pay_cents': breakdown['final_pay_cents'],
            'deduction_cents': breakdown.get('deduction_cents', 0),
            'deduction_comment': breakdown.get('deduction_comment', ''),
            'plan': breakdown['plan'],
            'split_percentage': breakdown['split_percentage'],
            'fixed_fee_cents': breakdown['fixed_fee_cents'],
            'annual_cap_cents': breakdown['annual_cap_cents'],
            'fee_after_cap_cents': breakdown['fee_after_cap_cents'],
            'represented_sides': ','.join(breakdown['sides_used']),
        },
    )
    return record


def agent_earnings_summary(agent: AgentProfile, today: date = None) -> dict:
    """Commission recorded for one agent across finalized files.

    Records are written at finalization when the represented billing figures
    are complete, and refreshed whenever a billing draft is saved. Finalized
    files without figures are listed separately instead of inventing money.
    """
    valid_records = agent.commission_records.exclude(
        transaction__status__in=['void', 'cancelled'],
    )
    totals = valid_records.aggregate(
        commission=Sum('commission_cents'),
        office_split=Sum('office_split_cents'),
        final_pay=Sum('final_pay_cents'),
        deduction=Sum('deduction_cents'),
    )
    commission = totals['commission'] or 0
    office_split = totals['office_split'] or 0
    final_pay = totals['final_pay'] or 0
    deduction = totals['deduction'] or 0
    net_final_pay = final_pay - deduction
    side_labels = {'buyer': 'Buyer', 'seller': 'Seller'}
    saved = list(valid_records.select_related('transaction').all())
    posted_file_ids = set(
        FileCapPosting.objects.filter(agent=agent).values_list('file_id', flat=True)
    )
    records = []
    for record in saved:
        sides = [name for name in ('buyer', 'seller') if name in record.represented_sides.split(',')]
        records.append({
            'file_pk': record.transaction_id,
            'file_number': record.transaction.file_number,
            'address': record.transaction.address,
            'sides': record.represented_sides,
            'sides_label': ' + '.join(side_labels.get(name, name.title()) for name in sides) or '—',
            'plan': record.plan,
            'commission': from_cents(record.commission_cents),
            'office_split': from_cents(record.office_split_cents),
            'final_pay': from_cents(record.final_pay_cents),
            'deduction': from_cents(record.deduction_cents),
            'deduction_comment': record.deduction_comment,
            'net_final_pay': from_cents(record.final_pay_cents - record.deduction_cents),
            'cap_posted': record.transaction_id in posted_file_ids,
        })

    recorded_file_ids = {record.transaction_id for record in saved}
    from transactions.services import files_for_agent

    pending_files = []
    for file in files_for_agent(agent).filter(status='active').exclude(pk__in=recorded_file_ids):
        pending_files.append({
            'file_pk': file.pk,
            'file_number': file.file_number,
            'address': file.address,
        })

    draft_cap_cents = draft_cap_charges(agent, saved, today)
    return {
        'file_count': len(records),
        'pending_count': len(pending_files),
        'pending_files': pending_files,
        'commission_cents': commission,
        'office_split_cents': office_split,
        'final_pay_cents': final_pay,
        'deduction_cents': deduction,
        'net_final_pay_cents': net_final_pay,
        'draft_cap_cents': draft_cap_cents,
        'commission': from_cents(commission),
        'office_split': from_cents(office_split),
        'final_pay': from_cents(final_pay),
        'deduction': from_cents(deduction),
        'net_final_pay': from_cents(net_final_pay),
        'draft_cap': from_cents(draft_cap_cents),
        'records': records,
    }


DUE_STATUS_LABELS = {
    'unpaid': 'Unpaid',
    'part_paid': 'Part paid',
    'paid': 'Paid',
}


def due_status(amount_cents: int, paid_cents: int) -> str:
    """Derived status; a due is never stored as paid or unpaid."""
    if paid_cents <= 0:
        return 'unpaid'
    if paid_cents >= amount_cents:
        return 'paid'
    return 'part_paid'


def due_paid_cents(due: AgentMonthlyDue) -> int:
    total = due.payments.aggregate(total=Sum('amount_cents'))['total']
    return total or 0


def due_remaining_cents(due: AgentMonthlyDue) -> int:
    paid = due_paid_cents(due)
    return max(0, due.amount_cents - paid)


def parse_due_month(value, today: date = None) -> date:
    """Normalise a 'YYYY-MM' value (or a date) to the first of that month.

    Invalid or missing values fall back to the current month so the agent list
    never errors because of a stale query string.
    """
    today = today or date.today()
    if isinstance(value, date):
        return value.replace(day=1)
    if value:
        try:
            year, month = str(value).split('-')[:2]
            return date(int(year), int(month), 1)
        except (TypeError, ValueError):
            pass
    return today.replace(day=1)


def monthly_due_ledger(agent: AgentProfile, dues=None, focus_period: date = None) -> dict:
    """Read-only monthly dues ledger for one agent.

    Remaining balances are derived from payments so no authoritative money is
    stored twice. ``dues`` lets a caller pass an already-prefetched queryset.
    ``focus_period`` marks the month being collected and reports older debt
    separately so the agent list can show one clear monthly action.
    """
    if dues is None:
        if 'monthly_dues' in getattr(agent, '_prefetched_objects_cache', {}):
            # The agent list prefetches dues and payments for every row.
            dues = agent.monthly_dues.all()
        else:
            dues = agent.monthly_dues.prefetch_related('payments')
    focus_period = focus_period.replace(day=1) if focus_period else None
    rows = []
    charged = paid = 0
    earlier_outstanding = 0
    focus_row = None
    next_due = None
    for due in dues:
        payments = list(due.payments.all())
        paid_cents = sum(payment.amount_cents for payment in payments)
        remaining_cents = max(0, due.amount_cents - paid_cents)
        status = due_status(due.amount_cents, paid_cents)
        row = {
            'due': due,
            'period_value': due.period.strftime('%Y-%m'),
            'period_label': f'{due.period:%b %Y}',
            'amount_cents': due.amount_cents,
            'paid_cents': paid_cents,
            'remaining_cents': remaining_cents,
            'amount': from_cents(due.amount_cents),
            'paid': from_cents(paid_cents),
            'remaining': from_cents(remaining_cents),
            'status': status,
            'status_label': DUE_STATUS_LABELS[status],
            'payments': [
                {
                    'pk': payment.pk,
                    'amount_cents': payment.amount_cents,
                    'amount': from_cents(payment.amount_cents),
                    'received_on': payment.received_on,
                    'cheque_date': payment.cheque_date,
                    'note': payment.note,
                }
                for payment in payments
            ],
            'last_payment_on': payments[-1].received_on if payments else None,
        }
        rows.append(row)
        charged += due.amount_cents
        paid += paid_cents
        if focus_period is not None:
            if due.period == focus_period:
                focus_row = row
            elif due.period < focus_period:
                earlier_outstanding += remaining_cents
        if next_due is None and remaining_cents:
            next_due = row
    outstanding = max(0, charged - paid)
    return {
        'rows': rows,
        'due_count': len(rows),
        'charged_cents': charged,
        'paid_cents': paid,
        'outstanding_cents': outstanding,
        'charged': from_cents(charged),
        'paid': from_cents(paid),
        'outstanding': from_cents(outstanding),
        'next_due': next_due,
        'focus_row': focus_row,
        'earlier_outstanding_cents': earlier_outstanding,
        'earlier_outstanding': from_cents(earlier_outstanding),
    }


def monthly_due_month_summary(agent_ids, period: date) -> dict:
    """Collection totals for one month across the currently filtered agents."""
    period = period.replace(day=1)
    dues = AgentMonthlyDue.objects.filter(agent_id__in=agent_ids, period=period)
    charged = dues.aggregate(total=Sum('amount_cents'))['total'] or 0
    paid = AgentMonthlyDuePayment.objects.filter(
        due__in=dues,
    ).aggregate(total=Sum('amount_cents'))['total'] or 0
    charged_agents = dues.values('agent_id').distinct().count()
    outstanding = max(0, charged - paid)
    return {
        'period': period,
        'period_label': f'{period:%B %Y}',
        'agent_count': len(agent_ids),
        'charged_agents': charged_agents,
        'charged_cents': charged,
        'paid_cents': paid,
        'outstanding_cents': outstanding,
        'charged': from_cents(charged),
        'paid': from_cents(paid),
        'outstanding': from_cents(outstanding),
    }


def add_monthly_due(agent: AgentProfile, period: date, amount_cents: int,
                    note: str = '', actor=None) -> AgentMonthlyDue:
    """Create one admin-entered monthly due. One due per agent per month."""
    period = period.replace(day=1)
    if amount_cents <= 0:
        raise ValidationError('Enter a monthly due amount greater than zero.')
    if AgentMonthlyDue.objects.filter(agent=agent, period=period).exists():
        raise ValidationError(
            f'A monthly due already exists for {period:%B %Y}.'
        )
    with transaction.atomic():
        due = AgentMonthlyDue.objects.create(
            agent=agent,
            period=period,
            amount_cents=amount_cents,
            note=(note or '').strip(),
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Monthly due added', 'AgentMonthlyDue', due.pk,
            f'{agent.full_name} · {period:%B %Y} · {format_cad_cents(amount_cents)}',
        )
    return due


def record_due_payment(due: AgentMonthlyDue, amount_cents: int, received_on: date,
                       cheque_date=None, note: str = '',
                       actor=None) -> AgentMonthlyDuePayment:
    """Record a full or partial payment against a due.

    Payments may never exceed the derived remaining balance. The check runs
    inside the write transaction so a second concurrent request cannot push the
    balance negative on SQLite's serialized writes.
    """
    if amount_cents <= 0:
        raise ValidationError('Enter a payment amount greater than zero.')
    with transaction.atomic():
        remaining = due_remaining_cents(due)
        if amount_cents > remaining:
            raise ValidationError(
                'The payment cannot exceed the remaining balance of '
                f'{format_cad_cents(remaining)}.'
            )
        payment = AgentMonthlyDuePayment.objects.create(
            due=due,
            amount_cents=amount_cents,
            received_on=received_on,
            cheque_date=cheque_date,
            note=(note or '').strip(),
            recorded_by=actor,
        )
        AuditLog.record(
            actor, 'Monthly due payment recorded', 'AgentMonthlyDue', due.pk,
            f'{due.agent.full_name} · {due.period:%B %Y} · '
            f'{format_cad_cents(amount_cents)} received {received_on:%d %b %Y} · '
            f'remaining {format_cad_cents(remaining - amount_cents)}',
        )
    return payment


def delete_due_payment(payment: AgentMonthlyDuePayment, actor=None):
    """Remove a mistakenly recorded payment and audit the reversal."""
    due = payment.due
    summary = (
        f'{due.agent.full_name} · {due.period:%B %Y} · '
        f'{format_cad_cents(payment.amount_cents)} received '
        f'{payment.received_on:%d %b %Y} (deleted)'
    )
    with transaction.atomic():
        payment.delete()
        AuditLog.record(actor, 'Monthly due payment deleted', 'AgentMonthlyDue', due.pk, summary)


def update_monthly_due_amount(due: AgentMonthlyDue, amount_cents: int,
                              actor=None) -> AgentMonthlyDue:
    """Correct a mistyped due amount while no payment has been recorded."""
    if amount_cents <= 0:
        raise ValidationError('Enter a monthly due amount greater than zero.')
    with transaction.atomic():
        paid = due_paid_cents(due)
        if paid:
            raise ValidationError(
                'The amount cannot be changed after a payment has been recorded.'
            )
        before = due.amount_cents
        if before == amount_cents:
            return due
        due.amount_cents = amount_cents
        due.save(update_fields=['amount_cents', 'updated_at'])
        AuditLog.record(
            actor, 'Monthly due amount updated', 'AgentMonthlyDue', due.pk,
            f'{due.agent.full_name} · {due.period:%B %Y} · '
            f'{format_cad_cents(before)} → {format_cad_cents(amount_cents)}',
        )
    return due


def plan_display(agent: AgentProfile) -> str:
    if agent.plan == 'fixed':
        display = f'Fixed — {from_cents(agent.fixed_fee_cents):,.2f} CAD per transaction'
        if agent.monthly_fee_cents:
            display += f' + {from_cents(agent.monthly_fee_cents):,.2f} CAD monthly'
        return display
    display = f'Split — {format_percentage(agent.split_percentage)} % / cap {from_cents(agent.annual_cap_cents):,.2f} CAD'
    if agent.monthly_fee_cents:
        display += f' + {from_cents(agent.monthly_fee_cents):,.2f} CAD monthly'
    return display
