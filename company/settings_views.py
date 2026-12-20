"""Settings pages: Deal Types for Brokers and Administrators."""
from functools import wraps

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from company.forms import DealTypeForm
from company.permissions import can_manage_deal_types, is_office_user
from core.models import AuditLog
from transactions.deal_types import unique_deal_type_key
from transactions.models import DealType


def deal_types_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('admin_login')
        if not can_manage_deal_types(request.user):
            if request.user.role == 'agent':
                return redirect('agent_home')
            messages.error(request, 'Broker or Administrator access is required for settings.')
            return redirect('overview')
        return view(request, *args, **kwargs)
    return wrapper


def _render_list(request, *, form=None, editing=None, adding=False):
    return render(request, 'company/deal_type_list.html', {
        'deal_types': DealType.objects.all().order_by('pk'),
        'form': form,
        'editing': editing,
        'adding': adding,
    })


@deal_types_required
def settings_home(request):
    return render(request, 'company/settings_home.html', {
        'deal_type_count': DealType.objects.filter(is_active=True).count(),
    })


@deal_types_required
def deal_type_list(request):
    adding = request.GET.get('add') == '1'
    editing = None
    if request.GET.get('edit'):
        editing = get_object_or_404(DealType, pk=request.GET['edit'])
    form = None
    if adding:
        form = DealTypeForm()
    elif editing is not None:
        form = DealTypeForm(instance=editing)
    return _render_list(request, form=form, editing=editing, adding=adding)


@deal_types_required
def deal_type_create(request):
    if request.method != 'POST':
        return _render_list(request, form=DealTypeForm(), adding=True)
    form = DealTypeForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            row = form.save(commit=False)
            row.key = unique_deal_type_key(form.cleaned_data['name'])
            row.is_active = True
            row.save()
            AuditLog.record(
                request.user, 'Deal Type created', 'DealType', row.pk,
                f'{row.name} ({row.key}); office only: {"yes" if row.office_only else "no"}',
            )
        messages.success(request, f'Deal Type “{row.name}” added.')
        return redirect('deal_type_list')
    return _render_list(request, form=form, adding=True)


@deal_types_required
def deal_type_edit(request, pk):
    row = get_object_or_404(DealType, pk=pk)
    if request.method != 'POST':
        return _render_list(request, form=DealTypeForm(instance=row), editing=row)
    form = DealTypeForm(request.POST, instance=row)
    if form.is_valid():
        saved = form.save(commit=False)
        # key is immutable; preserve existing record identity and relationships
        saved.key = row.key
        saved.save()
        AuditLog.record(
            request.user, 'Deal Type updated', 'DealType', saved.pk,
            f'{saved.name} ({saved.key}); office only: {"yes" if saved.office_only else "no"}',
        )
        messages.success(request, 'Deal Type saved.')
        return redirect('deal_type_list')
    return _render_list(request, form=form, editing=row)


@deal_types_required
@require_POST
def deal_type_archive(request, pk):
    row = get_object_or_404(DealType, pk=pk)
    if row.is_active:
        row.is_active = False
        row.save(update_fields=['is_active', 'updated_at'])
        AuditLog.record(
            request.user, 'Deal Type archived', 'DealType', row.pk,
            f'{row.name} ({row.key}) archived; existing transaction relationships preserved.',
        )
        messages.success(
            request,
            f'Deal Type “{row.name}” removed from future selections. Existing files keep it.',
        )
    else:
        messages.info(request, 'This Deal Type is already archived.')
    return redirect('deal_type_list')
