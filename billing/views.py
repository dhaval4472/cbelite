from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from agents.models import AgentProfile
from billing.forms import (
    BillingSideForm, CapDealOverrideForm, ClearTrustAccountForm,
    MonthlyDueDeductionForm,
)
from billing.models import BillingSide
from billing.services import (
    active_split_waivers, agent_sides, apply_file_cap_charge, billing_accessible,
    billing_is_draft_state, billing_preview_sides, billing_sides_summary,
    billing_totals_summary, cap_deal_panel_data,
    cap_posted, cap_spec_mode,
    clear_monthly_due_deduction, clear_trust_account_state, ensure_billing_sides,
    office_breakdown_summary, office_breakdowns, preview_monthly_due_deduction, refresh_file_commission,
    represented_sides, save_billing_side_draft, save_cap_deal_override, set_monthly_due_deduction,
    side_completion_reason,
)
from transactions.operations import (
    create_split_waiver, remove_split_waiver,
)
from transactions.services import (
    WORKFLOW_BUYER_NEW_HOME, WORKFLOW_BUYER_RESALE, side_agent_lists,
    transaction_workflow,
)
from core.models import AuditLog
from core.money import format_cad_cents, from_cents, to_cents
from transactions.models import TransactionFile


def _edit_deductions(file, breakdowns, data):
    """Keep each represented agent's inputs outside the live preview replacement."""
    forms = []
    represented = {agent.pk for agent in agent_sides(file)}
    for row in breakdowns:
        agent = row['agent']
        if not agent or agent.pk not in represented:
            continue
        prefix = f'dues-{agent.pk}'
        form = MonthlyDueDeductionForm(
            data if f'{prefix}-amount' in data else None, prefix=prefix,
            initial={'amount': row['deduction'] or None, 'comment': row['deduction_comment']},
            empty_permitted=not row['deduction_cents'], use_required_attribute=False,
        )
        if form.is_bound and form.is_valid() and form.cleaned_data:
            try:
                preview_monthly_due_deduction(
                    row, to_cents(form.cleaned_data['amount']), form.cleaned_data['comment'],
                )
            except ValidationError as error:
                form.add_error('amount', error)
        forms.append((agent, form))
    return forms


