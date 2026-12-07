from django.contrib import messages
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from accounts import throttling
from accounts.forms import AgentStatusForm, ChangePasswordForm, LoginForm
from accounts.mixins import AgentRequiredMixin
from agents.services import ensure_cap_period, monthly_due_ledger
from billing.services import cap_summary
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
