from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from accounts.models import User
from agents.forms import (
    AgentAccountForm, AgentProfileForm, MonthlyDueAmountEditForm, MonthlyDueForm,
    MonthlyDuePaymentForm, MonthlyDueQuickForm, MonthlyDueReceivedForm,
    SetAgentPasswordForm,
)
from agents.models import AgentMonthlyDue, AgentMonthlyDuePayment, AgentProfile
from agents.services import (
    agent_earnings_summary, cap_snapshot, delete_due_payment, ensure_cap_period,
    ensure_initial_history, monthly_due_ledger, monthly_due_month_summary,
    parse_due_month, plan_display, plan_terms_snapshot, record_plan_change,
)
from billing.services import reconcile_agent_commissions
from core.mixins import AdminRequiredMixin
from core.models import AuditLog
from core.money import format_cad_cents


def _agent_list_url(params):
    query = {key: value for key, value in params.items() if value not in (None, '')}
    base = reverse('agent_list')
    return f'{base}?{urlencode(query)}' if query else base


class AgentListView(AdminRequiredMixin, ListView):
    model = AgentProfile
    template_name = 'agents/list.html'
    context_object_name = 'agents'
    paginate_by = 12

    def _filters(self):
        source = getattr(self, 'submitted_filters', None) or self.request.GET
        return source.get('q', '').strip(), source.get('status', '')

    def get_queryset(self):
        qs = AgentProfile.objects.select_related('user').prefetch_related(
            'monthly_dues__payments',
        )
        q, status = self._filters()
        if q:
            qs = qs.filter(
                Q(first_name__icontains=q) | Q(last_name__icontains=q)
                | Q(user__email__icontains=q) | Q(mls_id__icontains=q)
            )
        if status in dict(AgentProfile.STATUS_CHOICES):
            qs = qs.filter(status=status)
        return qs.order_by('last_name', 'first_name', 'pk')

    def _source(self):
        return getattr(self, 'submitted_filters', None) or self.request.GET

    def _due_month(self):
        return parse_due_month(self._source().get('due_month', ''))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        q, status = self._filters()
        due_month = self._due_month()
        context['q'] = q
        context['status'] = status
        context['status_choices'] = AgentProfile.STATUS_CHOICES
        context['due_month'] = due_month
        context['due_month_value'] = due_month.strftime('%Y-%m')
        context['due_month_label'] = f'{due_month:%B %Y}'
        context['current_month_value'] = date.today().strftime('%Y-%m')
        context['bound_due_form'] = getattr(self, 'bound_due_form', None)
        context['bound_due_agent_pk'] = getattr(self, 'bound_due_agent_pk', None)
        context['bound_due_action'] = getattr(self, 'bound_due_action', 'add')
        agent_ids = list(self.object_list.values_list('pk', flat=True))
        context['due_summary'] = monthly_due_month_summary(agent_ids, due_month)
        for agent in context['page_obj'].object_list:
            agent.due_ledger = monthly_due_ledger(agent, focus_period=due_month)
        return context

    def _next_url(self, request):
        return _agent_list_url({
            'q': request.POST.get('q', ''),
            'status': request.POST.get('status', ''),
            'page': request.POST.get('page', ''),
            'due_month': request.POST.get('due_month', ''),
        })

    def post(self, request, *args, **kwargs):
        """Set a month's due or mark it received from an agent row."""
        agent = get_object_or_404(AgentProfile, pk=request.POST.get('agent') or 0)
        action = request.POST.get('due_action') or 'add'
        if action == 'pay':
            due = get_object_or_404(
                AgentMonthlyDue, pk=request.POST.get('due') or 0, agent=agent,
            )
            form = MonthlyDueReceivedForm(request.POST, due=due)
            if form.is_valid():
                payment = form.save(actor=request.user)
                messages.success(
                    request,
                    f'Marked {format_cad_cents(payment.amount_cents)} received '
                    f'for {agent.full_name} — {due.period:%B %Y}.',
                )
                return redirect(self._next_url(request))
            self.bound_due_action = 'pay'
        else:
            form = MonthlyDueQuickForm(request.POST, agent=agent)
            if form.is_valid():
                due = form.save(agent=agent, actor=request.user)
                messages.success(
                    request,
                    f'Monthly due added for {agent.full_name} — {due.period:%B %Y}.',
                )
                return redirect(self._next_url(request))
            self.bound_due_action = 'add'
        self.bound_due_form = form
        self.bound_due_agent_pk = agent.pk
        self.submitted_filters = request.POST
        page = request.POST.get('page', '')
        if page.isdigit():
            self.kwargs[self.page_kwarg] = page
        messages.error(
            request,
            'That monthly due update could not be completed. '
            'Check the highlighted agent row.',
        )
        return self.get(request)


