from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from agents.models import AgentProfile
from billing.forms import (
    BillingSideForm, CapDealOverrideForm, MonthlyDueDeductionForm,
)
from billing.models import BillingSide
from billing.services import (
    active_split_waivers, agent_sides, apply_file_cap_charge, billing_accessible,
    billing_preview_sides, billing_sides_summary, billing_totals_summary,
    calculate_side_values, cap_deal_panel_data, cap_posted, cap_spec_mode,
    clear_monthly_due_deduction, ensure_billing_sides, office_breakdown_summary,
    office_breakdowns, refresh_file_commission, represented_sides,
    save_cap_deal_override, set_monthly_due_deduction, side_completion_reason,
)
from transactions.operations import (
    create_split_waiver, remove_split_waiver,
)
from transactions.services import side_agent_lists
from core.models import AuditLog
from core.money import to_cents
from transactions.models import TransactionFile


def billing_edit(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('agent__user'), pk=pk)
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    if file.is_completed:
        messages.error(request, 'This file is Completed / 100%. Reopen completion with a reason before changing billing.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    ensure_billing_sides(file)
    represented = represented_sides(file)
    summary = billing_sides_summary(file)

    forms = {}
    for side_name in ('buyer', 'seller'):
        instance, _ = BillingSide.objects.get_or_create(file=file, side=side_name)
        forms[side_name] = BillingSideForm(
            request.POST or None, instance=instance, prefix=side_name, file=file,
            side=side_name, represented=side_name in represented,
        )

    if request.method == 'POST' and all(form.is_valid() for form in forms.values()):
        for side_name, form in forms.items():
            instance = form.save(commit=False)
            values = calculate_side_values(instance, file)
            instance.commission_amount_cents = values['commission_cents'] if values.get('commission_cents') else None
            instance.gst_cents = values['gst_cents'] if values.get('gst_cents') else None
            instance.total_cents = values['total_cents'] if values.get('total_cents') else None
            instance.calculation_state = values['state']
            instance.incomplete_reason = values.get('reason', '')
            instance.updated_by = request.user
            instance.save()
        if file.billing_pushed_on is None:
            file.billing_pushed_on = timezone.localdate()
            file.save(update_fields=['billing_pushed_on', 'updated_at'])
        AuditLog.record(request.user, 'Billing draft saved', 'TransactionFile', file.pk,
                        f'Buyer/Seller billing drafts updated for {file.file_number}')
        breakdown, _ = refresh_file_commission(file, actor=request.user)
        cap_result = apply_file_cap_charge(file, breakdown, actor=request.user)

        messages.success(
            request,
            'Billing draft saved. Agent commission updated.' + cap_result['message'],
        )
        return redirect(f'{file.get_absolute_url()}?tab=billing')

    spec_mode = cap_spec_mode()
    reconciliation = None
    if spec_mode:
        from agents.reconciliation import commission_reconciliation
        reconciliation = commission_reconciliation(file)
    return render(request, 'billing/edit.html', {
        'file': file,
        'forms': forms,
        'summary': summary,
        'billing_totals': billing_totals_summary(file, summary),
        'office_breakdown': office_breakdown_summary(file),
        'office_breakdowns': office_breakdowns(file),
        'billing_incomplete_reason': side_completion_reason(),
        'cap_posted': cap_posted(file),
        'cap_spec_mode': spec_mode,
        'cap_deal_panels': cap_deal_panel_data(file),
        'commission_reconciliation': reconciliation,
        'waivers': file.split_waivers.filter(active=True).select_related('agent', 'created_by'),
        'waiver_agents_by_side': {
            side: side_agent_lists(file).get(side, []) for side in ('buyer', 'seller')
        },
        'assigned_agents_by_side': side_agent_lists(file),
        'deal_type_label': file.get_deal_type_display(),
    })


@require_POST
def billing_deduction_update(request, pk, agent_pk):
    """Admin-only set or clear of one agent's monthly due deduction.

    The role check is repeated here on purpose: the Edit button being hidden
    from agents is presentation, not authorization.
    """
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('agent__user'), pk=pk)
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    agent = get_object_or_404(AgentProfile, pk=agent_pk)
    if agent.pk not in {represented.pk for represented in agent_sides(file)}:
        raise Http404('This agent does not represent a side of this file.')

    if request.POST.get('action') == 'clear':
        if clear_monthly_due_deduction(file, agent, actor=request.user):
            messages.success(
                request, f'Monthly due deduction removed for {agent.full_name}.'
            )
        return redirect(f'{file.get_absolute_url()}?tab=billing')

    form = MonthlyDueDeductionForm(request.POST)
    if form.is_valid():
        try:
            set_monthly_due_deduction(
                file, agent, to_cents(form.cleaned_data['amount']),
                form.cleaned_data['comment'], actor=request.user,
            )
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(
                request,
                f'Monthly due deduction saved for {agent.full_name}. Final pay updated.',
            )
            return redirect(f'{file.get_absolute_url()}?tab=billing')
    else:
        messages.error(request, 'Enter a valid deduction amount and a comment.')

    return redirect(f'{file.get_absolute_url()}?tab=billing&deduction_edit={agent.pk}')