@transaction.atomic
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
    buyer_optional_opposite = transaction_workflow(file) in {
        WORKFLOW_BUYER_RESALE, WORKFLOW_BUYER_NEW_HOME,
    }
    show_seller_side = not (
        buyer_optional_opposite
        and not summary.get('seller', {}).get('has_saved_commission_info')
    )

    quick_side = request.POST.get('quick_side')
    popup = request.GET.get('dialog') == '1' and not quick_side
    if quick_side is not None and (
        quick_side not in ('buyer', 'seller') or (quick_side == 'seller' and not show_seller_side)
    ):
        raise Http404
    forms = {}
    for side_name in ('buyer', 'seller'):
        if quick_side and quick_side != side_name:
            continue
        if side_name == 'seller' and not show_seller_side:
            continue
        instance, _ = BillingSide.objects.get_or_create(file=file, side=side_name)
        forms[side_name] = BillingSideForm(
            request.POST or None, instance=instance, prefix=side_name, file=file,
            side=side_name, represented=side_name in represented, commission_only=bool(quick_side),
            auto_id='id_edit_%s' if popup else 'id_%s',
        )

    # A contact-only save never submits a commission, deduction or cap update.
    if 'contact_side' in request.POST:
        side_name = request.POST['contact_side']
        form = forms.get(side_name)
        if not form or 'outside_company' not in form.fields or form.fields['outside_company'].disabled:
            return JsonResponse({'error': 'This brokerage cannot be changed here.'}, status=403)
        try:
            values = {key: form.fields[key].clean(request.POST.get(form.add_prefix(key)))
                      for key in ('outside_company', 'outside_agent')}
        except ValidationError as exc:
            return JsonResponse({'error': exc.messages[0]}, status=400)
        name = values['outside_agent']
        company = values['outside_company']
        if not company or any(len(part) > 100 for part in name.rsplit(None, 1)):
            return JsonResponse({'error': 'Check the brokerage and agent name.'}, status=400)
        from contacts.services import attach_billing_contact
        instance = form.instance
        attach_billing_contact(file, instance, company, name, request.user)
        instance.save(update_fields=['brokerage_contact', 'brokerage_contact_manual'])
        return JsonResponse({'id': instance.brokerage_contact_id})

    preview = billing_preview_sides(file, request.POST) if request.POST and not quick_side else summary
    breakdowns = office_breakdowns(file, preview)
    deductions = [] if quick_side else _edit_deductions(file, breakdowns, request.POST)
    valid = (request.method == 'POST' and all(form.is_valid() for form in forms.values())
             and not any(form.errors for _, form in deductions))
    if valid:
        # A deduction can depend on the new commission. Save both or neither.
        with transaction.atomic():
            for side_name, form in forms.items():
                old_rate = form.instance.office_split_rate
                instance = form.save(commit=False)
                if ('outside_company' in form.fields and not form.fields['outside_company'].disabled
                        and form.add_prefix('outside_company') in request.POST):
                    from contacts.services import attach_billing_contact
                    attach_billing_contact(file, instance, form.cleaned_data['outside_company'],
                                           form.cleaned_data['outside_agent'], request.user)
                if old_rate != instance.office_split_rate:
                    AuditLog.record(request.user, 'File office split changed', 'BillingSide', instance.pk,
                                    f'{file.file_number} — {old_rate} to {instance.office_split_rate}')
                save_billing_side_draft(instance, file, request.user)
            for agent, deduction in deductions:
                if not deduction.is_bound or not deduction.has_changed():
                    continue
                try:
                    set_monthly_due_deduction(
                        file, agent, to_cents(deduction.cleaned_data['amount']),
                        deduction.cleaned_data['comment'], actor=request.user,
                    )
                except ValidationError as error:
                    deduction.add_error('amount', error)
                    valid = False
                    transaction.set_rollback(True)
                    break

    if valid:
        if file.billing_pushed_on is None:
            file.billing_pushed_on = timezone.localdate()
            file.save(update_fields=['billing_pushed_on', 'updated_at'])
        AuditLog.record(request.user, 'Billing draft saved', 'TransactionFile', file.pk,
                        f'Buyer/Seller billing drafts updated for {file.file_number}')
        breakdown, _ = refresh_file_commission(file, actor=request.user)
        cap_result = apply_file_cap_charge(file, breakdown, actor=request.user)

        messages.success(
            request,
            'Billing saved. Agent commission updated.' + cap_result['message'],
        )
        return redirect(f'{file.get_absolute_url()}?tab=billing')

    if quick_side:
        from transactions.views import _detail_context
        context = _detail_context(request, file, False)
        context['tab'] = 'billing'
        context['billing_sides'][quick_side]['commission_form'] = forms[quick_side]
        return render(request, 'transactions/file_detail.html', context)

    spec_mode = cap_spec_mode()
    reconciliation = None
    if spec_mode:
        from agents.reconciliation import commission_reconciliation
        reconciliation = commission_reconciliation(file)
    context = {}
    if popup:
        from transactions.views import _detail_context
        context = _detail_context(request, file, False)
        context.update(tab='billing', editor_base='transactions/file_detail.html')
    from contacts.models import Contact
    professionals = Contact.objects.filter(file_links__role='opposite_brokerage').exclude(
        company=''
    ).distinct().order_by('company', 'last_name')
    return render(request, 'billing/edit.html', {
        'professionals': professionals,
        **context, 'billing_popup': popup, 'deduction_forms': deductions,
        'file': file,
        'forms': forms,
        'summary': preview,
        'billing_totals': billing_totals_summary(file, preview),
        'office_breakdown': office_breakdown_summary(file, preview),
        'office_breakdowns': breakdowns,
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
        'agent_monthly_dues': _monthly_dues_context(file),
        'billing_is_draft': billing_is_draft_state(file),
        'clear_trust_account': clear_trust_account_state(file),
        'deal_type_label': file.get_deal_type_display(),
    })


def _monthly_dues_context(file):
    from agents.services import monthly_due_ledger
    from transactions.services import assigned_agents
    result = {}
    for agent in assigned_agents(file):
        ledger = monthly_due_ledger(agent)
        result[agent.pk] = {
            'outstanding_cents': ledger.get('outstanding_cents', 0),
            'outstanding': ledger.get('outstanding'),
            'focus_period': ledger.get('focus_period') or timezone.localdate().replace(day=1),
            'ledger': ledger,
        }
    return result


