from django.contrib import messages
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from accounts import throttling
from accounts.forms import (
    AdminAccountForm, AdminDetailsForm, AdminPasswordForm, AgentStatusForm,
    ChangePasswordForm, LoginForm,
)
from accounts.mixins import AgentRequiredMixin
from accounts.models import User
from agents.services import ensure_cap_period, monthly_due_ledger
from billing.services import cap_summary
from core.mixins import AdminRequiredMixin
from core.models import AuditLog


def _login_view(request, role, template_name):
    if request.user.is_authenticated and request.user.role == role:
        return redirect('home')

    form = LoginForm(request.POST or None)
    context = {
        'form': form,
        'role': role,
        'template_name': template_name,
    }

    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        if throttling.is_locked(email):
            form.add_error(None, 'Too many failed attempts. Please wait before trying again.')
        elif form.is_valid():
            user = authenticate(
                request,
                username=form.cleaned_data['email'],
                password=form.cleaned_data['password'],
            )
            if user is None or user.role != role:
                throttling.record_failure(request, email)
                form.add_error(None, 'Invalid email or password for this sign-in page.')
            else:
                throttling.clear_failures(email)
                login(request, user)
                messages.success(request, f'Signed in as {user.get_full_name() or user.email}.')
                return redirect('overview' if role == 'admin' else 'agent_files')

    return render(request, template_name, context)


def admin_login(request):
    return _login_view(request, 'admin', 'accounts/login_admin.html')


def agent_login(request):
    return _login_view(request, 'agent', 'accounts/login_agent.html')


class MyProfileView(AgentRequiredMixin, TemplateView):
    template_name = 'accounts/my_profile.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.agent_profile
        context['profile'] = profile
        ensure_cap_period(profile)
        context['cap'] = cap_summary(profile)
        context['due_ledger'] = monthly_due_ledger(profile)
        context['status_form'] = kwargs.get('status_form') or AgentStatusForm(instance=profile)
        return context


def change_my_password(request):
    """Agents change their own password after proving the current one.

    GET renders the form; POST validates and either re-renders with field
    errors or saves and redirects. Other sessions are signed out by Django's
    session auth hash, while this browser stays signed in.
    """
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    profile = request.user.agent_profile

    if request.method != 'POST':
        return render(request, 'accounts/password_change.html', {
            'form': ChangePasswordForm(user=request.user),
        })

    if throttling.is_locked(request.user.email):
        return render(request, 'accounts/password_change.html', {
            'form': ChangePasswordForm(user=request.user),
            'lockout_error': 'Too many failed attempts. Please wait before trying again.',
        })

    form = ChangePasswordForm(request.POST, user=request.user)
    if not form.is_valid():
        # Only a wrong current password counts towards the lockout; a mismatch
        # or a weak new password must not lock the agent out.
        if 'current_password' in form.errors:
            throttling.record_failure(request, request.user.email)
        return render(request, 'accounts/password_change.html', {'form': form})

    request.user.set_password(form.cleaned_data['new_password1'])
    request.user.save(update_fields=['password'])
    update_session_auth_hash(request, request.user)
    throttling.clear_failures(request.user.email)
    AuditLog.record(
        request.user, 'Agent password changed', 'AgentProfile', profile.pk,
        'Password changed by the agent; value not stored.',
    )
    messages.success(request, 'Your password has been changed.')
    return redirect('my_profile')


@require_POST
def update_my_status(request):
    """POST-only. Agents can change only their own profile Status."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    profile = request.user.agent_profile
    form = AgentStatusForm(request.POST, instance=profile)
    if form.is_valid():
        old = profile.status
        form.save()
        AuditLog.record(request.user, 'Profile status updated', 'AgentProfile', profile.pk,
                        f'{old} → {profile.status}')
        messages.success(request, 'Your status has been updated.')
    else:
        messages.error(request, 'Choose a valid status: Active, Moved or On Hold.')
    return redirect('my_profile')


def _admin_login_redirect(request):
    """Return a redirect for anyone who is not an administrator, else None."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    return None


class AdminAccountListView(AdminRequiredMixin, ListView):
    """Administrator accounts. Agent accounts stay on the Manage Agents page."""

    model = User
    template_name = 'accounts/admin_list.html'
    context_object_name = 'admins'
    paginate_by = 20

    def get_queryset(self):
        return User.objects.filter(role='admin').order_by(
            'first_name', 'last_name', 'email',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_admin_count'] = User.objects.filter(
            role='admin', is_active=True,
        ).count()
        return context


