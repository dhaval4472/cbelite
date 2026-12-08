from django.contrib import messages
from django.contrib.auth import logout
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.views.generic import TemplateView

from contacts.models import Contact
from core.mixins import AdminRequiredMixin
from transactions.models import TransactionFile
from transactions.services import (
    parse_as_of, shift_month, trust_account_report, trust_ledger_trial_balance,
)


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
    ).order_by('file_number')[:8]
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
    ).exclude(address='').values('address', 'city', 'postal_code')[:10]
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
        )
        counts = {choice: files.filter(status=choice).count()
                  for choice, _ in TransactionFile.STATUS_CHOICES}
        context['status_counts'] = counts
        context['status_labels'] = TransactionFile.STATUS_CHOICES
        context['total_files'] = files.count()
        context['today'] = timezone.localdate()
        context['recent_files'] = files.order_by('-created_at', '-pk')[:8]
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
        context['q'] = search
        context.update(trust_account_report(search))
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
