"""Agent dashboard metrics.

Business-rule note: the client has not yet confirmed whether income means
gross commission, agent commission or confirmed payout, or which date drives
the reporting year. These metrics are intentionally explicit and provisional:
closed sales use Sold + approved + Close Date in the selected period (year by
default, consistent with the Agent Volume Report), and earned commission uses
the agent's recorded commission records on those closed files, never draft
files. Upcoming commission comes from saved represented BillingSide values on
approved Pending/Finalized files and is clearly labelled as forecast, not paid.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

from agents.models import AgentCommissionRecord, CapContribution
from agents.services import cap_snapshot
from core.money import format_cad_cents, format_cad_signed, format_percentage
from crm.models import CrmContact
from transactions.services import side_agent_lists


def _period_bounds(period, today):
    if period == 'day':
        return today, today, 'Today'
    if period == 'week':
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6), 'This week'
    if period == 'month':
        end_day = monthrange(today.year, today.month)[1]
        return date(today.year, today.month, 1), date(today.year, today.month, end_day), 'This month'
    return date(today.year, 1, 1), date(today.year, 12, 31), str(today.year)


def _agent_upcoming_commission(agent, base_files):
    """Forecast from saved represented BillingSide values, never new money."""
    rows = []
    commission_total = gst_total = incl_total = 0
    incomplete_count = 0
    files = list(
        base_files.exclude(status__in=['void', 'cancelled', 'sold'])
        .prefetch_related(
            'agent_assignments__agent', 'billing_sides', 'agent_allocations__agent',
        )
    )
    from billing.services import represented_sides
    for transaction_file in files:
        represented = represented_sides(transaction_file)
        side_lists = side_agent_lists(transaction_file)
        own_sides = [
            side for side in ('buyer', 'seller')
            if side in represented and agent in side_lists.get(side, [])
        ]
        if not own_sides:
            continue
        sides_by_name = {side.side: side for side in transaction_file.billing_sides.all()}
        allocations = {item.agent_id: item for item in transaction_file.agent_allocations.all()}
        file_commission = file_gst = file_total = 0
        file_complete = True
        for side_name in own_sides:
            side = sides_by_name.get(side_name)
            if (
                side is None or side.calculation_state != 'draft'
                or side.commission_amount_cents is None
            ):
                file_complete = False
                break
            side_gross = side.commission_amount_cents or 0
            side_gst = side.gst_cents or 0
            side_total = side.total_cents or 0
            agents_on_side = side_lists.get(side_name, [])
            if len(agents_on_side) > 1:
                if any(member.pk not in allocations for member in agents_on_side):
                    file_complete = False
                    break
                allocation = allocations[agent.pk]
                if allocation.allocation_type == 'fixed':
                    gross_share = allocation.fixed_amount_cents or 0
                else:
                    gross_share = int((
                        Decimal(side_gross) * Decimal(allocation.percentage or 0) / Decimal('100')
                    ).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                total_allocated = sum(
                    (allocations[m.pk].fixed_amount_cents or 0)
                    if allocations[m.pk].allocation_type == 'fixed'
                    else int((
                        Decimal(side_gross)
                        * Decimal(allocations[m.pk].percentage or 0)
                        / Decimal('100')
                    ).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                    for m in agents_on_side
                ) or 1
                gst_share = int(
                    (Decimal(side_gst) * Decimal(gross_share) / Decimal(total_allocated))
                    .quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                )
                file_commission += gross_share
                file_gst += gst_share
                file_total += gross_share + gst_share
            else:
                file_commission += side_gross
                file_gst += side_gst
                file_total += side_total
        if not file_complete:
            incomplete_count += 1
            continue
        commission_total += file_commission
        gst_total += file_gst
        incl_total += file_total
        rows.append({
            'file_pk': transaction_file.pk,
            'file_number': transaction_file.display_file_number,
            'address': transaction_file.address,
            'status': transaction_file.get_status_display(),
            'possession_date': transaction_file.possession_date,
            'payout_date': transaction_file.payout_date,
            'forecast_date': transaction_file.payout_date or transaction_file.possession_date,
            'commission_cents': file_commission,
            'gst_cents': file_gst,
            'total_cents': file_total,
        })
    rows.sort(key=lambda row: (row['forecast_date'] is None, row['forecast_date'] or date.max, row['address']))
    return {
        'rows': rows,
        'count': len(rows),
        'commission_cents': commission_total,
        'gst_cents': gst_total,
        'total_cents': incl_total,
        'incomplete_count': incomplete_count,
    }


METRIC_OPTIONS = [
    ('sales_volume', 'Sales Volume'),
    ('commission_earned', 'Commission Earned'),
    ('cap_contributions', 'Cap Contributions'),
    ('upcoming_commission', 'Upcoming Commission'),
]
METRIC_LABELS = dict(METRIC_OPTIONS)
COMPARABLE_METRICS = {'sales_volume', 'commission_earned'}
EMPTY_MESSAGES = {
    'sales_volume': 'No sales recorded for this period.',
    'commission_earned': 'No commission earned for this period.',
    'cap_contributions': 'No cap contributions recorded for this period.',
    'upcoming_commission': 'No upcoming commission for this period.',
}


def _day_range_text(start, end):
    if start == end:
        return f'{start:%b} {start.day}, {start.year}'
    if start.year == end.year:
        return f'{start:%b} {start.day} – {end:%b} {end.day}, {end.year}'
    return f'{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}'


def _period_context(period, today):
    if period == 'week':
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
        labels = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
        show_labels = [True] * 7
        elapsed = today.weekday() + 1
        prev_start = start - timedelta(days=7)
        prev_end = prev_start + timedelta(days=elapsed - 1)
        previous_label = 'Previous week'
        period_label = 'This week'
    elif period == 'month':
        days = monthrange(today.year, today.month)[1]
        start = date(today.year, today.month, 1)
        end = date(today.year, today.month, days)
        labels = [str(day) for day in range(1, days + 1)]
        tick_days = set(range(1, days + 1, 7))
        if days - max(tick_days) > 3:
            tick_days.add(days)
        show_labels = [(day in tick_days) for day in range(1, days + 1)]
        elapsed = today.day
        previous_end_month = start - timedelta(days=1)
        prev_start = previous_end_month.replace(day=1)
        prev_days = previous_end_month.day
        prev_end = date(prev_start.year, prev_start.month, min(today.day, prev_days))
        previous_label = 'Previous month'
        period_label = 'This month'
    else:
        start = date(today.year, 1, 1)
        end = date(today.year, 12, 31)
        labels = [date(today.year, month, 1).strftime('%b') for month in range(1, 13)]
        show_labels = [True] * 12
        elapsed = today.month
        prev_year = today.year - 1
        prev_start = date(prev_year, 1, 1)
        prev_end = date(
            prev_year, today.month, monthrange(prev_year, today.month)[1],
        )
        previous_label = 'Previous year'
        period_label = str(today.year)
    return {
        'period': period,
        'start': start,
        'end': end,
        'labels': labels,
        'show_labels': show_labels,
        'elapsed': elapsed,
        'prev_start': prev_start,
        'prev_end': prev_end,
        'period_label': period_label,
        'previous_label': previous_label,
        'period_display': _day_range_text(start, end),
        'previous_period_display': _day_range_text(prev_start, prev_end),
    }


def _bucket_index(period, value_date, start):
    if period == 'week':
        index = (value_date - start).days
    elif period == 'month':
        index = value_date.day - 1
    else:
        index = value_date.month - 1
    return index


def _comparison_difference(total, previous_total):
    if previous_total is None:
        return {
            'difference_cents': None,
            'difference_display': '',
            'percentage': None,
            'percentage_display': '',
            'direction': '',
            'reason': 'Comparison data is not available.',
        }
    difference = total - (previous_total or 0)
    if difference > 0:
        direction = 'up'
        difference_display = '+' + format_cad_cents(difference)
    elif difference < 0:
        direction = 'down'
        difference_display = format_cad_signed(difference)
    else:
        direction = 'same'
        difference_display = format_cad_cents(0)
    if previous_total:
        percentage = round(difference * 100 / previous_total, 1)
        percentage_display = f"{percentage:+g}%".replace('+-', '-')
        reason = ''
    else:
        percentage = None
        percentage_display = ''
        reason = 'No previous-period value to compare.'
    return {
        'difference_cents': difference,
        'difference_display': difference_display,
        'percentage': percentage,
        'percentage_display': percentage_display,
        'direction': direction,
        'reason': reason,
    }


def _comparison_summary(previous_total, difference):
    if previous_total is None:
        return 'Not available'
    summary = f'{format_cad_cents(previous_total)} · {difference["difference_display"]}'
    if difference['percentage_display']:
        summary += f' ({difference["percentage_display"]})'
    else:
        summary += ' · percentage unavailable'
    return summary


def _last_period_closed_files(base_files, start, end):
    return list(
        base_files.filter(
            status='sold', close_date__range=(start, end),
        ).distinct().order_by('close_date', 'pk')
    )


def _previous_bucket_index(period, value_date, prev_start, elapsed):
    if period == 'week':
        index = (value_date - prev_start).days
    elif period == 'month':
        index = value_date.day - 1
    else:
        index = value_date.month - 1
    return index if 0 <= index < elapsed else None


def _volume_trend(base_files, today):
    """Simple six-month closed-sale volume trend for the dashboard bars."""
    buckets = []
    year, month = today.year, today.month
    month_keys = []
    for _ in range(6):
        month_keys.append((year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    month_keys.reverse()
    sold_files = list(
        base_files.filter(
            status='sold',
            close_date__gte=date(month_keys[0][0], month_keys[0][1], 1),
            close_date__lte=today,
        )
    )
    totals = {key: 0 for key in month_keys}
    for transaction_file in sold_files:
        if transaction_file.close_date is None or transaction_file.sale_price_cents is None:
            continue
        key = (transaction_file.close_date.year, transaction_file.close_date.month)
        if key in totals:
            totals[key] += transaction_file.sale_price_cents
    max_total = max(totals.values()) if totals else 0
    for key in month_keys:
        total = totals[key]
        buckets.append({
            'year': key[0],
            'month': key[1],
            'label': date(key[0], key[1], 1).strftime('%b'),
            'volume_cents': total,
            'share': round(total * 100 / max_total, 1) if max_total else 0,
        })
    return buckets


def _agent_finalized_estimate(agent, base_files):
    """Labelled Finalized estimate alongside settled figures (A05).

    Read-only and separate from Sold/close-date settled totals. Expected
    commission comes only from complete saved represented Billing values; a
    finalized file with incomplete billing still shows its sale-price estimate
    and is counted as missing billing rather than inventing an amount.
    """
    active_files = list(
        base_files.filter(status='active').distinct().select_related(
            'agent',
        ).order_by('billing_pushed_on', 'pk')
    )
    upcoming = _agent_upcoming_commission(agent, base_files)
    upcoming_by_file = {row['file_pk']: row for row in upcoming['rows']}
    rows = []
    volume_cents = 0
    expected_commission_cents = 0
    expected_total_cents = 0
    missing_volume = 0
    missing_billing = 0
    for transaction_file in active_files:
        volume = transaction_file.sale_price_cents
        if volume is None:
            missing_volume += 1
        else:
            volume_cents += volume
        forecast = upcoming_by_file.get(transaction_file.pk)
        if forecast is None:
            missing_billing += 1
            commission_cents = None
            gst_cents = None
            total_cents = None
        else:
            commission_cents = forecast.get('commission_cents') or 0
            gst_cents = forecast.get('gst_cents') or 0
            total_cents = forecast.get('total_cents') or 0
            expected_commission_cents += commission_cents
            expected_total_cents += total_cents
        rows.append({
            'file_pk': transaction_file.pk,
            'file_number': transaction_file.display_file_number,
            'address': transaction_file.address,
            'property_type': transaction_file.get_type_display(),
            'deal_type': transaction_file.get_deal_type_display(),
            'finalized_date': transaction_file.billing_pushed_on,
            'sale_price_cents': volume,
            'expected_commission_cents': commission_cents,
            'expected_gst_cents': gst_cents,
            'expected_total_cents': total_cents,
        })
    rows.sort(
        key=lambda row: (
            row['finalized_date'] is None,
            row['finalized_date'] or date.max,
            row['address'],
        ),
    )
    return {
        'rows': rows,
        'count': len(rows),
        'volume_cents': volume_cents,
        'expected_commission_cents': expected_commission_cents,
        'expected_gst_cents': expected_total_cents - expected_commission_cents,
        'expected_total_cents': expected_total_cents,
        'missing_volume': missing_volume,
        'missing_billing': missing_billing,
    }


def agent_dashboard_metrics(agent, today=None, period='year', metric='sales_volume', compare=False):
    today = today or timezone.localdate()
    period = period if period in {'week', 'month', 'year'} else 'month'
    year = today.year
    start, end = date(year, 1, 1), date(year, 12, 31)
    metrics_info = _period_context(period, today)
    period_start, period_end, period_label = (
        metrics_info['start'], metrics_info['end'], metrics_info['period_label'],
    )
    base_files = files_user_approved(agent)

    metric_options = [
        (value, label) for value, label in METRIC_OPTIONS
        if value != 'cap_contributions'
        or (agent.plan == 'split' and agent.annual_cap_cents)
    ]
    allowed_metrics = {value for value, _ in metric_options}
    if metric not in allowed_metrics:
        metric = 'sales_volume'
    metric_label = METRIC_LABELS[metric]
    compare_requested = bool(compare)
    compare_available = metric in COMPARABLE_METRICS
    compare_enabled = bool(compare_requested and compare_available)

    active_count = base_files.filter(status='active').distinct().count()
    pending_count = base_files.filter(status='pending').distinct().count()
    open_files = list(
        base_files.filter(status__in=['active', 'pending']).distinct().select_related(
            'agent',
        )[:5]
    )

    closed_files = _last_period_closed_files(base_files, period_start, period_end)
    commission_map = {
        record.transaction_id: record.commission_cents
        for record in AgentCommissionRecord.objects.filter(
            agent=agent, transaction__in=closed_files,
        )
    }
    volume_rows = []
    total_volume = 0
    period_commission_cents = 0
    missing_volume = 0
    missing_commission = 0
    for transaction_file in closed_files:
        volume = transaction_file.sale_price_cents
        if volume is None:
            missing_volume += 1
        else:
            total_volume += volume
        commission = commission_map.get(transaction_file.pk)
        if commission is None:
            missing_commission += 1
        else:
            period_commission_cents += commission
        volume_rows.append({
            'file_pk': transaction_file.pk,
            'file_number': transaction_file.display_file_number,
            'address': transaction_file.address,
            'close_date': transaction_file.close_date,
            'volume_cents': volume,
            'commission_cents': commission,
        })
    volume_rows.sort(
        key=lambda row: (row['volume_cents'] is None, -(row['volume_cents'] or 0)),
    )
    for row in volume_rows:
        row['volume_share'] = (
            round((row['volume_cents'] or 0) * 100 / total_volume, 1)
            if total_volume else 0
        )

    # Earned commission card remains year-to-date, distinct from the
    # period-selected graph metric and from upcoming forecast commission.
    year_closed_files = (
        closed_files if (period_start, period_end) == (start, end)
        else _last_period_closed_files(base_files, start, end)
    )
    year_commission_map = {
        record.transaction_id: record.commission_cents
        for record in AgentCommissionRecord.objects.filter(
            agent=agent, transaction__in=year_closed_files,
        )
    }
    earned_commission = sum(
        value for value in year_commission_map.values() if value is not None
    )

    upcoming = _agent_upcoming_commission(agent, base_files)
    finalized_estimate = _agent_finalized_estimate(agent, base_files)
    trend = _volume_trend(base_files, today)
    cap_progress = None
    if agent.plan == 'split' and agent.annual_cap_cents:
        from agents.services import agent_earnings_summary
        earnings = agent_earnings_summary(agent, today=today)
        cap_progress = cap_snapshot(
            agent, draft_charges_cents=earnings['draft_cap_cents'], today=today,
        )

    bucket_count = len(metrics_info['labels'])
    current_values = [0] * bucket_count
    previous_values = [0] * bucket_count
    record_count = 0
    previous_record_count = 0
    unavailable_reason = ''
    empty_message = EMPTY_MESSAGES[metric]
    previous_total = None
    has_data = False

    if metric == 'sales_volume':
        for transaction_file in closed_files:
            if transaction_file.close_date is None or transaction_file.sale_price_cents is None:
                continue
            index = _bucket_index(period, transaction_file.close_date, period_start)
            if 0 <= index < bucket_count:
                current_values[index] += transaction_file.sale_price_cents
        record_count = len(closed_files)
        if compare_available:
            previous_closed = _last_period_closed_files(
                base_files, metrics_info['prev_start'], metrics_info['prev_end'],
            )
            for transaction_file in previous_closed:
                if transaction_file.close_date is None or transaction_file.sale_price_cents is None:
                    continue
                index = _previous_bucket_index(
                    period, transaction_file.close_date,
                    metrics_info['prev_start'], metrics_info['elapsed'],
                )
                if index is not None and index < bucket_count:
                    previous_values[index] += transaction_file.sale_price_cents
            previous_record_count = len(previous_closed)
        has_data = any(value > 0 for value in current_values)
    elif metric == 'commission_earned':
        for transaction_file in closed_files:
            value = commission_map.get(transaction_file.pk)
            if transaction_file.close_date is None or value is None:
                continue
            index = _bucket_index(period, transaction_file.close_date, period_start)
            if 0 <= index < bucket_count:
                current_values[index] += value
                record_count += 1
        if compare_available:
            previous_closed = _last_period_closed_files(
                base_files, metrics_info['prev_start'], metrics_info['prev_end'],
            )
            previous_map = {
                record.transaction_id: record.commission_cents
                for record in AgentCommissionRecord.objects.filter(
                    agent=agent, transaction__in=previous_closed,
                )
            }
            for transaction_file in previous_closed:
                value = previous_map.get(transaction_file.pk)
                if transaction_file.close_date is None or value is None:
                    continue
                index = _previous_bucket_index(
                    period, transaction_file.close_date,
                    metrics_info['prev_start'], metrics_info['elapsed'],
                )
                if index is not None and index < bucket_count:
                    previous_values[index] += value
                    previous_record_count += 1
        has_data = any(value > 0 for value in current_values)
    elif metric == 'cap_contributions':
        has_any_history = CapContribution.objects.filter(agent=agent).exists()
        accumulated = cap_progress['accumulated_cents'] if cap_progress else 0
        if not has_any_history and accumulated > 0:
            unavailable_reason = 'Cap contribution history is unavailable for this period.'
        else:
            contributions = list(
                CapContribution.objects.filter(
                    agent=agent, created_at__date__range=(period_start, period_end),
                ).values('created_at', 'amount_cents')
            )
            for row in contributions:
                created_at = row['created_at']
                local_day = (
                    timezone.localtime(created_at).date()
                    if timezone.is_aware(created_at) else created_at.date()
                )
                index = _bucket_index(period, local_day, period_start)
                if 0 <= index < bucket_count:
                    current_values[index] += row['amount_cents'] or 0
            record_count = len(contributions)
            has_data = any(value != 0 for value in current_values)
    else:  # upcoming_commission
        for row in upcoming['rows']:
            forecast_date = row.get('forecast_date')
            if not forecast_date:
                continue
            index = _bucket_index(period, forecast_date, period_start)
            if 0 <= index < bucket_count:
                current_values[index] += row['total_cents'] or 0
                record_count += 1
        has_data = any(value > 0 for value in current_values)

    total = sum(current_values)
    if compare_available:
        previous_total = sum(previous_values)
    difference = _comparison_difference(total, previous_total)
    comparison = {
        'available': compare_available,
        'enabled': compare_enabled,
        'previous_total_cents': previous_total,
        'previous_period_label': metrics_info['previous_label'],
        'previous_period_display': metrics_info['previous_period_display'],
        **difference,
    }

    # Chart geometry shared by primary and optional comparison series.
    chart_width, chart_height = 1000, 220
    left, right, top, bottom = 20, 980, 18, 196
    all_values = list(current_values)
    if compare_enabled:
        all_values += previous_values
    low = min([0] + all_values) if all_values else 0
    high = max([0] + all_values) if all_values else 0
    if high == low:
        high = low + 1

    def point_y(value):
        return round(top + (bottom - top) * (1 - (value - low) / (high - low)), 1)

    points = []
    for index, (label, value, show_label) in enumerate(zip(
        metrics_info['labels'], current_values, metrics_info['show_labels'],
    )):
        x = 50 if bucket_count == 1 else left + (right - left) * index / (bucket_count - 1)
        points.append({
            'label': label,
            'axis_label': label if show_label else '',
            'show_label': show_label,
            'value_cents': value,
            'volume_cents': value,
            'x': round(x, 1),
            'y': point_y(value),
        })
    line_path = ' '.join(
        ('M' if index == 0 else 'L') + f" {point['x']:.1f} {point['y']:.1f}"
        for index, point in enumerate(points)
    )
    area_path = ''
    if points:
        area_path = (
            f"{line_path} L {points[-1]['x']:.1f} {bottom + 4} "
            f"L {points[0]['x']:.1f} {bottom + 4} Z"
        )
    compare_points = []
    compare_line_path = ''
    if compare_enabled:
        for index, value in enumerate(previous_values):
            x = 50 if bucket_count == 1 else left + (right - left) * index / (bucket_count - 1)
            compare_points.append({
                'label': metrics_info['labels'][index],
                'value_cents': value,
                'x': round(x, 1),
                'y': point_y(value),
            })
        compare_line_path = ' '.join(
            ('M' if index == 0 else 'L') + f" {point['x']:.1f} {point['y']:.1f}"
            for index, point in enumerate(compare_points)
        )

    period_display = metrics_info['period_display']
    insights = []
    if metric == 'sales_volume':
        insights = [
            {'label': 'Total sales volume', 'value': format_cad_cents(total)},
            {'label': 'Completed sales', 'value': str(len(closed_files))},
            {'label': 'Period', 'value': period_display},
            {'label': 'Finalized estimate (not sold)', 'value': format_cad_cents(finalized_estimate['volume_cents']) + f" across {finalized_estimate['count']} file(s)"},
        ]
        if compare_available:
            insights.append({
                'label': 'Previous period',
                'value': _comparison_summary(previous_total, difference),
            })
    elif metric == 'commission_earned':
        insights = [
            {'label': 'Commission earned', 'value': format_cad_cents(total)},
            {'label': 'Applicable transactions', 'value': str(record_count)},
            {'label': 'Period', 'value': period_display},
            {'label': 'Finalized expected commission (not earned)', 'value': format_cad_cents(finalized_estimate['expected_total_cents']) + f" across {finalized_estimate['count']} file(s)"},
        ]
        if compare_available:
            insights.append({
                'label': 'Previous period',
                'value': _comparison_summary(previous_total, difference),
            })
    elif metric == 'cap_contributions':
        cap = cap_progress or {}
        insights = [
            {'label': 'Annual cap', 'value': format_cad_cents(cap.get('annual_cap_cents', 0))},
            {'label': 'Contributed to date', 'value': format_cad_cents(cap.get('accumulated_cents', 0))},
            {'label': 'Remaining cap', 'value': format_cad_cents(cap.get('remaining_cents', 0))},
            {'label': 'Progress', 'value': f"{cap.get('progress_percent', 0)}%"},
        ]
    else:
        dated_rows = [
            row for row in upcoming['rows']
            if row.get('forecast_date')
            and period_start <= row['forecast_date'] <= period_end
        ]
        dated_rows.sort(key=lambda row: (row['forecast_date'], row['address']))
        date_text = '; '.join(
            f"{row['forecast_date']:%b} {row['forecast_date'].day} — {row['address']}"
            for row in dated_rows[:5]
        )
        if len(dated_rows) > 5:
            date_text += ' …'
        if not date_text:
            date_text = 'None in this period'
        insights = [
            {'label': 'Expected commission', 'value': format_cad_cents(total)},
            {'label': 'Upcoming transactions', 'value': str(record_count)},
            {'label': 'Period', 'value': period_display},
            {'label': 'Expected dates', 'value': date_text},
        ]

    graph = {
        'period': period,
        'metric': metric,
        'metric_label': metric_label,
        'series_label': period_label,
        'compare_label': metrics_info['previous_label'],
        'points': points,
        'line_path': line_path,
        'area_path': area_path,
        'compare_points': compare_points,
        'compare_line_path': compare_line_path,
        'max_cents': max(current_values) if current_values else 0,
        'has_data': has_data,
        'total_cents': total,
        'empty_message': empty_message,
        'unavailable_reason': unavailable_reason,
        'view_width': chart_width,
        'view_height': chart_height,
        'period_display': period_display,
        'insights': insights,
    }

    goal_cents = agent.yearly_income_goal_cents or 0
    remaining_cents = max(goal_cents - earned_commission, 0)
    progress_percent = (
        min(100, round(earned_commission * 100 / goal_cents, 1))
        if goal_cents > 0 else 0
    )
    upcoming_undated_count = sum(
        1 for row in upcoming['rows'] if not row.get('forecast_date')
    )
    return {
        'year': year,
        'range': period,
        'range_label': period_label,
        'range_start': period_start,
        'range_end': period_end,
        'range_options': [
            ('week', 'Week'), ('month', 'Month'), ('year', 'Year'),
        ],
        'metric': metric,
        'metric_label': metric_label,
        'metric_options': metric_options,
        'compare_requested': compare_requested,
        'compare_available': compare_available,
        'compare_enabled': compare_enabled,
        'comparison': comparison,
        'performance': graph,
        'graph_total_cents': total,
        'graph_has_data': has_data,
        'graph_empty_message': empty_message,
        'graph_unavailable_reason': unavailable_reason,
        'graph_insights': insights,
        'period_display': period_display,
        'upcoming_undated_count': upcoming_undated_count,
        'active_count': active_count,
        'pending_count': pending_count,
        'open_files': open_files,
        'homes_sold_count': len(closed_files),
        'total_sales_volume_cents': total_volume,
        'period_commission_cents': period_commission_cents,
        'volume_rows': volume_rows,
        'volume_trend': trend,
        'sales_graph': graph,
        'income_cents': earned_commission,
        'earned_commission_cents': earned_commission,
        'upcoming_commission': upcoming,
        'upcoming_commission_cents': upcoming['total_cents'],
        'finalized_estimate': finalized_estimate,
        'income_goal_cents': goal_cents,
        'income_remaining_cents': remaining_cents,
        'income_progress_percent': progress_percent,
        'missing_volume_count': missing_volume,
        'missing_commission_count': missing_commission,
        'cap_progress': cap_progress,
        'cap_plan': agent.plan,
        'contact_count': CrmContact.objects.filter(agent=agent).count(),
        'income_basis_note': (
            'Provisional: recorded agent commission on approved Sold files with a '
            'Close Date this year. Not confirmed paid income; the final income '
            'definition (gross commission, agent commission or paid payout) needs '
            'client confirmation.'
        ),
        'sales_basis_note': (
            'Closed sales use Sold + approved + Close Date in the selected period, '
            'matching the Agent Volume Report. Multi-agent files are counted for each assigned agent. '
            'The separate Finalized estimate uses approved Finalized files not yet Sold and is not added to settled totals.'
        ),
    }


def files_user_approved(agent):
    """Approved files assigned to this agent only (never another agent's data)."""
    from transactions.services import files_for_user
    return files_for_user(agent.user).filter(review_status='approved')