def admin_create(request):
    """Create another administrator with their own name and login."""
    response = _admin_login_redirect(request)
    if response:
        return response

    form = AdminAccountForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            admin = User.objects.create_user(
                email=form.cleaned_data['email'],
                password=form.cleaned_data['password1'],
                role='admin',
                first_name=form.cleaned_data['first_name'].strip(),
                last_name=form.cleaned_data['last_name'].strip(),
            )
            AuditLog.record(
                request.user, 'Admin account created', 'User', admin.pk,
                f'{admin.get_full_name()} ({admin.email})',
            )
        messages.success(
            request,
            f'{admin.get_full_name()} can now sign in at the admin login page.',
        )
        return redirect('admin_list')
    return render(request, 'accounts/admin_form.html', {
        'form': form, 'title': 'Add Administrator', 'mode': 'create',
    })


def admin_edit(request, pk):
    """Edit an administrator's name and login email."""
    response = _admin_login_redirect(request)
    if response:
        return response
    admin = get_object_or_404(User, pk=pk, role='admin')

    form = AdminDetailsForm(request.POST or None, instance=admin)
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        AuditLog.record(
            request.user, 'Admin account updated', 'User', saved.pk,
            f'{saved.get_full_name()} ({saved.email})',
        )
        messages.success(request, 'Administrator details saved.')
        return redirect('admin_edit', pk=saved.pk)

    active_others = User.objects.filter(
        role='admin', is_active=True,
    ).exclude(pk=admin.pk).exists()
    return render(request, 'accounts/admin_form.html', {
        'form': form,
        'admin_account': admin,
        'title': 'Edit Administrator',
        'mode': 'edit',
        'is_last_active_admin': admin.is_active and not active_others,
    })


@require_POST
def admin_set_password(request, pk):
    response = _admin_login_redirect(request)
    if response:
        return response
    admin = get_object_or_404(User, pk=pk, role='admin')

    form = AdminPasswordForm(request.POST)
    if form.is_valid():
        admin.set_password(form.cleaned_data['password1'])
        admin.save(update_fields=['password'])
        # Changing your own password must not sign this browser out.
        if admin.pk == request.user.pk:
            update_session_auth_hash(request, admin)
        AuditLog.record(
            request.user, 'Admin password replaced', 'User', admin.pk,
            'Password replaced by an administrator; value not stored in audit log.',
        )
        messages.success(request, 'A new password has been set for this administrator.')
    else:
        messages.error(request, 'The new password did not meet the brokerage password rule.')
    return redirect('admin_edit', pk=admin.pk)


@require_POST
def admin_toggle(request, pk):
    """Disable or re-enable an administrator without deleting their history."""
    response = _admin_login_redirect(request)
    if response:
        return response
    target = get_object_or_404(User, pk=pk, role='admin')
    action = request.POST.get('action')

    if action not in {'disable', 'enable'}:
        messages.error(request, 'Unknown administrator action.')
        return redirect('admin_list')

    if action == 'disable':
        if target.pk == request.user.pk:
            messages.error(
                request, 'You cannot disable your own account. Ask another administrator.',
            )
            return redirect('admin_edit', pk=target.pk)
        with transaction.atomic():
            # IMMEDIATE transactions serialise writers on SQLite, so this
            # count-and-update cannot leave the portal with no active admin.
            other_active = User.objects.filter(
                role='admin', is_active=True,
            ).exclude(pk=target.pk).exists()
            if not other_active:
                messages.error(request, 'The last active administrator cannot be disabled.')
                return redirect('admin_edit', pk=target.pk)
            if target.is_active:
                target.is_active = False
                target.save(update_fields=['is_active'])
                AuditLog.record(
                    request.user, 'Admin deactivated', 'User', target.pk,
                    f'{target.get_full_name()} ({target.email}) can no longer sign in.',
                )
        messages.success(request, f'{target.get_full_name()} has been disabled.')
    else:
        if not target.is_active:
            target.is_active = True
            target.save(update_fields=['is_active'])
            AuditLog.record(
                request.user, 'Admin reactivated', 'User', target.pk,
                f'{target.get_full_name()} ({target.email}) can sign in again.',
            )
        messages.success(request, f'{target.get_full_name()} can sign in again.')
    return redirect('admin_list')
