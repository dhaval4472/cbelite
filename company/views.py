from functools import wraps

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from company.forms import (
    EsignProfileForm, OfficeForm, RegionForm, RoleForm,
)
from company.models import EsignProfile, Office, Permission, Region, Role
from core.models import AuditLog


def admin_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('admin_login')
        if request.user.role != 'admin':
            return redirect('home')
        return view(request, *args, **kwargs)
    return wrapper


@admin_required
def home(request):
    return render(request, 'company/home.html', {
        'region_count': Region.objects.count(),
        'office_count': Office.objects.count(),
        'role_count': Role.objects.count(),
        'esign_count': EsignProfile.objects.count(),
        'inactive_regions': Region.objects.filter(is_active=False).count(),
        'inactive_offices': Office.objects.filter(is_active=False).count(),
    })


def _permission_groups(selected_ids):
    groups = []
    for permission in Permission.objects.all():
        group = next((item for item in groups if item['name'] == permission.group), None)
        if group is None:
            group = {'name': permission.group, 'permissions': []}
            groups.append(group)
        group['permissions'].append({
            'permission': permission,
            'checked': permission.pk in selected_ids,
        })
    return groups


def _selected_ids(form, instance):
    if form is not None and form.is_bound:
        return {
            int(value) for value in form.data.getlist('permissions') if str(value).isdigit()
        }
    if instance is not None and instance.pk:
        return set(instance.permissions.values_list('pk', flat=True))
    return set()


# -- regions ---------------------------------------------------------------
@admin_required
def region_list(request):
    editing = None
    if request.GET.get('edit'):
        editing = get_object_or_404(Region, pk=request.GET['edit'])
    form = RegionForm(request.POST or None, instance=editing)
    if request.method == 'POST' and form.is_valid():
        region = form.save()
        AuditLog.record(request.user, 'Region saved', 'Region', region.pk, region.name)
        messages.success(request, 'Region saved.')
        return redirect('region_list')
    return render(request, 'company/region_list.html', {
        'regions': Region.objects.all(), 'form': form, 'editing': editing,
    })


@admin_required
@require_POST
def region_toggle(request, pk):
    region = get_object_or_404(Region, pk=pk)
    region.is_active = not region.is_active
    region.save(update_fields=['is_active', 'updated_at'])
    AuditLog.record(
        request.user, 'Region status changed', 'Region', region.pk,
        f'{region.name}: {"enabled" if region.is_active else "disabled"}',
    )
    messages.success(
        request,
        f'Region {"enabled" if region.is_active else "disabled"}. '
        'Its history is preserved.',
    )
    return redirect('region_list')


# -- offices ---------------------------------------------------------------
@admin_required
def office_list(request):
    editing = None
    if request.GET.get('edit'):
        editing = get_object_or_404(Office, pk=request.GET['edit'])
    form = OfficeForm(request.POST or None, instance=editing)
    if request.method == 'POST' and form.is_valid():
        office = form.save()
        AuditLog.record(request.user, 'Office saved', 'Office', office.pk, office.name)
        messages.success(request, 'Office saved.')
        return redirect('office_list')
    return render(request, 'company/office_list.html', {
        'offices': Office.objects.select_related('region').all(),
        'form': form, 'editing': editing,
    })


@admin_required
@require_POST
def office_toggle(request, pk):
    office = get_object_or_404(Office, pk=pk)
    office.is_active = not office.is_active
    office.save(update_fields=['is_active', 'updated_at'])
    AuditLog.record(
        request.user, 'Office status changed', 'Office', office.pk,
        f'{office.name}: {"enabled" if office.is_active else "disabled"}',
    )
    messages.success(
        request,
        f'Office {"enabled" if office.is_active else "disabled"}. '
        'Its history is preserved.',
    )
    return redirect('office_list')


# -- roles -----------------------------------------------------------------
@admin_required
def role_list(request):
    editing = None
    if request.GET.get('edit'):
        editing = get_object_or_404(Role, pk=request.GET['edit'])
    form = RoleForm(request.POST or None, instance=editing)
    if request.method == 'POST' and form.is_valid():
        role = form.save()
        AuditLog.record(request.user, 'Role saved', 'Role', role.pk, role.name)
        messages.success(request, 'Role saved.')
        return redirect('role_list')
    return render(request, 'company/role_list.html', {
        'roles': Role.objects.prefetch_related('permissions').all(),
        'form': form, 'editing': editing,
        'permission_groups': _permission_groups(_selected_ids(form, editing)),
    })


@admin_required
@require_POST
def role_toggle(request, pk):
    role = get_object_or_404(Role, pk=pk)
    role.is_active = not role.is_active
    role.save(update_fields=['is_active', 'updated_at'])
    AuditLog.record(
        request.user, 'Role status changed', 'Role', role.pk,
        f'{role.name}: {"enabled" if role.is_active else "disabled"}',
    )
    messages.success(request, f'Role {"enabled" if role.is_active else "disabled"}.')
    return redirect('role_list')


# -- e-signature profiles --------------------------------------------------
@admin_required
def esign_list(request):
    editing = None
    if request.GET.get('edit'):
        editing = get_object_or_404(EsignProfile, pk=request.GET['edit'])
    form = EsignProfileForm(request.POST or None, instance=editing)
    if request.method == 'POST' and form.is_valid():
        profile = form.save()
        AuditLog.record(
            request.user, 'E-signature profile saved', 'EsignProfile',
            profile.pk, profile.name,
        )
        messages.success(request, 'E-signature profile saved.')
        return redirect('esign_profile_list')
    return render(request, 'company/esign_list.html', {
        'profiles': EsignProfile.objects.prefetch_related('permissions').all(),
        'form': form, 'editing': editing,
        'permission_groups': _permission_groups(_selected_ids(form, editing)),
    })


@admin_required
@require_POST
def esign_toggle(request, pk):
    profile = get_object_or_404(EsignProfile, pk=pk)
    profile.is_active = not profile.is_active
    profile.save(update_fields=['is_active', 'updated_at'])
    AuditLog.record(
        request.user, 'E-signature profile status changed', 'EsignProfile',
        profile.pk, f'{profile.name}: {"enabled" if profile.is_active else "disabled"}',
    )
    messages.success(
        request, f'E-signature profile {"enabled" if profile.is_active else "disabled"}.',
    )
    return redirect('esign_profile_list')