@require_POST
def billing_clear_trust_account(request, pk):
    """B06: record an actual trust-to-chequing transfer for buyer new-home commission."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(
        TransactionFile.objects.select_related('agent__user'), pk=pk,
    )
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=details')
    state = clear_trust_account_state(file)
    if not state['visible']:
        messages.info(request, 'There is no eligible buyer commission trust balance to clear.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    if file.is_completed:
        messages.error(request, 'This file is completed and locked. Reopen completion with a reason first.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
    form = ClearTrustAccountForm(request.POST, request.FILES or None)
    eligible_transfer_cents = state.get('eligible_transfer_cents') or 0
    if eligible_transfer_cents > 0:
        form.fields['amount'].widget.attrs['max'] = (
            f'{from_cents(eligible_transfer_cents):.2f}'
        )
    if form.is_valid():
        data = form.cleaned_data
        from transactions.services import (
            buyer_new_home_commission_figures, record_trust_payout,
            start_commission_payout,
        )
        from transactions.trust_workflow import cleared_available_cents
        amount_cents = to_cents(data['amount'])
        if amount_cents > eligible_transfer_cents:
            form.add_error(
                'amount',
                'Amount cannot exceed the eligible cleared builder commission '
                f'({format_cad_cents(eligible_transfer_cents)} available).',
            )
        elif amount_cents > buyer_new_home_commission_figures(
            file,
            expected_cents=state['summary']['expected_cents'],
            outside_required_cents=state['summary']['outside_required_cents'],
            as_of=data['date_paid'],
        )['eligible_cleared_remaining_cents']:
            form.add_error(
                None,
                'Transfer date cannot be earlier than the payment clearance date.',
            )
        if amount_cents > cleared_available_cents(file, as_of=data['date_paid']):
            form.add_error(
                None,
                'Transfer date cannot be earlier than the payment clearance date.',
            )
        if not form.errors:
            try:
                with transaction.atomic():
                    summary = state['summary']
                    if not summary.get('started'):
                        start_commission_payout(file, actor=request.user)
                    payout = record_trust_payout(
                        file,
                        payment_type='brokerage_account',
                        amount_cents=amount_cents,
                        date_paid=data['date_paid'],
                        method=data['method'],
                        reference=data['reference'],
                        notes=data['notes'],
                        scan=data.get('scan') or (
                            request.FILES.get('scan') if request.FILES else None
                        ),
                        paid_to=state['destination'],
                        actor=request.user,
                        side='buyer' if file.representation == 'buyer' else '',
                    )
            except (ValueError, PermissionError, ValidationError) as exc:
                form.add_error(None, str(exc))
            else:
                AuditLog.record(
                    request.user, 'Transfer to Chequing recorded',
                    'TrustPayout', payout.pk,
                    f'{file.file_number}: Transfer to Chequing recorded for '
                    f'{payout.amount_cents} cents; no bank instruction was sent.',
                )
                messages.success(
                    request,
                    'Transfer to Chequing recorded in the trust ledger. '
                    'Agent Payout is available once Broker Review Done is set for the current figures.',
                )
                url = f'{file.get_absolute_url()}?tab=billing#clear-trust-account'
                if request.headers.get('X-Trust-Upload'):
                    return JsonResponse({'redirect': url})
                return redirect(url)
    if request.headers.get('X-Trust-Upload'):
        return JsonResponse({'errors': form.errors}, status=422)
    messages.error(request, 'Please correct the trust transfer errors below.')
    from transactions.views import _detail_context
    context = _detail_context(request, file, False)
    context.update({
        'tab': 'billing',
        'clear_trust_form': form,
    })
    return render(request, 'transactions/file_detail.html', context)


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
    if file.is_completed:
        messages.error(request, 'Reopen the completed file with a reason before changing Billing.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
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
            form.add_error('amount', error)
        else:
            messages.success(
                request,
                f'Monthly due deduction saved for {agent.full_name}. Final pay updated.',
            )
            return redirect(f'{file.get_absolute_url()}?tab=billing')

    from transactions.views import _detail_context
    context = _detail_context(request, file, False)
    context.update({
        'tab': 'billing', 'deduction_form': form, 'deduction_editing_agent_id': agent.pk,
    })
    return render(request, 'transactions/file_detail.html', context)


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
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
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
    visible_side_outputs = {
        side_name: side_data
        for side_name, side_data in sides.items()
        if side_name == 'buyer' or f'{side_name}-commission_mode' in request.POST
    }
    breakdowns = office_breakdowns(file, sides)
    deductions = _edit_deductions(file, breakdowns, request.POST)
    return render(request, 'billing/partials/live_preview.html', {
        'file': file,
        'preview_sides': sides,
        'deduction_forms': deductions,
        'side_outputs': visible_side_outputs,
        'billing_totals': billing_totals_summary(file, sides),
        'office_breakdown': office_breakdown_summary(file, sides),
        'office_breakdowns': breakdowns,
        'cap_spec_mode': cap_spec_mode(),
        'billing_is_draft': billing_is_draft_state(file),
        'agent_monthly_dues': _monthly_dues_context(file),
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
    if file.is_completed:
        messages.error(request, 'Reopen the completed file with a reason before changing Billing.')
        return redirect(f'{file.get_absolute_url()}?tab=billing')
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
