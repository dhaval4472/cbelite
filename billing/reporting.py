"""Read-only agent financial reports (GST and upcoming commission/cap).

Uses saved BillingSide values and existing commission/cap tables only. No
report writes money or changes billing. Forecast and actual/closed bases are
always shown separately; the cap trigger mode remains unconfirmed until the
brokerage confirms the conflicting dates in the source documents.
"""
from datetime import date, datetime
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from agents.models import CapContribution, CapLedgerEntry, CapPayoutReceipt, FileCapPosting
from agents.cap_engine import calculate_targets, plan_for_date, preview_charge
from agents.services import cap_snapshot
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


UPCOMING_FORECAST_STATUSES = ('active',)  # Finalized = ready for Billing
PENDING_ESTIMATE_STATUSES = ('pending',)  # potential transactions, never earned


def upcoming_forecast_date(transaction_file):
    """Forecast date for upcoming commission: expected payout date, else possession."""
    return transaction_file.payout_date or transaction_file.possession_date


def _forecast_row(transaction_file, share):
    complete = share is not None and share['gross_before_gst_cents'] is not None
    return {
        'file': transaction_file,
        'file_pk': transaction_file.pk,
        'file_number': transaction_file.display_file_number,
        'address': transaction_file.address,
        'status': transaction_file.get_status_display(),
        'status_label': transaction_file.get_status_display(),
        'status_code': transaction_file.status,
        'possession_date': transaction_file.possession_date,
        'payout_date': transaction_file.payout_date,
        'forecast_date': upcoming_forecast_date(transaction_file),
        'commission_cents': share['gross_before_gst_cents'] if complete else None,
        'gst_cents': share['gst_cents'] if complete else None,
        'total_cents': share['total_cents'] if complete else None,
        'has_data': complete,
        'sides_label': ' + '.join(name.title() for name in share['sides']) if share else '—',
        'created_on': transaction_file.created_at.date(),
        'billing_pushed_on': transaction_file.billing_pushed_on,
        'offer_date': transaction_file.offer_date,
        'condition_date': _condition_trigger_date(transaction_file),
        'close_date': transaction_file.close_date,
    }


def _forecast_payment_projection(transaction_file, agent, preview_cache):
    """Payment progress for one agent, using posted Immutable Payout records."""
    from transactions.models import AgentPayout
    from transactions.services import agent_payout_progress_summary

    if not AgentPayout.objects.filter(file=transaction_file, agent=agent).exists():
        return None
    key = transaction_file.pk
    if key not in preview_cache:
        from transactions.operations import payout_push_preview
        preview_cache[key] = payout_push_preview(transaction_file)
    return agent_payout_progress_summary(
        transaction_file, preview=preview_cache[key], agent=agent,
    )


def _scale_forecast_amounts(commission, gst, total, remaining_cents, expected_cents):
    """Convert gross/GST/total reporting amounts to the remaining unpaid share."""
    commission = int(commission or 0)
    gst = int(gst or 0)
    total = int(total or 0)
    expected_cents = int(expected_cents or 0)
    remaining_cents = int(remaining_cents or 0)
    if expected_cents <= 0 or remaining_cents >= expected_cents:
        return commission, gst, total
    if remaining_cents <= 0:
        return 0, 0, 0
    ratio = Decimal(remaining_cents) / Decimal(expected_cents)
    scaled_commission = min(
        commission,
        max(0, to_cents(round_money(from_cents(commission) * ratio))),
    )
    scaled_total = min(
        total,
        max(scaled_commission, to_cents(round_money(from_cents(total) * ratio))),
    )
    scaled_gst = max(0, scaled_total - scaled_commission)
    return scaled_commission, scaled_gst, scaled_total


def _apply_forecast_payment_projection(row, progress):
    """Hide fully paid rows and reduce partial rows on the reporting basis."""
    if not progress or not progress.get('has_posted_payout'):
        return row
    if progress['fully_paid']:
        return None
    if progress['posted_cents'] > 0 and progress['remaining_cents'] < progress['expected_cents']:
        commission, gst, total = _scale_forecast_amounts(
            row.get('commission_cents'), row.get('gst_cents'),
            row.get('total_cents'), progress['remaining_cents'],
            progress['expected_cents'],
        )
        row['commission_cents'] = commission
        row['gst_cents'] = gst
        row['total_cents'] = total
        row['payment_status'] = 'partial'
    else:
        row['payment_status'] = 'unpaid'
    row['paid_net_payout_cents'] = progress['posted_cents']
    row['remaining_net_payout_cents'] = progress['remaining_cents']
    return row