def _render_agent_form(request, profile_form, account_form, agent=None, title='Add Agent',
                       due_add_form=None, bound_payment=None, bound_payment_due_pk=None,
                       bound_amount=None, bound_amount_due_pk=None):
    earnings = None
    cap = None
    ledger = None
    if agent:
        ensure_cap_period(agent)
        if request.method == 'GET':
            reconcile_agent_commissions(agent)
        earnings = agent_earnings_summary(agent)
        cap = cap_snapshot(agent, draft_charges_cents=earnings['draft_cap_cents'])
        ledger = monthly_due_ledger(agent)
        for row in ledger['rows']:
            due_pk = row['due'].pk
            if bound_payment is not None and due_pk == bound_payment_due_pk:
                row['payment_form'] = bound_payment
            else:
                row['payment_form'] = MonthlyDuePaymentForm(
                    due=row['due'],
                    auto_id=f'id_due_{due_pk}_%s',
                    form_id=f'due-pay-{due_pk}',
                )
            if bound_amount is not None and due_pk == bound_amount_due_pk:
                row['amount_form'] = bound_amount
            elif row['paid_cents'] == 0:
                row['amount_form'] = MonthlyDueAmountEditForm(
                    due=row['due'],
                    auto_id=f'id_due_edit_{due_pk}_%s',
                    form_id=f'due-edit-{due_pk}',
                )
    if due_add_form is None:
        due_add_form = MonthlyDueForm(
            agent=agent,
            optional=agent is None,
            prefix='due' if agent is None else None,
            form_id=None if agent is None else 'due-add-form',
        )
    return render(request, 'agents/form.html', {
        'profile_form': profile_form,
        'account_form': account_form,
        'agent': agent,
        'title': title,
        'cap': cap,
        'plan_display': plan_display(agent) if agent else '',
        'earnings': earnings,
        'ledger': ledger,
        'due_add_form': due_add_form,
    })


def agent_create(request):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    profile_form = AgentProfileForm(request.POST or None, require_identity=True)
    account_form = AgentAccountForm(request.POST or None)
    due_form = MonthlyDueForm(request.POST or None, prefix='due', optional=True)
    if (
        request.method == 'POST' and profile_form.is_valid()
        and account_form.is_valid() and due_form.is_valid()
    ):
        user = User.objects.create_user(
            email=account_form.cleaned_data['email'],
            password=account_form.cleaned_data['password1'],
            role='agent',
        )
        agent = profile_form.save_money_fields(commit=False)
        agent.user = user
        agent.save()
        ensure_initial_history(agent, actor=request.user)
        AuditLog.record(request.user, 'Agent created', 'AgentProfile', agent.pk,
                        f'{agent.full_name} ({user.email})')
        if not due_form.is_empty:
            due_form.save(agent=agent, actor=request.user)
        messages.success(request, f'{agent.full_name} has been added and can now be assigned to files.')
        return redirect('agent_edit', pk=agent.pk)
    return _render_agent_form(
        request, profile_form, account_form, due_add_form=due_form,
    )


