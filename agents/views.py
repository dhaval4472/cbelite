from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.db import transaction
from django.db.models import ProtectedError, Q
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
    agent_earnings_summary, cap_period_bounds, cap_snapshot, delete_due_payment,
    ensure_cap_period, ensure_initial_history, monthly_due_ledger, monthly_due_month_summary,
    parse_due_month, plan_display, plan_terms_snapshot, record_plan_change,
)
from billing.services import reconcile_agent_commissions
from company.forms import MemberProfileForm
from company.models import MemberProfile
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
        # Administrators retain access to On Hold, Moved and disabled accounts.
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
                       bound_amount=None, bound_amount_due_pk=None, member_form=None):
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
        'member_form': member_form,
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
    member_form = MemberProfileForm(request.POST or None)
    due_form = MonthlyDueForm(request.POST or None, prefix='due', optional=True)
    if (
        request.method == 'POST' and profile_form.is_valid()
        and account_form.is_valid() and due_form.is_valid() and member_form.is_valid()
    ):
        with transaction.atomic():
            user = User.objects.create_user(
                email=account_form.cleaned_data['email'],
                password=account_form.cleaned_data['password1'],
                role='agent',
            )
            agent = profile_form.save_money_fields(commit=False)
            agent.user = user
            agent.save()
            member = member_form.save(commit=False)
            member.user = user
            member.save()
            member_form.save_m2m()
            if agent.status == 'moved':
                user.is_active = False
                user.save(update_fields=['is_active'])
            ensure_initial_history(agent, actor=request.user)
        AuditLog.record(request.user, 'Agent created', 'AgentProfile', agent.pk,
                        f'{agent.full_name} ({user.email})')
        if not due_form.is_empty:
            due_form.save(agent=agent, actor=request.user)
        if agent.status == 'active':
            messages.success(request, f'{agent.full_name} has been added and can now be assigned to files.')
        elif agent.status == 'on_hold':
            messages.success(request, f'{agent.full_name} has been added On Hold and cannot sign in.')
        else:
            messages.warning(request, f'{agent.full_name} has been added as Moved with a closed account.')
        return redirect('agent_edit', pk=agent.pk)
    return _render_agent_form(
        request, profile_form, account_form, due_add_form=due_form, member_form=member_form,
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
    previous_status = agent.status
    member = getattr(agent.user, 'member_profile', None)
    profile_form = AgentProfileForm(request.POST or None, instance=agent)
    member_form = MemberProfileForm(request.POST or None, instance=member)
    if request.method == 'POST' and profile_form.is_valid() and member_form.is_valid():
        before = plan_terms_snapshot(agent)
        with transaction.atomic():
            saved = profile_form.save_money_fields(commit=False)
            cap_reset = previous_status == 'on_hold' and saved.status == 'active'
            if cap_reset:
                saved.cap_accumulated_cents = 0
                saved.cap_period_start = cap_period_bounds(saved)[0]
            saved.save()
            member = member_form.save(commit=False)
            member.user = saved.user
            member.save()
            member_form.save_m2m()
            if saved.status == 'moved' and saved.user.is_active:
                saved.user.is_active = False
                saved.user.save(update_fields=['is_active'])
        record_plan_change(saved, before, actor=request.user)
        detail = f'Profile and commission plan updated for {saved.full_name}'
        if previous_status != saved.status:
            detail += f'; status {previous_status} → {saved.status}'
        if cap_reset:
            detail += '; accumulated cap reset to zero on reactivation'
        AuditLog.record(request.user, 'Agent updated', 'AgentProfile', agent.pk, detail)
        messages.success(
            request,
            'Agent details saved. The accumulated cap was reset to zero.'
            if cap_reset else 'Agent details saved.',
        )
        return redirect('agent_edit', pk=agent.pk)
    return _render_agent_form(
        request, profile_form, None, agent=agent, title='Edit Agent',
        member_form=member_form,
    )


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


@require_POST
def agent_toggle_access(request, pk):
    """Enable or disable the login independently of profile visibility."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile.objects.select_related('user'), pk=pk)
    action = request.POST.get('action')
    user = agent.user

    if action == 'enable':
        if agent.status != 'active':
            messages.error(
                request,
                'Set the agent status to Active before enabling account access. '
                'Moved accounts cannot be reopened.',
            )
        else:
            user.is_active = True
            user.save(update_fields=['is_active'])
            AuditLog.record(
                request.user, 'Agent account access enabled', 'AgentProfile', agent.pk,
                f'{agent.full_name} ({user.email}) can sign in.',
            )
            messages.success(request, f'{agent.full_name} can now sign in.')
    elif action == 'disable':
        user.is_active = False
        user.save(update_fields=['is_active'])
        AuditLog.record(
            request.user, 'Agent account access disabled', 'AgentProfile', agent.pk,
            f'{agent.full_name} ({user.email}) cannot sign in.',
        )
        messages.success(
            request,
            f'{agent.full_name} can no longer sign in. Their records are retained.',
        )
    else:
        messages.error(request, 'Unknown account access action.')
    return redirect('agent_edit', pk=agent.pk)


def _agent_has_history(agent):
    """True when deleting the agent would erase or break historical records.

    ``CommissionPlanHistory`` is deliberately not checked: every agent gets an
    initial row, so counting it would make every account undeletable.
    """
    from billing.models import BillingSide, FileMonthlyDueDeduction
    from contacts.models import FileContact
    from transactions.models import TransactionFile

    checks = (
        TransactionFile.objects.filter(
            Q(agent=agent) | Q(buyer_agent=agent) | Q(seller_agent=agent)
        ),
        agent.monthly_dues.all(),
        agent.commission_records.all(),
        agent.cap_contributions.all(),
        agent.file_cap_postings.all(),
        BillingSide.objects.filter(agent=agent),
        FileMonthlyDueDeduction.objects.filter(agent=agent),
        FileContact.objects.filter(auto_agent=agent),
    )
    return any(queryset.exists() for queryset in checks)


def _deactivate_agent(request, agent, name, email):
    """Keep the history but block the login and hide the agent from new work."""
    if agent.user.is_active:
        agent.user.is_active = False
        agent.user.save(update_fields=['is_active'])
    if agent.status != 'moved':
        agent.status = 'moved'
        agent.save(update_fields=['status', 'updated_at'])
    AuditLog.record(
        request.user, 'Agent deactivated', 'AgentProfile', agent.pk,
        f'{name} ({email}) has files or financial history; account marked Moved and login permanently closed.',
    )
    messages.warning(
        request,
        f'{name} has files or financial history, so their records were kept. '
        'Their account is now Moved, their login is permanently closed, and they '
        'cannot be assigned to new files. Create a new account if they return.',
    )


@require_POST
def agent_delete(request, pk):
    """Remove a clean agent, otherwise deactivate the account but keep history."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    name = agent.full_name
    email = agent.user.email

    if _agent_has_history(agent):
        _deactivate_agent(request, agent, name, email)
        return redirect('agent_list')

    try:
        with transaction.atomic():
            AuditLog.record(
                request.user, 'Agent deleted', 'AgentProfile', agent.pk,
                f'{name} ({email}) removed; no files or financial history existed.',
            )
            agent.user.delete()
    except ProtectedError:
        # A relation added after the check (or not covered above) still holds
        # the account. Keep the records and deactivate instead of failing.
        _deactivate_agent(request, agent, name, email)
    else:
        messages.success(request, f'{name} has been deleted.')
    return redirect('agent_list')
