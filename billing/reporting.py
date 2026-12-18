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
from core.money import from_cents, round_money, to_cents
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
    # Proposed payout-date basis: actual posted AgentPayout Push records.
    from transactions.models import AgentPayout
    payout_rows = []
    for payout in AgentPayout.objects.filter(
        agent=agent, payout_date__gte=start, payout_date__lte=end,
    ).select_related('file').order_by('payout_date', 'pk'):
        payout_rows.append({
            'payout': payout,
            'file': payout.file,
            'file_number': payout.file.file_number,
            'address': payout.file.address,
            'date': payout.payout_date,
            'commission_cents': payout.gross_commission_cents,
            'gst_cents': payout.gst_cents,
            'total_cents': payout.total_commission_cents,
            'kind_label': payout.get_kind_display(),
            'net_payout_cents': payout.net_payout_cents,
        })
    return {
        'start': start,
        'end': end,
        'payout_rows': payout_rows,
        'payout_count': len(payout_rows),
        'payout_totals': {
            'commission_cents': sum(r['commission_cents'] for r in payout_rows),
            'gst_cents': sum(r['gst_cents'] for r in payout_rows),
            'total_cents': sum(r['total_cents'] for r in payout_rows),
        },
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


def _agent_side_share(transaction_file, agent):
    """Return per-agent BillingSide shares, honoring co-agent allocations.

    Returns dict with gross_before_gst_cents, gst_cents, total_cents, sides,
    allocation_pending (True when a multi-agent side has no explicit rule,
    preventing full duplication).
    """
    from decimal import Decimal
    from billing.models import BillingSide
    from transactions.models import FileAgentAllocation
    from transactions.services import side_agent_lists
    from billing.services import represented_sides, agent_sides

    represented = represented_sides(transaction_file)
    side_lists = side_agent_lists(transaction_file)
    own_sides = [
        name for name in ('buyer', 'seller')
        if name in represented and agent in side_lists.get(name, [])
    ]
    if not own_sides:
        return {
            'gross_before_gst_cents': None, 'gst_cents': None,
            'total_cents': None, 'sides': [], 'allocation_pending': False,
        }
    gross = gst = total = 0
    allocation_pending = False
    for side_name in own_sides:
        agents_on_side = side_lists.get(side_name, [])
        side = BillingSide.objects.filter(file=transaction_file, side=side_name).first()
        if side is None or side.calculation_state != 'draft' or side.commission_amount_cents is None:
            return {
                'gross_before_gst_cents': None, 'gst_cents': None,
                'total_cents': None, 'sides': own_sides,
                'allocation_pending': False,
            }
        side_gross = side.commission_amount_cents or 0
        side_gst = side.gst_cents or 0
        side_total = side.total_cents or 0
        if len(agents_on_side) > 1:
            allocations = {
                item.agent_id: item for item in FileAgentAllocation.objects.filter(
                    file=transaction_file, side=side_name,
                )
            }
            if any(member.pk not in allocations for member in agents_on_side):
                allocation_pending = True
                return {
                    'gross_before_gst_cents': None, 'gst_cents': None,
                    'total_cents': None, 'sides': own_sides,
                    'allocation_pending': True,
                }
            shares = []
            for member in agents_on_side:
                allocation = allocations[member.pk]
                if allocation.allocation_type == 'fixed':
                    amount = allocation.fixed_amount_cents or 0
                else:
                    amount = to_cents(round_money(
                        from_cents(side_gross) * Decimal(allocation.percentage or 0)
                        / Decimal('100')
                    ))
                shares.append((member, amount))
            total_share_pre = sum(amount for _, amount in shares) or 1
            remaining_gst = side_gst or 0
            gross_share = 0
            gst_share = 0
            for idx, (member, amount) in enumerate(shares):
                if idx == len(shares) - 1:
                    member_gst = remaining_gst
                else:
                    member_gst = to_cents(round_money(
                        from_cents(side_gst or 0) * Decimal(amount)
                        / Decimal(total_share_pre)
                    ))
                    remaining_gst -= member_gst
                if member.pk == agent.pk:
                    gross_share = amount
                    gst_share = member_gst
                    break
            total_share = gross_share + gst_share
        else:
            gross_share, gst_share, total_share = side_gross, side_gst, side_total
        gross += gross_share
        gst += gst_share
        total += total_share
    return {
        'gross_before_gst_cents': gross,
        'gst_cents': gst,
        'total_cents': total,
        'sides': own_sides,
        'allocation_pending': allocation_pending,
    }


def agent_period_report(agent, start, end):
    """Read-only gross/office/net/GST/period statement for one agent.

    Rows with posted AgentPayout Push records use the actual payout date and
    posted amount. Files without posted payout records use a clearly labelled
    forecast/provisional reporting date (possession, else close, else billing
    push, else creation) and are never called paid. All values come from
    saved BillingSide data and service-layer calculations.
    """
    from django.db.models import Sum
    from agents.models import CapLedgerEntry
    from agents.services import cap_snapshot
    from core.models import BusinessConfig
    from transactions.models import AgentPayout
    from transactions.operations import payout_push_preview
    from transactions.services import side_agent_lists

    files = _agent_files(agent)
    rows = []
    for transaction_file in files:
        share = _agent_side_share(transaction_file, agent)
        if not share['sides']:
            continue
        preview = payout_push_preview(transaction_file)
        preview_row = next(
            (row for row in preview['rows'] if row['agent'].pk == agent.pk), None,
        )
        payouts = list(AgentPayout.objects.filter(
            file=transaction_file, agent=agent,
        ).order_by('payout_date', 'pk'))
        posted_payouts = [p for p in payouts if p.kind == 'payout']
        posted_adjustments = [p for p in payouts if p.kind == 'adjustment']
        actual_net = sum(p.net_payout_cents for p in posted_payouts)
        latest_payout = posted_payouts[-1] if posted_payouts else None
        forecast_date = (
            transaction_file.possession_date or transaction_file.close_date
            or transaction_file.billing_pushed_on or transaction_file.created_at.date()
        )
        report_date = latest_payout.payout_date if latest_payout is not None else forecast_date
        sides_label = ' + '.join(name.title() for name in share['sides']) or '—'
        if report_date is not None and start <= report_date <= end:
            if latest_payout is not None:
                basis = 'Posted payout (actual Push record)'
                is_actual = True
                actual_date = latest_payout.payout_date
            else:
                basis = 'Forecast / provisional — not paid'
                is_actual = False
                actual_date = None
            gross_before = share['gross_before_gst_cents']
            gst = share['gst_cents']
            total_incl = share['total_cents']
            office_split = preview_row.get('office_split_cents', 0) if preview_row else 0
            other_deductions = preview_row.get('other_deductions_cents', 0) if preview_row else 0
            if gross_before is None:
                net_forecast = None
            elif preview_row:
                net_forecast = preview_row.get('net_payout_cents')
            else:
                net_forecast = max(0, total_incl - office_split - other_deductions)
            rows.append({
                'file': transaction_file,
                'file_number': transaction_file.file_number,
                'address': transaction_file.address,
                'agent': agent,
                'sides_label': sides_label,
                'report_date': report_date,
                'actual_payout_date': actual_date,
                'basis': basis,
                'is_actual': is_actual,
                'gross_before_gst_cents': gross_before,
                'gst_cents': gst,
                'gross_including_gst_cents': total_incl,
                'office_split_cents': office_split,
                'other_deductions_cents': other_deductions,
                'net_before_gst_cents': (
                    (gross_before - office_split - other_deductions)
                    if gross_before is not None else None
                ),
                'net_payout_cents': net_forecast,
                'actual_payout_cents': actual_net if is_actual else None,
                'allocation_pending': share['allocation_pending'],
                'billing_pushed_on': transaction_file.billing_pushed_on,
                'possession_date': transaction_file.possession_date,
                'close_date': transaction_file.close_date,
                'is_adjustment': False,
            })
        # Each correction is a separate posted adjustment row on its own date;
        # it never rewrites the original payout's period or amount.
        for adjustment in posted_adjustments:
            if adjustment.payout_date is None:
                continue
            if adjustment.payout_date < start or adjustment.payout_date > end:
                continue
            rows.append({
                'file': transaction_file,
                'file_number': transaction_file.file_number,
                'address': transaction_file.address,
                'agent': agent,
                'sides_label': sides_label,
                'report_date': adjustment.payout_date,
                'actual_payout_date': adjustment.payout_date,
                'basis': 'Posted payout correction (audited adjustment)',
                'is_actual': True,
                'gross_before_gst_cents': None,
                'gst_cents': None,
                'gross_including_gst_cents': None,
                'office_split_cents': 0,
                'other_deductions_cents': 0,
                'net_before_gst_cents': None,
                'net_payout_cents': None,
                'actual_payout_cents': adjustment.net_payout_cents,
                'allocation_pending': False,
                'billing_pushed_on': transaction_file.billing_pushed_on,
                'possession_date': transaction_file.possession_date,
                'close_date': transaction_file.close_date,
                'is_adjustment': True,
            })
    rows.sort(key=lambda row: (row['report_date'], row['file_number']))

    def totals_for(selected):
        def total(key):
            return sum(row[key] for row in selected if row[key] is not None)
        return {
            'gross_before_gst_cents': total('gross_before_gst_cents'),
            'gst_cents': total('gst_cents'),
            'gross_including_gst_cents': total('gross_including_gst_cents'),
            'office_split_cents': total('office_split_cents'),
            'other_deductions_cents': total('other_deductions_cents'),
            'net_payout_cents': total('net_payout_cents'),
            'actual_payout_cents': total('actual_payout_cents'),
        }

    actual_rows = [row for row in rows if row['is_actual']]
    forecast_rows = [row for row in rows if not row['is_actual']]
    # Cap progress: legacy live snapshot and pre-GST spec preview/ledger separate.
    legacy_cap = cap_snapshot(agent)
    cap_year = end.year
    try:
        upcoming_cap = agent_upcoming_commission_report(agent, cap_year)
    except Exception:
        upcoming_cap = None
    spec_ledger = list(CapLedgerEntry.objects.filter(
        agent=agent, cap_period_start__year=cap_year,
    ).select_related('deal').order_by('posted_at', 'pk'))

    # Volume/unit provisional rule: each completed/closed file counts once per
    # file (not once per side). Where multiple unique assigned agents share a
    # file, unit/volume are shown as equal provisional shares pending Jay's
    # confirmation; cancelled/void/draft/under-review never count.
    from transactions.services import side_agent_lists as _side_lists
    volume_rows = []
    unit_rows = []
    for transaction_file in files:
        if transaction_file.review_status != 'approved':
            continue
        if transaction_file.status in {'void', 'cancelled'}:
            continue
        close_date = transaction_file.close_date
        if close_date is None or close_date < start or close_date > end:
            continue
        if transaction_file.status != 'sold' and not transaction_file.is_completed:
            continue
        assigned = []
        for side_agents in _side_lists(transaction_file).values():
            for assigned_agent in side_agents:
                if assigned_agent not in assigned:
                    assigned.append(assigned_agent)
        if agent not in assigned:
            continue
        share_count = len(assigned) or 1
        unit_share = round(1 / share_count, 4)
        volume_total = transaction_file.sale_price_cents
        volume_share = (
            int(round(volume_total / share_count)) if volume_total is not None else None
        )
        volume_rows.append({
            'file': transaction_file,
            'file_number': transaction_file.file_number,
            'address': transaction_file.address,
            'close_date': close_date,
            'sale_price_cents': volume_total,
            'volume_share_cents': volume_share,
            'unit_share': unit_share,
            'assigned_agent_count': share_count,
        })
    return {
        'agent': agent,
        'start': start,
        'end': end,
        'rows': rows,
        'actual_rows': actual_rows,
        'forecast_rows': forecast_rows,
        'totals': totals_for(rows),
        'actual_totals': totals_for(actual_rows),
        'forecast_totals': totals_for(forecast_rows),
        'legacy_cap': legacy_cap,
        'cap_year': cap_year,
        'upcoming_cap': upcoming_cap,
        'spec_ledger': spec_ledger,
        'spec_ledger_total_cents': sum(e.amount_cents for e in spec_ledger),
        'volume_rows': volume_rows,
        'volume_total_cents': sum(
            row['sale_price_cents'] for row in volume_rows
            if row['sale_price_cents'] is not None
        ),
        'volume_shared_total_cents': sum(
            row['volume_share_cents'] for row in volume_rows
            if row['volume_share_cents'] is not None
        ),
        'units_provisional_share': sum(row['unit_share'] for row in volume_rows),
        'units_full_count': len(volume_rows),
        'volume_unit_rule_note': (
            'Proposed provisional rule pending Jay confirmation: each closed/Sold file counts '
            'once (same agent on both sides = 1), multiple unique assigned agents share equally; '
            'draft/under-review/cancelled/void files are excluded.'
        ),
    }
