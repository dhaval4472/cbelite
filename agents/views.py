from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.db import transaction
from django.db.models import ProtectedError, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from accounts import throttling
from accounts.emails import send_email_change_verification
from accounts.forms import AgentEmailChangeForm
from accounts.models import EmailChangeRequest, User
from accounts.services import (
    revoke_outstanding_email_changes, revoke_outstanding_invites,
)
from agents.forms import (
    AgentAccountForm, AgentProfileForm, AgentUsernameForm,
    CapObligationReverseForm, CapObligationSettlementForm,
    CommissionPlanChangeForm, MonthlyDueAmountEditForm, MonthlyDueForm,
    MonthlyDuePaymentForm, MonthlyDueQuickForm, MonthlyDueReceivedForm,
    SetAgentPasswordForm,
)
from agents.models import (
    AgentMonthlyDue, AgentMonthlyDuePayment, AgentProfile, CapLedgerEntry,
    CapObligation,
)
from agents.services import (
    agent_earnings_summary, cap_period_bounds, cap_snapshot, delete_due_payment,
    ensure_cap_period, ensure_initial_history, monthly_due_ledger, monthly_due_month_summary,
    parse_due_month, plan_display, plan_terms_snapshot, record_plan_change,
)
from billing.services import reconcile_agent_commissions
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
                | Q(user__email__icontains=q) | Q(user__username__icontains=q)
                | Q(mls_id__icontains=q)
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
                       bound_amount=None, bound_amount_due_pk=None,
                       email_change_form=None, username_form=None):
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
    latest_email_change = None
    if agent:
        latest_email_change = agent.user.email_change_requests.order_by(
            '-created_at', '-pk',
        ).first()
        if email_change_form is None:
            email_change_form = AgentEmailChangeForm(user=agent.user)
    from agents.cap_engine import (
        cap_spec_enabled, plan_schedule_summary, preview_cap_period_reconciliation,
    )
    spec_mode = cap_spec_enabled()
    cap_schedule = plan_schedule_summary(agent) if agent else None
    cap_spec_summary = None
    cap_obligations = []
    cap_ledger_entries = []
    if agent and spec_mode:
        cap_obligations = list(CapObligation.objects.filter(agent=agent).select_related(
            'origin_file', 'origin_payout',
        ).order_by('-origin_date', '-pk')[:12])
        cap_ledger_entries = list(CapLedgerEntry.objects.filter(agent=agent).select_related(
            'deal', 'settling_payout',
        ).order_by('-posted_at', '-pk')[:12])
        current_period = cap_schedule.get('current') if cap_schedule else None
        if current_period is not None:
            recomputed = preview_cap_period_reconciliation(agent, current_period)
            targets = recomputed.get('targets') or []
            remaining = (
                targets[-1]['remaining_after_cents'] if targets
                else current_period.annual_cap_cents
            )
            cap_spec_summary = {
                'period': current_period,
                'targets': targets,
                'ledger_total_cents': recomputed.get('ledger_total_cents', 0),
                'ledger_gst_cents': recomputed.get('ledger_gst_cents', 0),
                'used_cents': max(0, current_period.annual_cap_cents - remaining),
                'remaining_cents': max(0, remaining),
                'forecast_charges_cents': sum(
                    int(row.get('target_cents') or 0) for row in targets
                ),
                'pending_total_cents': recomputed.get('pending_total_cents', 0),
                'blockers': recomputed.get('blockers', []),
                'warnings': recomputed.get('warnings', []),
                'targets_count': len(targets),
            }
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
        'latest_email_change': latest_email_change,
        'email_change_form': email_change_form,
        'username_form': (
            username_form if username_form is not None
            else (AgentUsernameForm(user=agent.user) if agent else None)
        ),
        'cap_spec_mode': spec_mode,
        'cap_schedule': cap_schedule,
        'cap_spec_summary': cap_spec_summary,
        'cap_obligations': cap_obligations,
        'cap_ledger_entries': cap_ledger_entries,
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
        with transaction.atomic():
            user = User.objects.create_user(
                username=account_form.cleaned_data['username'],
                email=account_form.cleaned_data.get('email') or None,
                password=account_form.cleaned_data['password1'],
                role='agent',
            )
            agent = profile_form.save_money_fields(commit=False)
            agent.user = user
            agent.save()
            MemberProfile.objects.create(user=user)
            if agent.status == 'moved':
                user.is_active = False
                user.save(update_fields=['is_active'])
            ensure_initial_history(agent, actor=request.user)
            from agents.cap_engine import (
                cap_spec_enabled, create_plan_period, strict_plan_for_date,
            )
            if cap_spec_enabled():
                joined_year = (agent.date_joined_cb or date.today()).year
                current_year = date.today().year
                for year in sorted({joined_year, current_year}):
                    if strict_plan_for_date(agent, date(year, 1, 1)) is None:
                        create_plan_period(
                            agent,
                            plan=agent.plan,
                            effective_from=date(year, 1, 1),
                            split_percentage=agent.split_percentage,
                            fixed_fee_cents=agent.fixed_fee_cents,
                            annual_cap_cents=agent.annual_cap_cents,
                            fee_after_cap_cents=agent.fee_after_cap_cents,
                            effective_to=date(year, 12, 31),
                            change_reason='Initial plan on agent creation (full calendar-year cap).',
                            actor=request.user,
                        )
        AuditLog.record(
            request.user, 'Agent created', 'AgentProfile', agent.pk,
            f'{agent.full_name} ({user.username}); no automatic email sent.',
        )
        if not due_form.is_empty:
            due_form.save(agent=agent, actor=request.user)

        if agent.status == 'active':
            messages.success(
                request,
                f'{agent.full_name} has been added. Username: {user.username}. '
                'Share the password with the agent directly; no email was sent.',
            )
        elif agent.status == 'on_hold':
            messages.success(
                request,
                f'{agent.full_name} has been added On Hold and cannot sign in. '
                f'Username: {user.username}. Share the password once access is enabled.',
            )
        else:
            messages.warning(
                request,
                f'{agent.full_name} has been added as Moved with a closed account.',
            )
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
    from agents.cap_engine import cap_spec_enabled
    spec_mode = cap_spec_enabled()
    previous_status = agent.status
    profile_form = AgentProfileForm(
        request.POST or None, instance=agent, cap_spec_mode=spec_mode,
    )
    if request.method == 'POST' and profile_form.is_valid():
        before = plan_terms_snapshot(agent)
        with transaction.atomic():
            saved = profile_form.save_money_fields(commit=False)
            cap_reset = (
                previous_status == 'on_hold' and saved.status == 'active'
                and not spec_mode
            )
            if cap_reset:
                saved.cap_accumulated_cents = 0
                saved.cap_period_start = cap_period_bounds(saved)[0]
            saved.save()
            if saved.status == 'moved' and saved.user.is_active:
                saved.user.is_active = False
                saved.user.save(update_fields=['is_active'])
        if saved.status != 'active':
            revoke_outstanding_invites(
                saved.user, actor=request.user,
                reason=f'agent status changed to {saved.get_status_display()}',
            )
        if saved.status == 'moved':
            revoke_outstanding_email_changes(
                saved.user, actor=request.user,
                reason='agent account marked Moved',
            )
            from integrations.services import disconnect_google_for_user

            if disconnect_google_for_user(saved.user):
                AuditLog.record(
                    request.user, 'Google account disconnected', 'AgentProfile', saved.pk,
                    'Agent marked Moved; Google tokens were cleared and private '
                    'calendar copies removed. No tokens were recorded.',
                )
        if not spec_mode:
            record_plan_change(saved, before, actor=request.user)
        detail = f'Profile updated for {saved.full_name}'
        if not spec_mode:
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
    )


