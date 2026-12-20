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

from agents.models import AgentCommissionRecord
from agents.services import cap_snapshot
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
            'commission_cents': file_commission,
            'gst_cents': file_gst,
            'total_cents': file_total,
        })
    rows.sort(key=lambda row: (row['possession_date'] is None, row['possession_date'] or date.max, row['address']))
    return {
        'rows': rows,
        'count': len(rows),
        'commission_cents': commission_total,
        'gst_cents': gst_total,
        'total_cents': incl_total,
        'incomplete_count': incomplete_count,
    }


def _sales_graph(base_files, period, today):
    """Actual closed-sale volume series and SVG path for the main dashboard graph.

    Week shows the current Mon-Sun week by day; Month shows the last six months
    including the current month; Year shows Jan-Dec of the current year. Missing
    values are treated as zero rather than inventing figures.
    """
    buckets = []
    if period == 'week':
        week_start = today - timedelta(days=today.weekday())
        for offset, label in enumerate(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']):
            day = week_start + timedelta(days=offset)
            buckets.append({'label': label, 'start': day, 'end': day, 'key': day})
        end_date = week_start + timedelta(days=6)
        start_date = week_start
    elif period == 'year':
        for month in range(1, 13):
            start = date(today.year, month, 1)
            end = date(today.year, month, monthrange(today.year, month)[1])
            buckets.append({
                'label': start.strftime('%b'), 'start': start, 'end': end,
                'key': (start.year, start.month),
            })
        start_date = date(today.year, 1, 1)
        end_date = date(today.year, 12, 31)
    else:
        month_keys = []
        year, month = today.year, today.month
        for _ in range(6):
            month_keys.append((year, month))
            month -= 1
            if month == 0:
                month = 12
                year -= 1
        month_keys.reverse()
        for key in month_keys:
            start = date(key[0], key[1], 1)
            end = date(key[0], key[1], monthrange(key[0], key[1])[1])
            buckets.append({
                'label': start.strftime('%b'), 'start': start, 'end': end, 'key': key,
            })
        start_date, end_date = buckets[0]['start'], buckets[-1]['end']

    totals = {bucket['key']: 0 for bucket in buckets}
    sold_files = base_files.filter(
        status='sold', close_date__gte=start_date, close_date__lte=end_date,
    ).only('close_date', 'sale_price_cents')
    for transaction_file in sold_files:
        if transaction_file.close_date is None or transaction_file.sale_price_cents is None:
            continue
        if period == 'week':
            key = transaction_file.close_date
        elif period == 'year':
            key = (transaction_file.close_date.year, transaction_file.close_date.month)
        else:
            key = (transaction_file.close_date.year, transaction_file.close_date.month)
        if key in totals:
            totals[key] += transaction_file.sale_price_cents

    values = [totals[bucket['key']] for bucket in buckets]
    max_value = max(values) if values else 0
    chart_width, chart_height = 1000, 220
    left, right, top, bottom = 20, 980, 18, 196
    count = len(buckets)
    points = []
    for index, bucket in enumerate(buckets):
        value = totals[bucket['key']]
        x = 50 if count == 1 else left + (right - left) * index / (count - 1)
        y = bottom if max_value <= 0 else top + (bottom - top) * (1 - value / max_value)
        points.append({
            'label': bucket['label'],
            'volume_cents': value,
            'x': round(x, 1),
            'y': round(y, 1),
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
    return {
        'period': period,
        'points': points,
        'line_path': line_path,
        'area_path': area_path,
        'max_cents': max_value,
        'has_data': max_value > 0,
        'view_width': chart_width,
        'view_height': chart_height,
    }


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


def agent_dashboard_metrics(agent, today=None, period='year'):
    today = today or timezone.localdate()
    period = period if period in {'day', 'week', 'month', 'year'} else 'year'
    year = today.year
    start, end = date(year, 1, 1), date(year, 12, 31)
    base_files = files_user_approved(agent)
    period_start, period_end, period_label = _period_bounds(period, today)

    active_count = base_files.filter(status='active').distinct().count()
    pending_count = base_files.filter(status='pending').distinct().count()
    open_files = list(
        base_files.filter(status__in=['active', 'pending']).distinct().select_related(
            'agent',
        )[:5]
    )

    closed_files = list(
        base_files.filter(
            status='sold', close_date__range=(period_start, period_end),
        ).distinct().order_by('close_date', 'pk')
    )
    commission_map = {
        record.transaction_id: record.commission_cents
        for record in AgentCommissionRecord.objects.filter(
            agent=agent, transaction__in=closed_files,
        )
    }
    volume_rows = []
    total_volume = 0
    total_income = 0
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
            total_income += commission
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

    # Earned commission remains year-to-date so it is clearly distinct from the
    # period-selected sales volume and from upcoming forecast commission.
    year_closed_files = (
        closed_files if (period_start, period_end) == (start, end)
        else list(base_files.filter(status='sold', close_date__range=(start, end)).distinct())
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
    trend = _volume_trend(base_files, today)
    sales_graph = _sales_graph(base_files, period, today)
    cap_progress = None
    if agent.plan == 'split' and agent.annual_cap_cents:
        cap_progress = cap_snapshot(agent, today=today)

    goal_cents = agent.yearly_income_goal_cents or 0
    remaining_cents = max(goal_cents - earned_commission, 0)
    progress_percent = (
        min(100, round(earned_commission * 100 / goal_cents, 1))
        if goal_cents > 0 else 0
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
        'active_count': active_count,
        'pending_count': pending_count,
        'open_files': open_files,
        'homes_sold_count': len(closed_files),
        'total_sales_volume_cents': total_volume,
        'volume_rows': volume_rows,
        'volume_trend': trend,
        'sales_graph': sales_graph,
        'income_cents': earned_commission,
        'earned_commission_cents': earned_commission,
        'upcoming_commission': upcoming,
        'upcoming_commission_cents': upcoming['total_cents'],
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
            'matching the Agent Volume Report. Multi-agent files are counted for each assigned agent.'
        ),
    }


def files_user_approved(agent):
    """Approved files assigned to this agent only (never another agent's data)."""
    from transactions.services import files_for_user
    return files_for_user(agent.user).filter(review_status='approved')
