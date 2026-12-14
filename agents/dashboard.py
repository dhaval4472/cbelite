"""Agent dashboard metrics.

Business-rule note: the client has not yet confirmed whether income means
gross commission, agent commission or confirmed payout, or which date drives
the reporting year. These metrics are intentionally explicit and provisional:
closed sales use Sold + approved + Close Date in the year (consistent with the
existing Agent Volume Report), and income progress uses the agent's recorded
commission records on those closed files, never draft files. The template
labels this as provisional and not confirmed paid income.
"""
from datetime import date

from django.utils import timezone

from crm.models import CrmContact
from transactions.models import TransactionFile
from transactions.services import files_for_user


def agent_dashboard_metrics(agent, today=None):
    today = today or timezone.localdate()
    year = today.year
    start, end = date(year, 1, 1), date(year, 12, 31)
    base_files = files_for_user(agent.user).filter(review_status='approved')

    active_count = base_files.filter(status='active').distinct().count()
    pending_count = base_files.filter(status='pending').distinct().count()
    open_files = list(
        base_files.filter(status__in=['active', 'pending']).distinct().select_related(
            'agent',
        )[:5]
    )

    closed_files = list(
        base_files.filter(
            status='sold', close_date__range=(start, end),
        ).distinct().order_by('close_date', 'pk')
    )
    commission_map = {
        record.transaction_id: record.commission_cents
        for record in agent.commission_records.filter(transaction__in=closed_files)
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
            'file_number': transaction_file.file_number,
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

    goal_cents = agent.yearly_income_goal_cents or 0
    remaining_cents = max(goal_cents - total_income, 0)
    progress_percent = (
        min(100, round(total_income * 100 / goal_cents, 1))
        if goal_cents > 0 else 0
    )
    return {
        'year': year,
        'active_count': active_count,
        'pending_count': pending_count,
        'open_files': open_files,
        'homes_sold_count': len(closed_files),
        'total_sales_volume_cents': total_volume,
        'volume_rows': volume_rows,
        'income_cents': total_income,
        'income_goal_cents': goal_cents,
        'income_remaining_cents': remaining_cents,
        'income_progress_percent': progress_percent,
        'missing_volume_count': missing_volume,
        'missing_commission_count': missing_commission,
        'contact_count': CrmContact.objects.filter(agent=agent).count(),
        'income_basis_note': (
            'Provisional: recorded agent commission on approved Sold files with a '
            'Close Date this year. Not confirmed paid income; the final income '
            'definition (gross commission, agent commission or paid payout) needs '
            'client confirmation.'
        ),
        'sales_basis_note': (
            'Closed sales use Sold + approved + Close Date this year, matching the '
            'Agent Volume Report. Multi-agent files are counted for each assigned agent.'
        ),
    }
