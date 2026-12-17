"""Agent-only GST and upcoming commission/cap report views."""
from datetime import date

from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from billing.reporting import agent_gst_report, agent_upcoming_commission_report


def _agent_guard(request):
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    agent = getattr(request.user, 'agent_profile', None)
    if agent is None:
        return redirect('agent_login')
    return None


def _parse(value, fallback):
    if not value:
        return fallback, ''
    try:
        return date.fromisoformat(value), ''
    except (TypeError, ValueError):
        return fallback, 'Enter dates as YYYY-MM-DD.'


def agent_gst_report_view(request):
    response = _agent_guard(request)
    if response:
        return response
    agent = request.user.agent_profile
    today = timezone.localdate()
    start_default = date(today.year, 1, 1)
    end_default = date(today.year, 12, 31)
    start, start_error = _parse(request.GET.get('start'), start_default)
    end, end_error = _parse(request.GET.get('end'), end_default)
    date_error = start_error or end_error
    if not date_error and start > end:
        date_error = 'The start date must be on or before the end date.'
    context = {
        'agent': agent,
        'start': start,
        'end': end,
        'start_value': request.GET.get('start') or start.isoformat(),
        'end_value': request.GET.get('end') or end.isoformat(),
        'date_error': date_error,
    }
    if not date_error:
        context.update(agent_gst_report(agent, start, end))
    else:
        context.update({
            'closed_rows': [], 'forecast_rows': [],
            'closed_totals': {'commission_cents': 0, 'gst_cents': 0, 'total_cents': 0},
            'forecast_totals': {'commission_cents': 0, 'gst_cents': 0, 'total_cents': 0},
            'closed_count': 0, 'forecast_count': 0, 'missing_billing_count': 0,
        })
    return render(request, 'reports/agent_gst.html', context)


def agent_upcoming_commission_view(request):
    response = _agent_guard(request)
    if response:
        return response
    agent = request.user.agent_profile
    today = timezone.localdate()
    raw_year = (request.GET.get('year') or str(today.year)).strip()
    try:
        year = int(raw_year)
        if not 2000 <= year <= 2100:
            raise ValueError
        year_error = ''
    except (TypeError, ValueError):
        year = today.year
        year_error = 'Choose a valid year.'
    context = {
        'agent': agent,
        'year': year,
        'year_value': str(year),
        'year_error': year_error,
    }
    if not year_error:
        context.update(agent_upcoming_commission_report(agent, year))
    return render(request, 'reports/agent_upcoming.html', context)