def agent_forecast_rows(agent, files, statuses):
    """Shared forecast rows for one agent across dashboard and reports.

    ``statuses`` selects Finalized (UPCOMING_FORECAST_STATUSES) or Pending
    estimates (PENDING_ESTIMATE_STATUSES). Uses the same per-agent side share
    as the period report, including co-agent allocations. Returns
    ``(complete_rows, incomplete_rows)``; files with incomplete billing have
    no amounts and are never guessed into totals. Fully paid agents are
    excluded from upcoming income; partial payments show only the outstanding
    reporting-basis forecast.
    """
    rows, incomplete_rows, _fully_paid = agent_forecast_report(
        agent, files, statuses,
    )
    return rows, incomplete_rows


def agent_forecast_report(agent, files, statuses):
    """Return ``(rows, incomplete_rows, fully_paid_file_ids)``."""
    rows = []
    incomplete_rows = []
    fully_paid_file_ids = set()
    preview_cache = {}
    candidates = files.filter(status__in=statuses).distinct().select_related('agent')
    for transaction_file in candidates:
        share = _agent_side_share(transaction_file, agent)
        if not share['sides']:
            continue
        progress = _forecast_payment_projection(
            transaction_file, agent, preview_cache,
        )
        if progress and progress['fully_paid']:
            fully_paid_file_ids.add(transaction_file.pk)
            continue
        if share['gross_before_gst_cents'] is None:
            incomplete_rows.append(_forecast_row(transaction_file, None))
            continue
        row = _forecast_row(transaction_file, share)
        row = _apply_forecast_payment_projection(row, progress)
        if row is None:
            fully_paid_file_ids.add(transaction_file.pk)
            continue
        rows.append(row)
    def sort_key(row):
        return (row['forecast_date'] is None, row['forecast_date'] or date.max, row['address'])
    rows.sort(key=sort_key)
    incomplete_rows.sort(key=sort_key)
    return rows, incomplete_rows, fully_paid_file_ids


def forecast_totals(rows):
    return {
        'commission_cents': sum(row['commission_cents'] or 0 for row in rows),
        'gst_cents': sum(row['gst_cents'] or 0 for row in rows),
        'total_cents': sum(row['total_cents'] or 0 for row in rows),
    }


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

    In activated cap-spec mode the posted payout rows also carry the separate
    cap deduction pre-GST/GST/credit/invoice split from the durable receipt.
    """
    from agents.cap_engine import cap_spec_enabled
    if cap_spec_enabled():
        return _spec_agent_gst_report(agent, start, end)
    return _legacy_agent_gst_report(agent, start, end)


def _legacy_agent_gst_report(agent, start, end):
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


def _posted_cap_history(agent, year, contributions, files):
    """Use each posting's opening balance, including resets between files."""
    visible = {file.pk: file for file in files}
    postings = {
        entry.file_id: entry for entry in FileCapPosting.objects.filter(
            agent=agent, file_id__in=visible, posted_at__year=year,
        )
    }
    plans = list(agent.plan_history.all())
    rows = []

    def append(file_id, posted, amount, before):
        day = timezone.localdate(posted)
        plan = next((p for p in plans if p.effective_from <= day and p.created_at <= posted), None)
        if not amount and (not plan or plan.plan != 'split'):
            return
        limit = plan.annual_cap_cents if plan and plan.plan == 'split' else None
        after = before + amount if before is not None else None
        rows.append({
            'posted': posted, 'file': visible.get(file_id), 'limit': limit,
            'before': before, 'amount': amount, 'after': after,
            'remaining': max(0, limit - after) if limit and after is not None else None,
        })

    for entry in contributions:
        posting = postings.get(entry.transaction_id)
        before = None
        if posting and not entry.reversal_of_id:
            postings.pop(entry.transaction_id)
            if posting.amount_cents == entry.amount_cents:
                before = posting.cap_before_cents
        append(entry.transaction_id, entry.created_at, entry.amount_cents, before)
    for posting in postings.values():
        # Older backfilled markers have no opening balance and a placeholder zero.
        if posting.amount_cents == 0 and posting.cap_before_cents is not None:
            append(posting.file_id, posting.posted_at, 0, posting.cap_before_cents)
    return sorted(rows, key=lambda row: row['posted'])


def _receipt_cap_history(agent, year):
    """Original payout snapshots stay separate from later ledger adjustments."""
    receipts = CapPayoutReceipt.objects.filter(
        agent=agent, cap_period_start__year=year,
        file__in=files_for_agent(agent).filter(review_status='approved').exclude(status__in=['void', 'cancelled']),
    ).select_related('file').order_by('created_at', 'pk')
    rows = []
    for receipt in receipts:
        plan = receipt.receipt_data.get('period_snapshot') or {}
        target = receipt.receipt_data.get('target_row') or {}
        if plan.get('plan') != 'split':
            continue
        limit = plan.get('annual_cap_cents')
        before = target.get('remaining_before_cents')
        after = target.get('remaining_after_cents')
        rows.append({
            'posted': receipt.created_at, 'file': receipt.file, 'limit': limit,
            'amount': target.get('toward_cap_cents'), 'remaining': after,
            'before': limit - before if limit is not None and before is not None else None,
            'after': limit - after if limit is not None and after is not None else None,
        })
    return rows


