from datetime import date

from django.contrib import messages
from django.contrib.auth import logout
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.generic import TemplateView, View

from agents.models import AgentProfile
from agents.reminders import month_event_counts, month_events
from contacts.models import Contact
from core.mixins import AdminRequiredMixin
from transactions.models import TransactionFile
from transactions.services import (
    agent_volume_report, parse_as_of, shift_month, trust_account_report,
    trust_ledger_trial_balance,
)
from transactions.volume_pdf import build_volume_report_pdf


def home(request):
    if not request.user.is_authenticated:
        return redirect('admin_login')
    return redirect('overview' if request.user.role == 'admin' else 'agent_home')


@require_POST
def logout_view(request):
    login_page = 'agent_login' if request.user.is_authenticated and request.user.role == 'agent' else 'admin_login'
    logout(request)
    messages.success(request, 'You have been signed out.')
    return redirect(login_page)


def health(request):
    return JsonResponse({'status': 'ok'})


def _is_admin(request):
    return request.user.is_authenticated and request.user.role == 'admin'


def file_suggestions(request):
    """Admin-only live suggestions for the Overview 'Find a file' box."""
    if not _is_admin(request):
        return JsonResponse({'results': []}, status=403)
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return JsonResponse({'results': []})
    files = TransactionFile.objects.filter(
        Q(file_number__icontains=q) | Q(address__icontains=q) | Q(city__icontains=q)
    ).exclude(status='void').order_by('file_number')[:8]
    return JsonResponse({'results': [{
        'pk': file.pk,
        'file_number': file.file_number,
        'address': file.address,
        'status': file.get_status_display(),
        'url': reverse('file_detail', kwargs={'pk': file.pk}),
    } for file in files]})


def address_suggestions(request):
    """Admin-only address suggestions sourced from saved files and contacts."""
    if not _is_admin(request):
        return JsonResponse({'results': []}, status=403)
    q = (request.GET.get('q') or '').strip()
    if len(q) < 3:
        return JsonResponse({'results': []})

    file_rows = TransactionFile.objects.filter(
        Q(address__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(status='void').exclude(address='').values('address', 'city', 'postal_code')[:10]
    contact_rows = Contact.objects.filter(
        Q(address__icontains=q) | Q(postal_code__icontains=q)
    ).exclude(address='').values(
        'address', 'city', 'province', 'postal_code', 'country'
    )[:10]

    rows = [dict(row) for row in list(file_rows) + list(contact_rows)]
    rows.sort(key=lambda row: bool(row.get('postal_code')), reverse=True)

    seen = set()
    results = []
    for row in rows:
        address = (row.get('address') or '').strip()
        city = (row.get('city') or '').strip()
        postal_code = (row.get('postal_code') or '').strip()
        key = (' '.join(address.split()).casefold(), city.casefold(), postal_code.casefold())
        if not address or key in seen:
            continue
        seen.add(key)
        results.append({
            'address': address,
            'city': city,
            'province': (row.get('province') or '').strip(),
            'postal_code': postal_code,
            'country': (row.get('country') or '').strip(),
        })
        if len(results) >= 10:
            break
    return JsonResponse({'results': results})


class OverviewView(AdminRequiredMixin, TemplateView):
    template_name = 'core/overview.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        files = TransactionFile.objects.select_related(
            'agent__user', 'buyer_agent__user', 'seller_agent__user'
        ).filter(review_status='approved').exclude(status='void')
        status_labels = [
            choice for choice in TransactionFile.STATUS_CHOICES
            if choice[0] != 'void'
        ]
        counts = {choice: files.filter(status=choice).count()
                  for choice, _ in status_labels}
        context['status_counts'] = counts
        context['status_labels'] = status_labels
        context['total_files'] = files.count()
        context['today'] = timezone.localdate()
        context['recent_files'] = files.order_by('-created_at', '-pk')[:8]
        events = month_events(self.request.user)
        context['this_month_events'] = events
        context['this_month_counts'] = month_event_counts(events)
        return context


class ReportsHomeView(AdminRequiredMixin, TemplateView):
    """Administrator-only landing page listing the available reports."""

    template_name = 'reports/home.html'


class TrustAccountReportView(AdminRequiredMixin, TemplateView):
    """Administrator-only trust account report grouped by transaction file."""

    template_name = 'reports/trust_account_report.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = (self.request.GET.get('q') or '').strip()
        date_from_raw = (self.request.GET.get('date_from') or '').strip()
        date_to_raw = (self.request.GET.get('date_to') or '').strip()
        date_from = parse_date(date_from_raw) if date_from_raw else None
        date_to = parse_date(date_to_raw) if date_to_raw else None
        date_error = ''
        if date_from_raw and date_from is None:
            date_error = f'"{date_from_raw}" is not a valid From date.'
        elif date_to_raw and date_to is None:
            date_error = f'"{date_to_raw}" is not a valid To date.'
        elif date_from and date_to and date_from > date_to:
            date_error = 'The From date must be on or before the To date.'
        if date_error:
            date_from = date_to = None
        has_date_filter = bool(date_from or date_to)
        if date_from and date_to:
            summary = f"{date_from:%b} {date_from.day}, {date_from.year} – {date_to:%b} {date_to.day}, {date_to.year}"
        elif date_from:
            summary = f"From {date_from:%b} {date_from.day}, {date_from.year}"
        elif date_to:
            summary = f"Up to {date_to:%b} {date_to.day}, {date_to.year}"
        else:
            summary = ''
        clear_params = f'q={search}' if search else ''
        context.update({
            'q': search,
            'date_from': date_from,
            'date_to': date_to,
            'date_from_value': date_from_raw,
            'date_to_value': date_to_raw,
            'date_error': date_error,
            'has_date_filter': has_date_filter,
            'date_filter_summary': summary,
            'show_date_range': True,
            'date_clear_query': clear_params,
        })
        context.update(trust_account_report(
            search, date_from=date_from, date_to=date_to,
        ))
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'reports/partials/trust_results.html', context)
        return super().render_to_response(context, **response_kwargs)


