"""Read-only agent financial reports (GST and upcoming commission/cap).

Uses saved BillingSide values and existing commission/cap tables only. No
report writes money or changes billing. Forecast and actual/closed bases are
always shown separately; the cap trigger mode remains unconfirmed until the
brokerage confirms the conflicting dates in the source documents.
"""
from datetime import date, datetime
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from agents.models import CapContribution, CapLedgerEntry
from agents.cap_engine import calculate_targets, plan_for_date, preview_charge
from billing.models import BillingSide
from billing.services import agent_sides, billing_accessible
from core.money import from_cents
from transactions.services import files_for_agent, side_agents


def _file_agent_side_names(transaction_file, agent):
    mapping = agent_sides(transaction_file)
    for side_agent, side_names in mapping.items():
        if side_agent is not None and side_agent.pk == agent.pk:
            return list(side_names)
    return []


def file_financials_for_agent(transaction_file, agent):
    """Sum this agent's represented BillingSide saved draft values only."""
    side_names = _file_agent_side_names(transaction_file, agent)
    sides = {
        side.side: side for side in BillingSide.objects.filter(
            file=transaction_file, side__in=side_names,
        )
    }
    commission = gst = total = 0
    has_data = bool(side_names)
    incomplete = []
    used_sides = []
    for side_name in side_names:
        side = sides.get(side_name)
        if (
            side is None or side.calculation_state != 'draft'
            or side.commission_amount_cents is None
            or side.gst_cents is None
            or side.total_cents is None
        ):
            has_data = False
            incomplete.append(side_name)
            continue
        commission += side.commission_amount_cents
        gst += side.gst_cents
        total += side.total_cents
        used_sides.append(side_name)
    return {
        'has_data': has_data and bool(used_sides) and not incomplete,
        'commission_cents': commission if used_sides else None,
        'gst_cents': gst if used_sides else None,
        'total_cents': total if used_sides else None,
        'sides': [name for name in ('buyer', 'seller') if name in side_names],
        'used_sides': used_sides,
        'incomplete_sides': incomplete,
    }


def _row_for_file(transaction_file, agent, date_value, date_basis, basis_label):
    financials = file_financials_for_agent(transaction_file, agent)
    return {
        'file': transaction_file,
        'file_number': transaction_file.file_number,
        'address': transaction_file.address,
        'date': date_value,
        'date_basis': date_basis,
        'basis_label': basis_label,
        'status_label': transaction_file.get_status_display(),
        'sides_label': ' + '.join(
            name.title() for name in financials['sides']
        ) or '—',
        'commission_cents': financials['commission_cents'],
        'gst_cents': financials['gst_cents'],
        'total_cents': financials['total_cents'],
        'has_data': financials['has_data'],
        'incomplete_sides': financials['incomplete_sides'],
        'created_on': transaction_file.created_at.date(),
        'billing_pushed_on': transaction_file.billing_pushed_on,
        'offer_date': transaction_file.offer_date,
        'condition_date': _condition_trigger_date(transaction_file),
        'possession_date': transaction_file.possession_date,
        'close_date': transaction_file.close_date,
    }


def _condition_trigger_date(transaction_file):
    """Spec candidate trigger: latest condition date, else offer accepted date."""
    dates = [
        getattr(transaction_file, field_name, None)
        for field_name in (
            'condition_removal_date', 'mortgage_condition_date',
            'inspection_condition_date', 'lawyer_condition_date',
            'other_condition_date',
        )
    ]
    present = [value for value in dates if value is not None]
    if present:
        return max(present)
    return transaction_file.offer_date


def _agent_files(agent):
    return list(
        files_for_agent(agent).filter(review_status='approved')
        .exclude(status__in=['void', 'cancelled'])
        .select_related('agent', 'buyer_agent', 'seller_agent')
        .distinct()
    )


def _sum_rows(rows):
    return {
        'commission_cents': sum(row['commission_cents'] for row in rows if row['commission_cents'] is not None),
        'gst_cents': sum(row['gst_cents'] for row in rows if row['gst_cents'] is not None),
        'total_cents': sum(row['total_cents'] for row in rows if row['total_cents'] is not None),
    }