def agent_upcoming_commission_report(agent, year):
    """Year-selected upcoming commission, GST and cap period views."""
    from agents.cap_engine import cap_spec_enabled
    if cap_spec_enabled():
        return _spec_agent_upcoming_commission_report(agent, year)
    return _legacy_agent_upcoming_commission_report(agent, year)


def _legacy_agent_upcoming_commission_report(agent, year):
    """Legacy year-selected upcoming commission, GST and provisional cap views.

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
            transaction_file.status == 'sold'
            and transaction_file.close_date is not None
            and start <= transaction_file.close_date <= end
        ):
            closed_rows.append(row)
    closed_rows.sort(key=lambda row: (row['close_date'], row['file_number']))
    forecast_files = files_for_agent(agent).filter(review_status='approved')
    finalized_rows, finalized_incomplete = agent_forecast_rows(
        agent, forecast_files, UPCOMING_FORECAST_STATUSES,
    )
    pending_rows, pending_incomplete = agent_forecast_rows(
        agent, forecast_files, PENDING_ESTIMATE_STATUSES,
    )

    def in_year(row):
        return bool(row['forecast_date']) and start <= row['forecast_date'] <= end

    upcoming_rows = sorted(
        [row for row in finalized_rows + finalized_incomplete if in_year(row)],
        key=lambda row: (row['forecast_date'], row['address']),
    )
    pending_estimate_rows = sorted(
        [row for row in pending_rows + pending_incomplete if in_year(row)],
        key=lambda row: (row['forecast_date'], row['address']),
    )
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
        ).filter(Q(transaction_id__in=[file.pk for file in files]) | Q(transaction__isnull=True))
        .order_by('created_at', 'pk')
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
        'upcoming_totals': forecast_totals(upcoming_rows),
        'closed_totals': _sum_rows(closed_rows),
        'upcoming_count': len(upcoming_rows),
        'pending_estimate_rows': pending_estimate_rows,
        'pending_estimate_totals': forecast_totals(pending_estimate_rows),
        'pending_estimate_count': len(pending_estimate_rows),
        'closed_count': len(closed_rows),
        'missing_billing_count': (
            sum(1 for row in closed_rows if not row['has_data'])
            + sum(1 for row in upcoming_rows + pending_estimate_rows if not row['has_data'])
        ),
        'cap_applies': agent.plan == 'split',
        'cap_summary': cap_snapshot(agent) if agent.plan == 'split' else None,
        'cap_condition': cap_condition,
        'cap_push': cap_push,
        'cap_trigger_mode': _cap_trigger_mode(),
        'posted_cap_ledger': posted_ledger,
        'posted_cap_ledger_total_cents': sum(entry.amount_cents for entry in posted_ledger),
        'cap_history': _posted_cap_history(agent, year, legacy_posted, files),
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
    years.update(day.year for day in agent.cap_contributions.dates('created_at', 'year'))
    years.update(day.year for day in agent.cap_payout_receipts.dates('cap_period_start', 'year'))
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
    """Read-only gross/office/net/GST/period statement for one agent."""
    from agents.cap_engine import cap_spec_enabled
    if cap_spec_enabled():
        return _spec_agent_period_report(agent, start, end)
    return _legacy_agent_period_report(agent, start, end)


def _legacy_agent_period_report(agent, start, end):
    """Legacy read-only gross/office/net/GST/period statement for one agent.

    Rows with posted AgentPayout Push records use the actual payout date and
    posted amount. Files without posted payout records use a clearly labelled
    forecast/provisional reporting date (possession, else close, else billing
    push, else creation) and are never called paid. All values come from
    saved BillingSide data and service-layer calculations.
    """
    from django.db.models import Sum
    from agents.models import CapLedgerEntry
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
            upcoming_forecast_date(transaction_file) or transaction_file.close_date
            or transaction_file.billing_pushed_on or transaction_file.created_at.date()
        )
        report_date = latest_payout.payout_date if latest_payout is not None else forecast_date
        sides_label = ' + '.join(name.title() for name in share['sides']) or '—'
        if report_date is not None and start <= report_date <= end:
            is_pending_estimate = False
            if latest_payout is not None:
                basis = 'Posted payout (actual Push record)'
                is_actual = True
                actual_date = latest_payout.payout_date
            elif transaction_file.status == 'pending':
                basis = 'Pending estimate — not Billing-ready'
                is_actual = False
                is_pending_estimate = True
                actual_date = None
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
                'is_pending_estimate': is_pending_estimate,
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
                'is_pending_estimate': False,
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

    pending_rows = [row for row in rows if row['is_pending_estimate']]
    # Pending estimates are shown in their own totals and never mix into the
    # Finalized forecast or posted payout totals.
    rows_in_totals = [row for row in rows if not row['is_pending_estimate']]
    actual_rows = [row for row in rows_in_totals if row['is_actual']]
    forecast_rows = [row for row in rows_in_totals if not row['is_actual']]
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

    # Volume/unit rule: each Sold file counts once per file (not once per side).
    # Where multiple unique assigned agents share a file, unit/volume are shown
    # as equal shares between the agents; cancelled/void/draft/under-review never count.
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
        'pending_estimate_rows': pending_rows,
        'pending_estimate_totals': totals_for(pending_rows),
        'totals': totals_for(rows_in_totals),
        'actual_totals': totals_for(actual_rows),
        'forecast_totals': totals_for(forecast_rows),
        'legacy_cap': legacy_cap,
        'cap_plan': agent.plan,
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
            'Each Sold file counts once per agent. Files shared by several agents are split '
            'equally between them. Draft, under-review, cancelled and void files are excluded.'
        ),
    }


# -- Activated commission-cap specification reports -----------------------

def _spec_share_financials(transaction_file, agent):
    from agents.cap_engine import get_deal_share
    share = get_deal_share(transaction_file, agent)
    if not share.get('participates'):
        return {'participates': False, 'share': share}
    complete = bool(share.get('complete'))
    return {
        'participates': True,
        'share': share,
        'has_data': complete,
        'commission_cents': share['gross_before_gst_cents'] if complete else None,
        'gst_cents': share['gst_cents'] if complete else None,
        'total_cents': share['total_cents'] if complete else None,
        'sides': share.get('sides', []),
        'used_sides': share.get('used_sides', []),
        'incomplete_sides': share.get('incomplete_sides', []),
        'allocation_pending': bool(share.get('allocation_pending')),
        'allocation_errors': share.get('allocation_errors', []),
        'waived_sides': share.get('waived_sides', []),
    }


def _spec_obligation_rows(agent):
    from agents.models import CapObligation
    obligations = list(
        CapObligation.objects.filter(agent=agent).select_related(
            'origin_file', 'origin_payout',
        ).prefetch_related('settlements').annotate(
            settled_total=Sum('settlements__amount_cents'),
        ).order_by('-origin_date', '-pk')
    )
    today = timezone.localdate()
    rows = []
    for obligation in obligations:
        settled = int(obligation.settled_total or 0)
        remaining = max(0, obligation.total_cents - settled)
        is_overdue = remaining > 0 and today >= obligation.due_date
        rows.append({
            'obligation': obligation,
            'direction': obligation.direction,
            'direction_label': obligation.get_direction_display(),
            'principal_cents': obligation.principal_cents,
            'gst_cents': obligation.gst_cents,
            'total_cents': obligation.total_cents,
            'settled_cents': settled,
            'remaining_cents': remaining,
            'remaining_principal_cents': obligation.remaining_principal_cents,
            'remaining_gst_cents': obligation.remaining_gst_cents,
            'status': obligation.status if remaining > 0 else 'settled',
            'status_label': (
                'Settled' if remaining <= 0
                else ('Overdue' if is_overdue else obligation.status_label)
            ),
            'is_overdue': is_overdue,
            'origin_file': obligation.origin_file,
            'origin_payout': obligation.origin_payout,
            'origin_date': obligation.origin_date,
            'due_date': obligation.due_date,
            'cap_period_start': obligation.cap_period_start,
            'cap_period_end': obligation.cap_period_end,
            'reference': obligation.reference,
            'reason': obligation.reason,
            'settlements': list(obligation.settlements.all()),
        })
    return rows


def _spec_cap_period_views(agent, years):
    from agents.cap_engine import (
        CapPlanPeriod, _ledger_lookup, _period_snapshot,
        carryforward_plan_for_date, preview_cap_period_reconciliation,
    )
    years = sorted({int(year) for year in years if year is not None})
    periods = list(
        CapPlanPeriod.objects.filter(
            agent=agent, effective_from__year__in=years,
        ).order_by('effective_from', 'pk')
    )
    if len(periods) < len(years):
        present_years = {period.effective_from.year for period in periods}
        for year in years:
            if year in present_years:
                continue
            synthetic = carryforward_plan_for_date(agent, date(year, 1, 1))
            if synthetic is not None:
                periods.append(synthetic)
    all_obligations = _spec_obligation_rows(agent)
    views = []
    for period in sorted(periods, key=lambda p: (
        p.get('effective_from') if isinstance(p, dict) else p.effective_from,
    )):
        snapshot = (
            _period_snapshot(period)
            if not isinstance(period, dict)
            else {
                'plan': period.get('plan'),
                'split_percentage': str(period.get('split_percentage'))
                if period.get('split_percentage') is not None else None,
                'fixed_fee_cents': int(period.get('fixed_fee_cents') or 0),
                'annual_cap_cents': int(period.get('annual_cap_cents') or 0),
                'fee_after_cap_cents': int(period.get('fee_after_cap_cents') or 0),
                'gst_rate': str(period.get('gst_rate')),
                'effective_from': period['effective_from'].isoformat(),
                'effective_to': period['effective_to'].isoformat(),
                'requested_on': '',
                'change_reason': period.get('change_reason', ''),
            }
        )
        period_start = (
            period['effective_from'] if isinstance(period, dict)
            else period.effective_from
        )
        period_end = (
            period['effective_to'] if isinstance(period, dict)
            else (period.effective_to or date(period.effective_from.year, 12, 31))
        )
        recomputed = preview_cap_period_reconciliation(agent, period)
        targets = []
        for row in recomputed.get('targets', []):
            ledger = _ledger_lookup(recomputed.get('ledger', {}), row['key'])
            posted = ledger is not None
            posted_amount = int((ledger or {}).get('amount_cents') or 0)
            posted_gst = int((ledger or {}).get('gst_cents') or 0)
            target_amount = 0 if row['collapsed'] else int(row['target_cents'])
            target_gst = 0 if row['collapsed'] else int(row.get('gst_cents') or 0)
            pending = (target_amount - posted_amount) if posted else 0
            pending_gst = (target_gst - posted_gst) if posted else 0
            if row['collapsed']:
                classification = 'Collapsed — zero target'
            elif posted and pending == 0 and pending_gst == 0:
                classification = 'Posted settlement'
            elif posted:
                classification = 'Posted — adjustment pending'
            else:
                classification = 'Forecast — not posted'
            deal = row.get('deal')
            targets.append({
                **row,
                'file': deal,
                'file_id': getattr(deal, 'pk', row['key']),
                'file_number': getattr(deal, 'file_number', f'#{row["key"]}'),
                'address': getattr(deal, 'address', ''),
                'posted': posted,
                'posted_amount_cents': posted_amount,
                'posted_gst_cents': posted_gst,
                'pending_amount_cents': pending,
                'pending_gst_cents': pending_gst,
                'classification': classification,
            })
        posted_lines = list(recomputed.get('period_entries', []))
        period_obligations = [
            row for row in all_obligations
            if row['cap_period_start'] == period_start
        ]
        targets_total = sum(int(row['target_cents']) for row in targets)
        gst_total = sum(int(row['gst_cents']) for row in targets)
        used_cents = max(0, snapshot['annual_cap_cents'] - int(
            targets[-1]['remaining_after_cents'] if targets
            else snapshot['annual_cap_cents']
        ))
        remaining_cents = int(
            targets[-1]['remaining_after_cents'] if targets
            else snapshot['annual_cap_cents']
        )
        views.append({
            'period': period,
            'period_start': period_start,
            'period_end': period_end,
            'snapshot': snapshot,
            'plan': snapshot['plan'],
            'plan_label': 'Fixed plan' if snapshot['plan'] == 'fixed' else 'Split plan',
            'split_percentage': snapshot['split_percentage'],
            'fixed_fee_cents': snapshot['fixed_fee_cents'],
            'annual_cap_cents': snapshot['annual_cap_cents'],
            'fee_after_cap_cents': snapshot['fee_after_cap_cents'],
            'gst_rate': snapshot['gst_rate'],
            'requested_on': snapshot['requested_on'],
            'change_reason': snapshot['change_reason'],
            'targets': targets,
            'posted_lines': posted_lines,
            'obligations': period_obligations,
            'blockers': recomputed.get('blockers', []),
            'warnings': recomputed.get('warnings', []),
            'missing_dates': recomputed.get('missing_dates', []),
            'missing_commissions': recomputed.get('missing_commissions', []),
            'pending_lines': recomputed.get('pending_lines', []),
            'targets_total_cents': targets_total,
            'gst_total_cents': gst_total,
            'used_cents': used_cents,
            'remaining_cents': remaining_cents,
            'annual_cap_cents': snapshot['annual_cap_cents'],
            'posted_total_cents': sum(entry.amount_cents for entry in posted_lines),
            'posted_gst_cents': sum(entry.gst_cents for entry in posted_lines),
            'pending_adjustment_cents': recomputed.get('pending_total_cents', 0),
            'is_carryforward': isinstance(period, dict),
        })
    return views


def _spec_row_for_file(transaction_file, agent, date_value, basis_label):
    from agents.cap_engine import (
        CapDealOverride, _cap_date_for_file,
    )
    financials = _spec_share_financials(transaction_file, agent)
    share = financials.get('share') or {}
    override = CapDealOverride.objects.filter(
        file=transaction_file, agent=agent,
    ).first()
    cap_date, source, warning = _cap_date_for_file(
        transaction_file, agent, override=override,
    )
    commission_cents = financials.get('commission_cents')
    gst_cents = financials.get('gst_cents')
    total_cents = financials.get('total_cents')
    if share.get('participates'):
        from agents.cap_engine import (
            carryforward_plan_for_date, effective_commission_amounts,
        )
        period = (
            carryforward_plan_for_date(agent, cap_date, create=False)
            if cap_date is not None else None
        )
        effective = effective_commission_amounts(share, override, period)
        if effective.get('gross_cents') is not None:
            commission_cents = int(effective['gross_cents'])
            gst_cents = int(effective['gst_cents'])
            total_cents = int(effective['total_cents'])
    return {
        'file': transaction_file,
        'file_number': transaction_file.file_number,
        'address': transaction_file.address,
        'date': date_value,
        'date_basis': basis_label,
        'basis_label': basis_label,
        'status_label': transaction_file.get_status_display(),
        'sides_label': ' + '.join(
            name.title() for name in financials.get('sides', [])
        ) or '—',
        'commission_cents': commission_cents,
        'gst_cents': gst_cents,
        'total_cents': total_cents,
        'expected_commission_cents': financials.get('commission_cents'),
        'actual_commission_cents': override.actual_commission_cents if override else None,
        'has_data': financials.get('has_data', False),
        'incomplete_sides': financials.get('incomplete_sides', []),
        'created_on': transaction_file.created_at.date(),
        'billing_pushed_on': transaction_file.billing_pushed_on,
        'offer_date': transaction_file.offer_date,
        'condition_date': cap_date,
        'qualifying_date': cap_date,
        'qualifying_date_source': source,
        'date_warning': warning,
        'possession_date': transaction_file.possession_date,
        'close_date': transaction_file.close_date,
    }


def _spec_agent_gst_report(agent, start, end):
    from agents.models import CapPayoutReceipt
    from transactions.models import AgentPayout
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
            row = _spec_row_for_file(
                transaction_file, agent, transaction_file.close_date,
                'Close date',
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
            row = _spec_row_for_file(
                transaction_file, agent, transaction_file.possession_date,
                'Possession date',
            )
            if not row['has_data']:
                missing_billing += 1
            forecast_rows.append(row)
    closed_rows.sort(key=lambda row: (row['date'], row['file_number']))
    forecast_rows.sort(key=lambda row: (row['date'], row['file_number']))
    payout_rows = []
    payouts = list(AgentPayout.objects.filter(
        agent=agent, payout_date__gte=start, payout_date__lte=end,
    ).select_related('file').order_by('payout_date', 'pk'))
    receipts = {
        receipt.payout_id: receipt for receipt in CapPayoutReceipt.objects.filter(
            payout__in=payouts,
        )
    }
    for payout in payouts:
        receipt = receipts.get(payout.pk)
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
            'cap_deduction_before_gst_cents': (
                receipt.deduction_before_gst_cents if receipt else 0
            ),
            'cap_deduction_gst_cents': receipt.deduction_gst_cents if receipt else 0,
            'cap_deduction_with_gst_cents': (
                receipt.deduction_with_gst_cents if receipt else 0
            ),
            'cap_invoice_total_cents': receipt.invoice_total_cents if receipt else 0,
            'cap_credit_total_cents': receipt.credit_total_cents if receipt else 0,
            'cap_period_start': receipt.cap_period_start if receipt else None,
            'cap_period_end': receipt.cap_period_end if receipt else None,
            'cap_receipt': receipt,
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
            'cap_deduction_before_gst_cents': sum(
                r['cap_deduction_before_gst_cents'] for r in payout_rows
            ),
            'cap_deduction_gst_cents': sum(
                r['cap_deduction_gst_cents'] for r in payout_rows
            ),
            'cap_invoice_total_cents': sum(
                r['cap_invoice_total_cents'] for r in payout_rows
            ),
            'cap_credit_total_cents': sum(
                r['cap_credit_total_cents'] for r in payout_rows
            ),
        },
        'closed_rows': closed_rows,
        'forecast_rows': forecast_rows,
        'closed_totals': _sum_rows(closed_rows),
        'forecast_totals': _sum_rows(forecast_rows),
        'closed_count': len(closed_rows),
        'forecast_count': len(forecast_rows),
        'missing_billing_count': missing_billing,
        'inclusion_rule_unconfirmed': True,
        'cap_spec_mode': True,
        'cap_trigger_mode': 'condition_or_offer',
    }


def _spec_agent_upcoming_commission_report(agent, year):
    start = date(year, 1, 1)
    end = date(year, 12, 31)
    files = _agent_files(agent)
    upcoming_rows = []
    closed_rows = []
    preview_cache = {}
    for transaction_file in files:
        financials = _spec_share_financials(transaction_file, agent)
        if not financials.get('participates'):
            continue
        if (
            transaction_file.status != 'sold'
            and transaction_file.billing_pushed_on is not None
            and transaction_file.possession_date is not None
            and start <= transaction_file.possession_date <= end
        ):
            progress = _forecast_payment_projection(
                transaction_file, agent, preview_cache,
            )
            if not (progress and progress['fully_paid']):
                row = _spec_row_for_file(
                    transaction_file, agent, transaction_file.possession_date,
                    'Possession date',
                )
                if row['has_data']:
                    row = _apply_forecast_payment_projection(row, progress)
                if row is not None:
                    upcoming_rows.append(row)
        if (
            transaction_file.status == 'sold'
            and transaction_file.close_date is not None
            and start <= transaction_file.close_date <= end
        ):
            closed_rows.append(_spec_row_for_file(
                transaction_file, agent, transaction_file.close_date,
                'Close date',
            ))
    upcoming_rows.sort(key=lambda row: (row['possession_date'], row['file_number']))
    closed_rows.sort(key=lambda row: (row['close_date'], row['file_number']))
    cap_views = _spec_cap_period_views(agent, {year})
    all_obligations = _spec_obligation_rows(agent)
    posted_cap_ledger = []
    for view in cap_views:
        posted_cap_ledger.extend(view['posted_lines'])
    return {
        'year': year,
        'start': start,
        'end': end,
        'upcoming_rows': upcoming_rows,
        'closed_rows': closed_rows,
        'recorded_rows': list(closed_rows),
        'upcoming_totals': _sum_rows(upcoming_rows),
        'closed_totals': _sum_rows(closed_rows),
        'upcoming_count': len(upcoming_rows),
        'closed_count': len(closed_rows),
        'missing_billing_count': sum(
            1 for row in upcoming_rows + closed_rows if not row['has_data']
        ),
        'cap_spec_mode': True,
        'cap_trigger_mode': 'condition_or_offer',
        'cap_condition': None,
        'cap_push': None,
        'cap_views': cap_views,
        'spec_cap_views': cap_views,
        'has_multiple_plans': len(cap_views) > 1,
        'posted_cap_ledger': posted_cap_ledger,
        'posted_cap_ledger_total_cents': sum(
            entry.amount_cents for entry in posted_cap_ledger
        ),
        'cap_history': _receipt_cap_history(agent, year),
        'legacy_posted_cap': [],
        'legacy_posted_cap_total_cents': 0,
        'open_obligations': [
            row for row in all_obligations if row['remaining_cents'] > 0
        ],
        'cap_obligations': all_obligations,
        'year_options': agent_report_years(agent, year),
    }


def _spec_agent_period_report(agent, start, end):
    from agents.models import CapPayoutReceipt
    from transactions.models import AgentPayout
    from transactions.operations import _cap_spec_settlement_row
    from transactions.services import side_agent_lists as _side_lists

    files = _agent_files(agent)
    rows = []
    receipts_by_payout = {
        receipt.payout_id: receipt for receipt in CapPayoutReceipt.objects.filter(
            agent=agent,
        )
    }
    for transaction_file in files:
        financials = _spec_share_financials(transaction_file, agent)
        if not financials.get('participates'):
            continue
        share = financials['share']
        payouts = list(AgentPayout.objects.filter(
            file=transaction_file, agent=agent,
        ).order_by('payout_date', 'pk'))
        posted_payouts = [p for p in payouts if p.kind == 'payout']
        posted_adjustments = [p for p in payouts if p.kind == 'adjustment']
        latest_payout = posted_payouts[-1] if posted_payouts else None
        forecast_date = (
            transaction_file.possession_date or transaction_file.close_date
            or transaction_file.billing_pushed_on or transaction_file.created_at.date()
        )
        report_date = (
            latest_payout.payout_date if latest_payout is not None else forecast_date
        )
        sides_label = ' + '.join(name.title() for name in share.get('sides', [])) or '—'
        if report_date is not None and start <= report_date <= end:
            if latest_payout is not None:
                receipt = receipts_by_payout.get(latest_payout.pk)
                basis = 'Posted payout (actual Push record)'
                is_actual = True
                actual_date = latest_payout.payout_date
                gross_before = latest_payout.gross_commission_cents
                gst = latest_payout.gst_cents
                total_incl = latest_payout.total_commission_cents
                cap_ded_pre = receipt.deduction_before_gst_cents if receipt else 0
                cap_ded_gst = receipt.deduction_gst_cents if receipt else 0
                cap_ded_total = (
                    receipt.deduction_with_gst_cents if receipt
                    else latest_payout.office_split_cents
                )
                office_split = cap_ded_total
                other_deductions = (
                    receipt.other_deductions_cents if receipt
                    else latest_payout.other_deductions_cents
                )
                net_payout = latest_payout.net_payout_cents
                invoice_total = receipt.invoice_total_cents if receipt else 0
                credit_total = receipt.credit_total_cents if receipt else 0
                cap_period_start = receipt.cap_period_start if receipt else None
                cap_period_end = receipt.cap_period_end if receipt else None
                net_before = None
            else:
                receipt = None
                basis = 'Forecast / provisional — not paid'
                is_actual = False
                actual_date = None
                gross_before = share.get('gross_before_gst_cents')
                gst = share.get('gst_cents')
                total_incl = share.get('total_cents')
                cap_ded_pre = cap_ded_gst = cap_ded_total = 0
                invoice_total = credit_total = 0
                cap_period_start = cap_period_end = None
                net_before = None
                if financials.get('has_data') and financials.get('share', {}).get('complete'):
                    try:
                        setting_row = _cap_spec_settlement_row(transaction_file, agent)
                        cap = setting_row['cap_settlement']
                        cap_ded_pre = cap['deduction_before_gst_cents']
                        cap_ded_gst = cap['deduction_gst_cents']
                        cap_ded_total = cap['deduction_with_gst_cents']
                        invoice_total = cap['invoice_total_cents']
                        credit_total = cap['credit_total_cents']
                        cap_period_start = cap.get('period_start')
                        cap_period_end = cap.get('period_end')
                        other_deductions = cap['dues_applied_cents']
                        net_payout = setting_row['net_payout_cents']
                    except Exception:
                        other_deductions = 0
                        net_payout = (
                            total_incl - cap_ded_total if total_incl is not None else None
                        )
                else:
                    other_deductions = 0
                    net_payout = None
                office_split = cap_ded_total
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
                'net_payout_cents': net_payout,
                'actual_payout_cents': net_payout if is_actual else None,
                'cap_deduction_before_gst_cents': cap_ded_pre,
                'cap_deduction_gst_cents': cap_ded_gst,
                'cap_deduction_with_gst_cents': cap_ded_total,
                'cap_invoice_total_cents': invoice_total,
                'cap_credit_total_cents': credit_total,
                'cap_period_start': cap_period_start,
                'cap_period_end': cap_period_end,
                'cap_receipt': receipt,
                'allocation_pending': financials.get('allocation_pending', False),
                'billing_pushed_on': transaction_file.billing_pushed_on,
                'possession_date': transaction_file.possession_date,
                'close_date': transaction_file.close_date,
                'qualifying_date': None,
                'is_adjustment': False,
                'classification': (
                    'Posted payout' if is_actual else 'Forecast — not paid'
                ),
            })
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
                'cap_deduction_before_gst_cents': 0,
                'cap_deduction_gst_cents': 0,
                'cap_deduction_with_gst_cents': 0,
                'cap_invoice_total_cents': 0,
                'cap_credit_total_cents': 0,
                'cap_period_start': None,
                'cap_period_end': None,
                'cap_receipt': None,
                'allocation_pending': False,
                'billing_pushed_on': transaction_file.billing_pushed_on,
                'possession_date': transaction_file.possession_date,
                'close_date': transaction_file.close_date,
                'qualifying_date': None,
                'is_adjustment': True,
                'classification': 'Posted adjustment',
            })
    rows.sort(key=lambda row: (row['report_date'], row['file_number']))

    def totals_for(selected):
        keys = (
            'gross_before_gst_cents', 'gst_cents', 'gross_including_gst_cents',
            'office_split_cents', 'other_deductions_cents', 'net_payout_cents',
            'actual_payout_cents', 'cap_deduction_before_gst_cents',
            'cap_deduction_gst_cents', 'cap_deduction_with_gst_cents',
            'cap_invoice_total_cents', 'cap_credit_total_cents',
        )
        return {
            key: sum(row[key] for row in selected if row.get(key) is not None)
            for key in keys
        }

    actual_rows = [row for row in rows if row['is_actual']]
    forecast_rows = [row for row in rows if not row['is_actual']]
    from agents.models import CapLedgerEntry
    from django.db.models import Q
    cap_years = {start.year, end.year}
    linked_entries = list(CapLedgerEntry.objects.filter(
        agent=agent,
    ).filter(
        Q(cap_period_start__year__in=cap_years)
        | Q(settling_payout__payout_date__gte=start, settling_payout__payout_date__lte=end)
    ).select_related('deal', 'settling_payout').order_by('posted_at', 'pk'))
    cap_years.update(entry.cap_period_start.year for entry in linked_entries)
    cap_views = _spec_cap_period_views(agent, cap_years)
    all_obligations = _spec_obligation_rows(agent)

    volume_rows = []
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
        'legacy_cap': None,
        'cap_year': end.year,
        'upcoming_cap': None,
        'cap_spec_mode': True,
        'cap_trigger_mode': 'condition_or_offer',
        'cap_views': cap_views,
        'spec_cap_views': cap_views,
        'spec_ledger': linked_entries,
        'spec_ledger_total_cents': sum(entry.amount_cents for entry in linked_entries),
        'spec_ledger_gst_cents': sum(entry.gst_cents for entry in linked_entries),
        'cap_obligations': all_obligations,
        'open_obligations': [
            row for row in all_obligations if row['remaining_cents'] > 0
        ],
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
            'Each closed/Sold file counts once (same agent on both sides = 1); '
            'multiple unique assigned agents share equally; cancelled/void/draft/'
            'under-review files are excluded.'
        ),
    }