def _truthy(value) -> bool:
    return str(value or '').strip().lower() in {'1', 'true', 'on', 'yes'}


def _trial_balance_query(as_of, search, include_zero, only_negative) -> str:
    from urllib.parse import urlencode

    params = {'as_of': as_of.isoformat()}
    if search:
        params['q'] = search
    if include_zero:
        params['include_zero'] = '1'
    if only_negative:
        params['only_negative'] = '1'
    return urlencode(params)


def _trial_balance_context(request) -> dict:
    as_of, date_error = parse_as_of(request.GET.get('as_of'))
    search = (request.GET.get('q') or '').strip()
    include_zero = _truthy(request.GET.get('include_zero'))
    only_negative = _truthy(request.GET.get('only_negative'))

    context = {
        'as_of': as_of,
        'date_error': date_error,
        'q': search,
        'include_zero': include_zero,
        'only_negative': only_negative,
        'prev_as_of': shift_month(as_of, -1),
        'next_as_of': shift_month(as_of, 1),
        'generated_at': timezone.localtime(),
    }
    context.update(trust_ledger_trial_balance(
        as_of=as_of,
        search=search,
        include_zero=include_zero,
        only_negative=only_negative,
    ))
    current_query = _trial_balance_query(as_of, search, include_zero, only_negative)
    context['current_query'] = current_query
    context['print_query'] = current_query
    context['prev_query'] = _trial_balance_query(
        context['prev_as_of'], search, include_zero, only_negative,
    )
    context['next_query'] = _trial_balance_query(
        context['next_as_of'], search, include_zero, only_negative,
    )
    return context


class TrustTrialBalanceView(AdminRequiredMixin, TemplateView):
    """Per-file trust balances as of a selected date, administrator only."""

    template_name = 'reports/trial_balance.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_trial_balance_context(self.request))
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(
                self.request,
                'reports/partials/trial_balance_results.html',
                context,
            )
        return super().render_to_response(context, **response_kwargs)


class TrustTrialBalancePrintView(AdminRequiredMixin, TemplateView):
    """Printable / save-as-PDF version using the same balances."""

    template_name = 'reports/trial_balance_print.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_trial_balance_context(self.request))
        return context


def _parse_report_date(value, fallback):
    """Parse a YYYY-MM-DD filter, keeping the raw value for redisplay."""
    if not value:
        return fallback, ''
    try:
        return date.fromisoformat(value), ''
    except (TypeError, ValueError):
        return fallback, 'Enter dates as YYYY-MM-DD.'


def _volume_report_context(request) -> dict:
    today = timezone.localdate()
    start, start_error = _parse_report_date(
        request.GET.get('start'), date(today.year, 1, 1),
    )
    end, end_error = _parse_report_date(
        request.GET.get('end'), date(today.year, 12, 31),
    )
    date_error = start_error or end_error
    if not date_error and start > end:
        date_error = 'The start date must be on or before the end date.'

    agent_raw = (request.GET.get('agent') or '').strip()
    agent = None
    agent_error = ''
    if agent_raw:
        try:
            agent = AgentProfile.objects.select_related('user').get(pk=int(agent_raw))
        except (TypeError, ValueError, AgentProfile.DoesNotExist):
            agent_error = 'That agent could not be found.'

    report = None
    if agent is not None and not date_error:
        report = agent_volume_report(agent, start, end)

    return {
        'agents': AgentProfile.objects.select_related('user').order_by(
            'last_name', 'first_name', 'pk',
        ),
        'selected_agent': agent,
        'agent_id': agent_raw,
        'start': start,
        'end': end,
        'start_value': request.GET.get('start') or start.isoformat(),
        'end_value': request.GET.get('end') or end.isoformat(),
        'date_error': date_error,
        'agent_error': agent_error,
        'report': report,
        'generated_at': timezone.localtime(),
    }


class VolumeReportView(AdminRequiredMixin, TemplateView):
    """Administrator-only active/pending/closed volume report per agent."""

    template_name = 'reports/volume_report.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_volume_report_context(self.request))
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('HX-Request'):
            return render(self.request, 'reports/partials/volume_results.html', context)
        return super().render_to_response(context, **response_kwargs)


class VolumeReportPdfView(AdminRequiredMixin, View):
    """Server-generated PDF download with the same filters as the report."""

    def get(self, request):
        context = _volume_report_context(request)
        if context['report'] is None:
            reason = (
                context['date_error'] or context['agent_error']
                or 'Choose an agent to download the report.'
            )
            messages.error(request, reason)
            return redirect('volume_report')
        pdf = build_volume_report_pdf(context['report'])
        agent = context['selected_agent']
        slug = ''.join(
            character if character.isalnum() else '-'
            for character in agent.full_name.lower()
        ).strip('-') or 'agent'
        period = f'{context["start"].isoformat()}-to-{context["end"].isoformat()}'
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="volume-report-{slug}-{period}.pdf"'
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response