def agent_gst_report(agent, start, end):
    """Agent-only GST report for a selected date range.

    Two clearly separate bases are returned:
    - ``closed_rows``: admin-recorded Sold files with a Close Date in range.
      The brokerage has not confirmed whether "paid/closed" means both paid
      and closed or either, or which date controls; these are provisional
      closed-basis figures, not final paid GST.
    - ``forecast_rows``: files pushed to billing with possession in range
      that are not yet Sold; forecast only, never money received or paid.
    """
    files = _agent_files(agent)
    closed_rows = []
    forecast_rows = []
    missing_billing = 0
    for transaction_file in files:
        if (
            transaction_file.status == 'sold'
            and transaction_file.close_date is not None
            and start <= transaction_file.close_date <= end
        ):
            row = _row_for_file(
                transaction_file, agent, transaction_file.close_date,
                'Close date', 'Closed / Sold file — provisional GST basis',
            )
            if not row['has_data']:
                missing_billing += 1
            closed_rows.append(row)
            continue
        if (
            transaction_file.status != 'sold'
            and transaction_file.billing_pushed_on is not None
            and transaction_file.possession_date is not None
            and start <= transaction_file.possession_date <= end
        ):
            row = _row_for_file(
                transaction_file, agent, transaction_file.possession_date,
                'Possession date', 'Forecast — not paid or received',
            )
            if not row['has_data']:
                missing_billing += 1
            forecast_rows.append(row)
    closed_rows.sort(key=lambda row: (row['date'], row['file_number']))
    forecast_rows.sort(key=lambda row: (row['date'], row['file_number']))
    closed_totals = _sum_rows(closed_rows)
    forecast_totals = _sum_rows(forecast_rows)
    return {
        'start': start,
        'end': end,
        'closed_rows': closed_rows,
        'forecast_rows': forecast_rows,
        'closed_totals': closed_totals,
        'forecast_totals': forecast_totals,
        'closed_count': len(closed_rows),
        'forecast_count': len(forecast_rows),
        'missing_billing_count': missing_billing,
        'inclusion_rule_unconfirmed': True,
    }


def _cap_preview_rows(rows, agent, cap_year, date_field, date_label):
    """Provisional per-file cap preview under one candidate trigger date.

    Uses the saved BillingSide pre-GST commission and current effective plan
    terms. It never posts ledger entries and is explicitly labelled provisional
    until the cap trigger date precedence is confirmed.
    """
    plan_period = plan_for_date(agent, date(cap_year, 12, 31))
    if isinstance(plan_period, dict):
        period_dict = {
            'plan': plan_period['plan'],
            'split_percentage': plan_period['split_percentage'],
            'fixed_fee_cents': plan_period['fixed_fee_cents'],
            'annual_cap_cents': plan_period['annual_cap_cents'],
            'fee_after_cap_cents': plan_period['fee_after_cap_cents'],
            'gst_rate': plan_period['gst_rate'],
            'effective_from': plan_period['effective_from'],
            'effective_to': plan_period['effective_to'],
        }
    else:
        period_dict = {
            'plan': plan_period.plan,
            'split_percentage': plan_period.split_percentage,
            'fixed_fee_cents': plan_period.fixed_fee_cents,
            'annual_cap_cents': plan_period.annual_cap_cents,
            'fee_after_cap_cents': plan_period.fee_after_cap_cents,
            'gst_rate': plan_period.gst_rate,
            'effective_from': plan_period.effective_from,
            'effective_to': plan_period.effective_to,
        }
    period_start = period_dict['effective_from']
    if period_start.year < cap_year:
        period_start = date(cap_year, 1, 1)
    period_end = date(cap_year, 12, 31)
    eligible = []
    for row in rows:
        candidate_date = row.get(date_field)
        if candidate_date is None or candidate_date.year != cap_year:
            continue
        if not row['has_data'] or row['commission_cents'] is None:
            continue
        eligible.append((candidate_date, row))
    eligible.sort(key=lambda pair: (pair[0], pair[1]['created_on'], pair[1]['file_number']))
    remaining = period_dict['annual_cap_cents']
    previews = []
    for candidate_date, row in eligible:
        charge = preview_charge(period_dict, row['commission_cents'], period_dict['annual_cap_cents'] - remaining)
        remaining = charge['remaining_after_cents']
        previews.append({
            'row': row,
            'date_field': date_field,
            'cap_date': candidate_date,
            'date_label': date_label,
            'commission_cents': row['commission_cents'],
            'target_cents': charge['target_cents'],
            'toward_cap_cents': charge['toward_cap_cents'],
            'gst_cents': charge['gst_cents'],
            'total_with_gst_cents': charge['target_cents'] + charge['gst_cents'],
            'normal_cents': charge['normal_cents'],
        })
    totals = {
        'target_cents': sum(item['target_cents'] for item in previews),
        'toward_cap_cents': sum(item['toward_cap_cents'] for item in previews),
        'gst_cents': sum(item['gst_cents'] for item in previews),
        'total_with_gst_cents': sum(item['total_with_gst_cents'] for item in previews),
    }
    return {
        'label': date_label,
        'date_field': date_field,
        'plan_period': period_dict,
        'period_start': period_start,
        'period_end': period_end,
        'previews': previews,
        'totals': totals,
        'count': len(previews),
        'annual_cap_cents': period_dict['annual_cap_cents'],
        'remaining_cents': remaining,
    }


