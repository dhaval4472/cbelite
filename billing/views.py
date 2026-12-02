from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from billing.forms import BillingSideForm
from billing.models import BillingSide
from billing.services import (
    apply_file_cap_charge, billing_accessible, billing_preview_sides,
    billing_sides_summary, billing_totals_summary, calculate_side_values,
    cap_posted, ensure_billing_sides, office_breakdown_summary, office_breakdowns,
    refresh_file_commission, represented_sides, side_completion_reason,
)
from core.models import AuditLog
from transactions.models import TransactionFile


def billing_edit(request, pk):
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile.objects.select_related('agent__user'), pk=pk)
    if not billing_accessible(file):
        messages.error(request, 'Billing opens after this file is finalized.')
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
        AuditLog.record(request.user, 'Billing draft saved', 'TransactionFile', file.pk,
                        f'Buyer/Seller billing drafts updated for {file.file_number}')
        breakdown, _ = refresh_file_commission(file, actor=request.user)
        cap_result = apply_file_cap_charge(file, breakdown, actor=request.user)

        messages.success(
            request,
            'Billing draft saved. Agent commission updated.' + cap_result['message'],
        )
        return redirect(f'{file.get_absolute_url()}?tab=billing')

    return render(request, 'billing/edit.html', {
        'file': file,
        'forms': forms,
        'summary': summary,
        'billing_totals': billing_totals_summary(file, summary),
        'office_breakdown': office_breakdown_summary(file),
        'office_breakdowns': office_breakdowns(file),
        'billing_incomplete_reason': side_completion_reason(),
        'cap_posted': cap_posted(file),
    })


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
    })