def _handle_due_action(request, agent):
    """Process one ledger submission on the Edit Agent page."""
    action = request.POST.get('due_action')
    if action == 'add':
        form = MonthlyDueForm(request.POST, agent=agent, form_id='due-add-form')
        if form.is_valid():
            due = form.save(agent=agent, actor=request.user)
            messages.success(request, f'Monthly due added for {due.period:%B %Y}.')
            return redirect('agent_edit', pk=agent.pk)
        messages.error(request, 'The monthly due could not be added. Check the highlighted fields.')
        return _render_agent_form(
            request, AgentProfileForm(instance=agent), None, agent=agent,
            title='Edit Agent', due_add_form=form,
        )
    if action == 'pay':
        due = get_object_or_404(
            AgentMonthlyDue, pk=request.POST.get('due') or 0, agent=agent,
        )
        form = MonthlyDuePaymentForm(
            request.POST, due=due,
            auto_id=f'id_due_{due.pk}_%s', form_id=f'due-pay-{due.pk}',
        )
        if form.is_valid():
            payment = form.save(actor=request.user)
            messages.success(
                request,
                f'Payment of {format_cad_cents(payment.amount_cents)} recorded '
                f'for {due.period:%B %Y}.',
            )
            return redirect('agent_edit', pk=agent.pk)
        messages.error(
            request,
            f'The payment for {due.month_label} could not be recorded. '
            'Check the highlighted fields.',
        )
        return _render_agent_form(
            request, AgentProfileForm(instance=agent), None, agent=agent,
            title='Edit Agent', bound_payment=form, bound_payment_due_pk=due.pk,
        )
    if action == 'update_amount':
        due = get_object_or_404(
            AgentMonthlyDue, pk=request.POST.get('due') or 0, agent=agent,
        )
        form = MonthlyDueAmountEditForm(
            request.POST, due=due,
            auto_id=f'id_due_edit_{due.pk}_%s', form_id=f'due-edit-{due.pk}',
        )
        if form.is_valid():
            form.save(actor=request.user)
            messages.success(request, f'The {due.period:%B %Y} due amount was updated.')
            return redirect('agent_edit', pk=agent.pk)
        messages.error(
            request,
            f'The {due.period:%B %Y} due amount could not be updated. '
            'Check the highlighted field.',
        )
        return _render_agent_form(
            request, AgentProfileForm(instance=agent), None, agent=agent,
            title='Edit Agent', bound_amount=form, bound_amount_due_pk=due.pk,
        )
    if action == 'delete_payment':
        payment = get_object_or_404(
            AgentMonthlyDuePayment, pk=request.POST.get('payment') or 0,
            due__agent=agent,
        )
        delete_due_payment(payment, actor=request.user)
        messages.success(request, 'Payment deleted and the balance recalculated.')
        return redirect('agent_edit', pk=agent.pk)
    messages.error(request, 'That monthly due action was not recognised.')
    return redirect('agent_edit', pk=agent.pk)


def agent_edit(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    if request.method == 'POST' and request.POST.get('due_action'):
        return _handle_due_action(request, agent)
    profile_form = AgentProfileForm(request.POST or None, instance=agent)
    if request.method == 'POST' and profile_form.is_valid():
        before = plan_terms_snapshot(agent)
        saved = profile_form.save_money_fields()
        record_plan_change(saved, before, actor=request.user)
        AuditLog.record(request.user, 'Agent updated', 'AgentProfile', agent.pk,
                        f'Profile and commission plan updated for {saved.full_name}')
        messages.success(request, 'Agent details saved.')
        return redirect('agent_edit', pk=agent.pk)
    return _render_agent_form(request, profile_form, None, agent=agent, title='Edit Agent')


@require_POST
def set_agent_password(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    form = SetAgentPasswordForm(request.POST)
    if form.is_valid():
        agent.user.set_password(form.cleaned_data['password1'])
        agent.user.save(update_fields=['password'])
        AuditLog.record(request.user, 'Agent password replaced', 'AgentProfile', agent.pk,
                        'Password replaced by administrator; value not stored in audit log.')
        messages.success(request, 'A new password has been set for this agent.')
    else:
        messages.error(request, 'The new password did not meet the brokerage password rule.')
    return redirect('agent_edit', pk=agent.pk)