@require_POST
def billing_waiver_add(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if not billing_accessible(file) or file.is_completed:
        messages.error(request, 'A split waiver can only be set on an open finalized billing file.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    side = (request.POST.get('side') or '').strip()
    agent_id = request.POST.get('agent') or ''
    agent = AgentProfile.objects.filter(pk=agent_id).first() if str(agent_id).isdigit() else None
    if agent is None:
        messages.error(request, 'Choose an assigned agent for the waiver.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    try:
        create_split_waiver(
            file, side=side, agent=agent,
            reason=request.POST.get('reason') or '', actor=request.user,
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'Split waiver saved for {agent.full_name} ({side} side). Office split is zero in preview; '
            'GST/cap treatment remains pending confirmation.',
        )
    return redirect(f'{file.get_absolute_url()}?tab=billing')


@require_POST
def billing_waiver_remove(request, pk, waiver_pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.is_completed:
        messages.error(request, 'Completed files cannot have waivers changed without reopening completion.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    waiver = get_object_or_404(file.split_waivers, pk=waiver_pk, active=True)
    try:
        remove_split_waiver(waiver, actor=request.user)
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Split waiver removed.')
    return redirect(f'{file.get_absolute_url()}?tab=billing')


@require_POST
def billing_preview(request, pk):
    """Recalculate draft figures from posted values without saving anything."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('agent__user'), pk=pk)
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    sides = billing_preview_sides(file, request.POST)
    return render(request, 'billing/partials/live_preview.html', {
        'file': file,
        'preview_sides': sides,
        'billing_totals': billing_totals_summary(file, sides),
        'office_breakdown': office_breakdown_summary(file, sides),
        'office_breakdowns': office_breakdowns(file, sides),
        'cap_spec_mode': cap_spec_mode(),
    })


@require_POST
def billing_cap_deal_save(request, pk, agent_pk):
    """Admin-only audited entry of cap actual/expected and qualifying date."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('agent__user'), pk=pk)
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    agent = get_object_or_404(AgentProfile, pk=agent_pk)
    from agents.models import CapDealOverride
    override = CapDealOverride.objects.filter(file=file, agent=agent).first()
    form = CapDealOverrideForm(request.POST or None, instance=override)
    if form.is_valid():
        from core.money import to_cents
        expected = form.cleaned_data.get('expected_commission')
        actual = form.cleaned_data.get('actual_commission')
        try:
            save_cap_deal_override(
                file, agent,
                expected_commission_cents=to_cents(expected) if expected is not None else None,
                actual_commission_cents=to_cents(actual) if actual is not None else None,
                qualifying_date=form.cleaned_data.get('qualifying_date'),
                qualifying_date_source=form.cleaned_data.get('qualifying_date_source') or '',
                note=form.cleaned_data.get('note') or '',
                actor=request.user,
            )
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                f'Cap deal details saved for {agent.full_name}. Forecast updated; no ledger entry was posted.',
            )
    else:
        errors = ' '.join(
            str(error) for field_errors in form.errors.values()
            for error in (field_errors if isinstance(field_errors, (list, tuple)) else [field_errors])
        )
        messages.error(request, f'Cap deal details were not saved. {errors}'.strip())
    return redirect(f'{file.get_absolute_url()}?tab=billing')