def agent_plan_change(request, pk):
    """Admin preview/schedule of a next-month plan change with fresh cap."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    from agents.cap_engine import (
        cap_spec_enabled, change_plan, plan_schedule_summary,
        preview_plan_change,
    )
    if not cap_spec_enabled():
        messages.error(
            request,
            'Scheduled plan changes are available when the cap specification mode '
            'is activated. In legacy mode edit the plan terms directly.',
        )
        return redirect('agent_edit', pk=agent.pk)
    from core.money import to_cents

    schedule = plan_schedule_summary(agent)
    current_period = schedule.get('current')
    latest_period = current_period or (
        agent.cap_plan_periods.order_by('-effective_from').first()
    )

    def _terms_from_cleaned(cleaned):
        plan = cleaned['plan']
        split_value = cleaned.get('split_percentage')
        if plan == 'fixed' and split_value is None:
            split_value = (
                latest_period.split_percentage if latest_period is not None
                else agent.split_percentage
            )
        fixed_value = cleaned.get('fixed_fee')
        if plan == 'split' and fixed_value is None:
            fixed_fee_cents = (
                latest_period.fixed_fee_cents if latest_period is not None
                else agent.fixed_fee_cents
            )
        else:
            fixed_fee_cents = to_cents(fixed_value or 0)
        return {
            'plan': plan,
            'split_percentage': split_value,
            'fixed_fee_cents': fixed_fee_cents,
            'annual_cap_cents': to_cents(cleaned['annual_cap']),
            'fee_after_cap_cents': to_cents(cleaned['fee_after_cap']),
            'gst_rate': cleaned['gst_rate'],
        }

    preview = None
    if request.method == 'POST':
        form = CommissionPlanChangeForm(
            request.POST, agent=agent, period=latest_period,
        )
        if form.is_valid():
            cleaned = form.cleaned_data
            terms = _terms_from_cleaned(cleaned)
            preview = preview_plan_change(
                agent, cleaned['requested_on'],
                effective_from=cleaned.get('effective_from') or None,
                requested_on=cleaned['requested_on'],
                plan=terms['plan'],
                split_percentage=terms['split_percentage'],
                fixed_fee_cents=terms['fixed_fee_cents'],
                annual_cap_cents=terms['annual_cap_cents'],
                fee_after_cap_cents=terms['fee_after_cap_cents'],
                gst_rate=terms['gst_rate'],
            )
            action = request.POST.get('action') or 'preview'
            if action == 'confirm' and cleaned.get('confirm'):
                if preview['error']:
                    messages.error(request, preview['error'])
                else:
                    current_terms = None
                    if current_period is not None:
                        current_terms = {
                            'plan': current_period.plan,
                            'split_percentage': current_period.split_percentage,
                            'fixed_fee_cents': current_period.fixed_fee_cents,
                            'annual_cap_cents': current_period.annual_cap_cents,
                            'fee_after_cap_cents': current_period.fee_after_cap_cents,
                            'gst_rate': current_period.gst_rate,
                        }
                    same_terms = (
                        current_terms is not None
                        and preview['existing_same_period'] is None
                        and str(current_terms['plan']) == str(terms['plan'])
                        and str(current_terms['split_percentage']) == str(terms['split_percentage'])
                        and current_terms['fixed_fee_cents'] == terms['fixed_fee_cents']
                        and current_terms['annual_cap_cents'] == terms['annual_cap_cents']
                        and current_terms['fee_after_cap_cents'] == terms['fee_after_cap_cents']
                        and str(current_terms['gst_rate']) == str(terms['gst_rate'])
                    )
                    if same_terms:
                        messages.info(
                            request,
                            'No plan change was scheduled: the submitted terms are '
                            'identical to the current plan and do not reset the cap.',
                        )
                        return redirect('agent_edit', pk=agent.pk)
                    try:
                        period = change_plan(
                            agent, cleaned['requested_on'],
                            effective_from=cleaned.get('effective_from') or None,
                            requested_on=cleaned['requested_on'],
                            reason=cleaned.get('change_reason') or '',
                            actor=request.user,
                            **terms,
                        )
                    except ValueError as exc:
                        messages.error(request, str(exc))
                    else:
                        messages.success(
                            request,
                            f'Plan change scheduled for {period.effective_from:%b %d, %Y} '
                            f'(fresh cap {format_cad_cents(period.annual_cap_cents)} '
                            f'through {period.effective_to:%b %d, %Y}). Existing posted '
                            'history was not changed.',
                        )
                        return redirect('agent_edit', pk=agent.pk)
            elif action == 'confirm':
                form.add_error(
                    'confirm',
                    'Confirm the scheduled change before saving.',
                )
        else:
            preview = preview_plan_change(
                agent, date.today(),
                plan=latest_period.plan if latest_period else agent.plan,
                split_percentage=(
                    latest_period.split_percentage if latest_period
                    else agent.split_percentage
                ),
                fixed_fee_cents=(
                    latest_period.fixed_fee_cents if latest_period
                    else agent.fixed_fee_cents
                ),
                annual_cap_cents=(
                    latest_period.annual_cap_cents if latest_period
                    else agent.annual_cap_cents
                ),
                fee_after_cap_cents=(
                    latest_period.fee_after_cap_cents if latest_period
                    else agent.fee_after_cap_cents
                ),
                gst_rate=(
                    latest_period.gst_rate if latest_period
                    else '0.0500'
                ),
            )
    else:
        form = CommissionPlanChangeForm(agent=agent, period=latest_period)
        preview = preview_plan_change(
            agent, date.today(),
            plan=latest_period.plan if latest_period else agent.plan,
            split_percentage=(
                latest_period.split_percentage if latest_period
                else agent.split_percentage
            ),
            fixed_fee_cents=(
                latest_period.fixed_fee_cents if latest_period
                else agent.fixed_fee_cents
            ),
            annual_cap_cents=(
                latest_period.annual_cap_cents if latest_period
                else agent.annual_cap_cents
            ),
            fee_after_cap_cents=(
                latest_period.fee_after_cap_cents if latest_period
                else agent.fee_after_cap_cents
            ),
            gst_rate=latest_period.gst_rate if latest_period else '0.0500',
        )
    return render(request, 'agents/plan_change.html', {
        'agent': agent,
        'form': form,
        'preview': preview,
        'schedule': schedule,
        'current_period': current_period,
        'cap_spec_mode': True,
    })


@require_POST
def agent_cap_obligation_settle(request, pk, obligation_pk):
    """Admin manual full/partial settlement; records collection only."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    obligation = get_object_or_404(CapObligation, pk=obligation_pk, agent=agent)
    form = CapObligationSettlementForm(request.POST)
    if not form.is_valid():
        messages.error(
            request,
            'The cap settlement could not be recorded. Check the amount, date, '
            'required confirmation and reference.',
        )
        return redirect('agent_edit', pk=agent.pk)
    from agents.cap_engine import settle_cap_obligation
    from core.money import to_cents
    try:
        settlement, already = settle_cap_obligation(
            obligation, to_cents(form.cleaned_data['amount']),
            form.cleaned_data['settled_on'],
            reference=form.cleaned_data.get('reference') or '',
            note=form.cleaned_data.get('note') or '',
            actor=request.user,
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'That cap settlement was already recorded.')
        else:
            messages.success(
                request,
                f'Recorded {format_cad_cents(settlement.amount_cents)} against the '
                f'{obligation.get_direction_display().lower()} for {agent.full_name}. '
                f'Remaining {format_cad_cents(obligation.remaining_cents)}. Cap usage '
                'and GST assessment were not posted again.',
            )
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def agent_cap_obligation_reverse(request, pk, obligation_pk):
    """Admin reversal by adjustment: opposite obligation, history preserved."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    obligation = get_object_or_404(CapObligation, pk=obligation_pk, agent=agent)
    form = CapObligationReverseForm(request.POST)
    if not form.is_valid():
        messages.error(request, 'Enter a reason and confirm the reversal adjustment.')
        return redirect('agent_edit', pk=agent.pk)
    from agents.cap_engine import reverse_cap_obligation
    try:
        reversal, already = reverse_cap_obligation(
            obligation, reason=form.cleaned_data['reason'],
            reference=form.cleaned_data.get('reference') or '',
            actor=request.user,
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if already:
            messages.info(request, 'That cap reversal was already recorded.')
        else:
            messages.success(
                request,
                f'Reversal adjustment recorded. New {reversal.get_direction_display().lower()} '
                f'for {format_cad_cents(reversal.total_cents)}; original obligation history preserved.',
            )
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def change_agent_username(request, pk):
    """Admin assigns or confirms an agent's unique sign-in username."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile.objects.select_related('user'), pk=pk)
    form = AgentUsernameForm(request.POST, user=agent.user)
    if not form.is_valid():
        messages.error(request, 'The username could not be changed. Check the highlighted field.')
        return _render_agent_form(
            request, AgentProfileForm(instance=agent), None, agent=agent,
            title='Edit Agent', username_form=form,
        )
    old_username = agent.user.username
    agent.user.username = form.cleaned_data['username']
    agent.user.save(update_fields=['username'])
    AuditLog.record(
        request.user, 'Agent username changed', 'AgentProfile', agent.pk,
        f'Username changed from {old_username or "not set"} to {agent.user.username}.',
    )
    messages.success(
        request,
        f'Username updated to {agent.user.username}. Tell the agent to use it at the agent sign-in page.',
    )
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def set_agent_password(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile, pk=pk)
    form = SetAgentPasswordForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            agent.user.set_password(form.cleaned_data['password1'])
            agent.user.save(update_fields=['password'])
            revoke_outstanding_invites(
                agent.user, actor=request.user,
                reason='administrator replaced the password',
            )
        throttling.clear_failures(
            agent.user.username or agent.user.email or str(agent.user.pk),
        )
        AuditLog.record(request.user, 'Agent password replaced', 'AgentProfile', agent.pk,
                        'Password replaced by administrator; value not stored in audit log.')
        messages.success(
            request,
            'A new password has been set for this agent and outstanding invitation links were revoked.',
        )
    else:
        messages.error(request, 'The new password did not meet the brokerage password rule.')
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def agent_email_change_request(request, pk):
    """Ask for a new email; it activates only after verification."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile.objects.select_related('user'), pk=pk)

    if agent.status == 'moved':
        messages.error(request, 'A Moved account cannot change its email.')
        return redirect('agent_edit', pk=agent.pk)

    form = AgentEmailChangeForm(request.POST, user=agent.user)
    if not form.is_valid():
        messages.error(request, 'The email could not be changed. Check the highlighted field.')
        return _render_agent_form(
            request, AgentProfileForm(instance=agent), None, agent=agent,
            title='Edit Agent', email_change_form=form,
        )

    new_email = form.cleaned_data['new_email']
    revoke_outstanding_email_changes(
        agent.user, actor=request.user, reason='a new email change was requested',
    )
    change, raw_token = EmailChangeRequest.issue(
        agent.user, new_email, actor=request.user,
    )
    try:
        send_email_change_verification(change, raw_token, request)
    except Exception:
        AuditLog.record(
            request.user, 'Agent email change email failed', 'AgentProfile', agent.pk,
            f'Verification email for {new_email} could not be sent; saved email unchanged.',
        )
        messages.error(
            request,
            'The verification email could not be sent, so the saved email was not changed. '
            'Check the email settings and try again.',
        )
    else:
        AuditLog.record(
            request.user, 'Agent email change requested', 'AgentProfile', agent.pk,
            f'Verification sent to {new_email}; current saved email {agent.user.email or "none"} remains active.',
        )
        messages.success(
            request,
            f'A verification link was sent to {new_email}. The saved email changes only '
            'after the agent confirms it from that inbox.',
        )
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def agent_email_change_resend(request, pk):
    """Send a fresh verification link to the same new address."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile.objects.select_related('user'), pk=pk)
    change = agent.user.email_change_requests.filter(
        verified_at__isnull=True, cancelled_at__isnull=True,
    ).order_by('-created_at', '-pk').first()

    if change is None:
        messages.error(request, 'There is no pending email change to resend.')
        return redirect('agent_edit', pk=agent.pk)
    if agent.status == 'moved':
        messages.error(request, 'A Moved account cannot change its email.')
        return redirect('agent_edit', pk=agent.pk)
    if User.objects.filter(email__iexact=change.new_email).exclude(
        pk=agent.user.pk,
    ).exists():
        change.cancel()
        AuditLog.record(
            request.user, 'Agent email change cancelled', 'AgentProfile', agent.pk,
            f'{change.new_email} is now used by another account; saved email unchanged.',
        )
        messages.error(
            request,
            'That email address is now used by another account, so the pending change was cancelled.',
        )
        return redirect('agent_edit', pk=agent.pk)

    new_email = change.new_email
    revoke_outstanding_email_changes(
        agent.user, actor=request.user, reason='verification was resent',
    )
    change, raw_token = EmailChangeRequest.issue(
        agent.user, new_email, actor=request.user,
    )
    try:
        send_email_change_verification(change, raw_token, request)
    except Exception:
        AuditLog.record(
            request.user, 'Agent email change email failed', 'AgentProfile', agent.pk,
            f'Verification email for {change.new_email} could not be sent; saved email unchanged.',
        )
        messages.error(request, 'The verification email could not be sent. Try again later.')
    else:
        AuditLog.record(
            request.user, 'Agent email change requested', 'AgentProfile', agent.pk,
            f'Verification resent to {change.new_email}; current saved email unchanged.',
        )
        messages.success(request, f'A new verification link was sent to {change.new_email}.')
    return redirect('agent_edit', pk=agent.pk)


@require_POST
def agent_email_change_cancel(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    agent = get_object_or_404(AgentProfile.objects.select_related('user'), pk=pk)
    count = revoke_outstanding_email_changes(
        agent.user, actor=request.user, reason='cancelled by an administrator',
    )
    if count:
        messages.success(request, 'The pending email change was cancelled.')
    else:
        messages.info(request, 'There was no pending email change.')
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
        revoke_outstanding_invites(
            user, actor=request.user, reason='account access disabled',
        )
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
    from crm.models import CrmActivity, Lead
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
        # Private CRM history must not be cascaded away by a hard delete.
        Lead.objects.filter(agent=agent),
        CrmActivity.objects.filter(agent=agent),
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
    revoke_outstanding_invites(
        agent.user, actor=request.user, reason='agent account deactivated',
    )
    revoke_outstanding_email_changes(
        agent.user, actor=request.user, reason='agent account deactivated',
    )
    from integrations.services import disconnect_google_for_user

    if disconnect_google_for_user(agent.user):
        AuditLog.record(
            request.user, 'Google account disconnected', 'AgentProfile', agent.pk,
            'Closed agent account had its Google tokens cleared and private '
            'calendar copies removed; no tokens were recorded.',
        )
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