def agent_upcoming_commission_report(agent, year):
    """Year-selected upcoming commission, GST and provisional cap views.

    Upcoming commission is grouped by possession year for files pushed to
    billing (the client example puts a March 2026 possession in the 2026 view).
    Cap previews are shown by both candidate trigger dates — condition/offer
    and billing push — because the source documents conflict; neither is
    posted or presented as confirmed.
    """
    start = date(year, 1, 1)
    end = date(year, 12, 31)
    files = _agent_files(agent)
    all_rows = []
    upcoming_rows = []
    closed_rows = []
    for transaction_file in files:
        financials = file_financials_for_agent(transaction_file, agent)
        condition_date = _condition_trigger_date(transaction_file)
        date_value = transaction_file.possession_date or transaction_file.close_date
        row = {
            'file': transaction_file,
            'file_number': transaction_file.file_number,
            'address': transaction_file.address,
            'status_label': transaction_file.get_status_display(),
            'sides_label': ' + '.join(name.title() for name in financials['sides']) or '—',
            'commission_cents': financials['commission_cents'],
            'gst_cents': financials['gst_cents'],
            'total_cents': financials['total_cents'],
            'has_data': financials['has_data'],
            'incomplete_sides': financials['incomplete_sides'],
            'created_on': transaction_file.created_at.date(),
            'billing_pushed_on': transaction_file.billing_pushed_on,
            'offer_date': transaction_file.offer_date,
            'condition_date': condition_date,
            'possession_date': transaction_file.possession_date,
            'close_date': transaction_file.close_date,
        }
        all_rows.append(row)
        if (
            transaction_file.status != 'sold'
            and transaction_file.billing_pushed_on is not None
            and transaction_file.possession_date is not None
            and start <= transaction_file.possession_date <= end
        ):
            upcoming_rows.append(row)
        if (
            transaction_file.status == 'sold'
            and transaction_file.close_date is not None
            and start <= transaction_file.close_date <= end
        ):
            closed_rows.append(row)
    upcoming_rows.sort(key=lambda row: (row['possession_date'], row['file_number']))
    closed_rows.sort(key=lambda row: (row['close_date'], row['file_number']))
    cap_condition = _cap_preview_rows(
        all_rows, agent, year, 'condition_date',
        'Condition removal / accepted offer date (client cap spec)',
    )
    cap_push = _cap_preview_rows(
        all_rows, agent, year, 'billing_pushed_on',
        'Billing push date (client example)',
    )
    posted_ledger = list(
        CapLedgerEntry.objects.filter(
            agent=agent, cap_period_start__year=year,
        ).select_related('deal').order_by('posted_at', 'pk')
    )
    legacy_posted = list(
        CapContribution.objects.filter(
            agent=agent, created_at__year=year,
        ).select_related('transaction').order_by('created_at', 'pk')
    )
    # Existing posted/commission records are shown separately from forecasts.
    recorded_rows = []
    for row in closed_rows:
        recorded_rows.append(row)
    return {
        'year': year,
        'start': start,
        'end': end,
        'upcoming_rows': upcoming_rows,
        'closed_rows': closed_rows,
        'recorded_rows': recorded_rows,
        'upcoming_totals': _sum_rows(upcoming_rows),
        'closed_totals': _sum_rows(closed_rows),
        'upcoming_count': len(upcoming_rows),
        'closed_count': len(closed_rows),
        'missing_billing_count': sum(1 for row in upcoming_rows + closed_rows if not row['has_data']),
        'cap_condition': cap_condition,
        'cap_push': cap_push,
        'cap_trigger_mode': _cap_trigger_mode(),
        'posted_cap_ledger': posted_ledger,
        'posted_cap_ledger_total_cents': sum(entry.amount_cents for entry in posted_ledger),
        'legacy_posted_cap': legacy_posted,
        'legacy_posted_cap_total_cents': sum(item.amount_cents for item in legacy_posted),
        'year_options': agent_report_years(agent, year),
    }


def _cap_trigger_mode():
    from core.models import BusinessConfig
    return BusinessConfig.get_singleton().cap_trigger_mode


def agent_report_years(agent, selected_year=None):
    years = set()
    current_year = timezone.localdate().year
    years.update(range(current_year - 3, current_year + 3))
    for transaction_file in _agent_files(agent):
        for value in (
            transaction_file.billing_pushed_on,
            transaction_file.possession_date,
            transaction_file.close_date,
            transaction_file.offer_date,
            transaction_file.created_at.date(),
        ):
            if value is not None:
                years.add(value.year)
    if selected_year is not None:
        years.add(int(selected_year))
    return sorted(years, reverse=True)
