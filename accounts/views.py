from django.contrib import messages
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from accounts import throttling
from accounts.emails import (
    send_email_change_notice, send_email_change_verification, send_password_reset,
)
from accounts.forms import (
    AdminAccountForm, AdminDetailsForm, AdminPasswordForm, ChangePasswordForm,
    ForgotPasswordForm, LoginForm, NewPasswordForm,
)
from accounts.mixins import AgentRequiredMixin
from accounts.models import AgentInvite, EmailChangeRequest, User, hash_token
from accounts.services import (
    agent_can_accept_invite, password_reset_allowed, record_password_reset_request,
    revoke_outstanding_email_changes, revoke_outstanding_invites,
)
from accounts.tokens import (
    decode_uid, password_reset_token, password_reset_token_valid,
)
from agents.forms import NotificationPreferencesForm
from agents.reminders import month_event_counts, month_events
from agents.services import ensure_cap_period, monthly_due_ledger
from billing.services import cap_summary
from core.mixins import AdminRequiredMixin
from core.models import AuditLog
from transactions.services import files_for_user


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
                blocked_agent = False
                if role == 'agent':
                    candidate = User.objects.filter(email__iexact=email, role='agent').first()
                    if candidate:
                        profile = getattr(candidate, 'agent_profile', None)
                        unavailable = (
                            not candidate.is_active or profile is None
                            or not profile.can_access_account
                        )
                        if unavailable and candidate.check_password(form.cleaned_data['password']):
                            blocked_agent = True
                form.add_error(
                    None,
                    'Your agent account is not available. Please contact your administrator.'
                    if blocked_agent else 'Invalid email or password for this sign-in page.',
                )
            else:
                throttling.clear_failures(email)
                login(request, user)
                messages.success(request, f'Welcome, {user.get_short_name()}.')
                return redirect('overview' if role == 'admin' else 'agent_home')

    return render(request, template_name, context)


def admin_login(request):
    return _login_view(request, 'admin', 'accounts/login_admin.html')


def agent_login(request):
    return _login_view(request, 'agent', 'accounts/login_agent.html')


def _agent_from_uid(uidb64):
    pk = decode_uid(uidb64)
    if not pk:
        return None
    return User.objects.filter(pk=pk, role='agent').select_related(
        'agent_profile',
    ).first()


def _find_invite(user, token):
    if user is None or not token:
        return None
    return AgentInvite.objects.filter(
        user=user, token_hash=hash_token(token),
    ).select_related('user__agent_profile').first()


def _invite_problem(user, invite):
    """Return a short reason when an invite cannot be used, else ``None``."""
    if user is None or invite is None:
        return 'This invitation link is not valid.'
    if invite.used_at:
        return 'This invitation link has already been used. Sign in or reset your password.'
    if invite.revoked_at:
        return 'This invitation link was replaced or cancelled. Ask your administrator to resend it.'
    if not invite.is_usable:
        if invite.mark_expired():
            AuditLog.record(
                None, 'Agent invite expired', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Expired invitation link opened for {invite.email}; no password was set.',
            )
        return 'This invitation link has expired. Ask your administrator to resend it.'
    if not agent_can_accept_invite(user):
        return (
            'This agent account is not active. Ask your administrator to enable '
            'account access, then resend the invitation.'
        )
    return None


def agent_invite_accept(request, uidb64, token):
    """One-time invitation link: the agent chooses their first password."""
    user = _agent_from_uid(uidb64)
    invite = _find_invite(user, token)
    problem = _invite_problem(user, invite)

    if problem:
        return render(request, 'accounts/account_link.html', {
            'title': 'Set your password',
            'problem': problem,
            'link_state': 'invalid',
        }, status=400 if user is None else 200)

    form = NewPasswordForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        claimed = False
        with transaction.atomic():
            claimed = AgentInvite.objects.filter(
                pk=invite.pk, used_at__isnull=True, revoked_at__isnull=True,
                expired_at__isnull=True,
            ).update(used_at=timezone.now()) == 1
            if claimed:
                user.set_password(form.cleaned_data['password1'])
                user.save(update_fields=['password'])
        if not claimed:
            return render(request, 'accounts/account_link.html', {
                'title': 'Set your password',
                'problem': 'This invitation link has already been used. Sign in instead.',
                'link_state': 'invalid',
            })
        invite.refresh_from_db()
        revoke_outstanding_invites(user, actor=None, reason='invitation accepted')
        throttling.clear_failures(user.email)
        AuditLog.record(
            None, 'Agent invite used', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            f'{user.email} set an initial password from an invitation link; value not stored.',
        )
        messages.success(
            request,
            'Your password is set. Sign in with your email address and new password.',
        )
        return redirect('agent_login')

    return render(request, 'accounts/agent_invite.html', {
        'form': form,
        'invite': invite,
        'agent_name': user.get_full_name(),
        'email': user.email,
        'expires_at': invite.expires_at,
    })


def agent_forgot_password(request):
    """Request a reset link without revealing whether the email exists."""
    if request.user.is_authenticated and request.user.role == 'agent':
        return redirect('agent_home')

    form = ForgotPasswordForm(request.POST or None)
    submitted = False
    if request.method == 'POST' and form.is_valid():
        email = form.cleaned_data['email']
        ip_address = request.META.get('REMOTE_ADDR', '')
        if not password_reset_allowed(email, ip_address):
            form.add_error(
                None,
                'Too many password reset requests. Please wait before trying again.',
            )
        else:
            record_password_reset_request(email, ip_address)
            submitted = True
            user = User.objects.filter(
                email__iexact=email, role='agent',
            ).select_related('agent_profile').first()
            if user is not None and agent_can_accept_invite(user):
                token = password_reset_token(user)
                try:
                    send_password_reset(user, token, request)
                except Exception:
                    AuditLog.record(
                        None, 'Agent password reset email failed', 'AgentProfile',
                        getattr(user.agent_profile, 'pk', ''),
                        f'Reset email to {user.email} could not be sent; no token was stored.',
                    )
                else:
                    AuditLog.record(
                        None, 'Agent password reset requested', 'AgentProfile',
                        getattr(user.agent_profile, 'pk', ''),
                        f'Reset link sent to {user.email}; no password value was stored.',
                    )

    return render(request, 'accounts/password_reset_request.html', {
        'form': form, 'submitted': submitted,
    })


def _valid_reset_user(uidb64, token):
    user = _agent_from_uid(uidb64)
    if user is None or not password_reset_token_valid(user, token):
        return None
    return user if agent_can_accept_invite(user) else None


def agent_password_reset_confirm(request, uidb64, token):
    user = _valid_reset_user(uidb64, token)
    if user is None:
        return render(request, 'accounts/account_link.html', {
            'title': 'Reset your password',
            'problem': (
                'This password reset link is invalid or has expired. '
                'Request a new link from the agent sign-in page.'
            ),
            'link_state': 'invalid',
        })

    form = NewPasswordForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        if not _valid_reset_user(uidb64, token):
            return render(request, 'accounts/account_link.html', {
                'title': 'Reset your password',
                'problem': 'This password reset link is no longer valid. Request a new one.',
                'link_state': 'invalid',
            })
        user.set_password(form.cleaned_data['password1'])
        user.save(update_fields=['password'])
        revoke_outstanding_invites(user, actor=None, reason='password reset')
        throttling.clear_failures(user.email)
        AuditLog.record(
            None, 'Agent password reset completed', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            f'{user.email} set a new password from a reset link; value not stored.',
        )
        messages.success(request, 'Your password has been reset. Sign in with the new password.')
        return redirect('agent_login')

    return render(request, 'accounts/password_reset_confirm.html', {
        'form': form,
        'email': user.email,
    })


def _find_email_change(user, token):
    if user is None or not token:
        return None
    return EmailChangeRequest.objects.filter(
        user=user, token_hash=hash_token(token),
    ).first()


def agent_email_change_confirm(request, uidb64, token):
    """Public confirmation page reached from the email sent to the new address."""
    user = _agent_from_uid(uidb64)
    change = _find_email_change(user, token)

    if user is None or change is None:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new login email',
            'problem': 'This verification link is not valid.',
            'link_state': 'invalid',
        })
    profile = getattr(user, 'agent_profile', None)
    if profile is not None and profile.status == 'moved':
        change.cancel()
        AuditLog.record(
            None, 'Agent email change cancelled', 'AgentProfile', profile.pk,
            f'Verification for {change.new_email} refused because the account is closed; '
            'login email unchanged.',
        )
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new login email',
            'problem': 'This agent account is closed, so the login email cannot be changed.',
            'link_state': 'invalid',
        })
    if change.verified_at:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new login email',
            'problem': 'This email change has already been verified.',
            'link_state': 'invalid',
        })
    if change.cancelled_at:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new login email',
            'problem': 'This email change was cancelled. Ask your administrator to start again.',
            'link_state': 'invalid',
        })
    if not change.is_usable:
        if change.mark_expired():
            AuditLog.record(
                None, 'Agent email change expired', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Verification link for {change.new_email} expired; login email unchanged.',
            )
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new login email',
            'problem': 'This verification link has expired. Ask your administrator to resend it.',
            'link_state': 'invalid',
        })

    error = ''
    if request.method == 'POST':
        if user.email != change.old_email:
            change.cancel()
            error = 'The login email has already changed. Ask your administrator to start again.'
        elif User.objects.filter(
            email__iexact=change.new_email,
        ).exclude(pk=user.pk).exists():
            change.cancel()
            AuditLog.record(
                None, 'Agent email change cancelled', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'{change.new_email} is used by another account; login email unchanged.',
            )
            error = 'That email address is now used by another account. Ask your administrator to choose another.'
        else:
            with transaction.atomic():
                claimed = EmailChangeRequest.objects.filter(
                    pk=change.pk, verified_at__isnull=True,
                    cancelled_at__isnull=True, expired_at__isnull=True,
                ).update(verified_at=timezone.now()) == 1
                if claimed:
                    user.email = change.new_email
                    user.save(update_fields=['email'])
            if not claimed:
                return render(request, 'accounts/account_link.html', {
                    'title': 'Verify your new login email',
                    'problem': 'This verification link has already been used.',
                    'link_state': 'invalid',
                })
            change.refresh_from_db()
            revoke_outstanding_email_changes(
                user, actor=None, reason='another request was verified',
            )
            revoke_outstanding_invites(user, actor=None, reason='login email changed')
            AuditLog.record(
                None, 'Agent email changed', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Login email changed from {change.old_email} to {change.new_email} after verification.',
            )
            try:
                send_email_change_notice(change, request)
            except Exception:
                pass
            messages.success(
                request,
                f'Your login email is now {change.new_email}. Sign in with the new address.',
            )
            return redirect('agent_login')

    return render(request, 'accounts/email_change_confirm.html', {
        'change': change,
        'agent_name': user.get_full_name(),
        'error': error,
    })


class AgentHomeView(AgentRequiredMixin, TemplateView):
    template_name = 'accounts/agent_home.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.agent_profile
        files = files_for_user(self.request.user)
        context['profile'] = profile
        context['due_ledger'] = monthly_due_ledger(profile)
        context['file_count'] = files.count()
        context['recent_files'] = files.order_by('-created_at', '-pk')[:4]
        events = month_events(self.request.user)
        context['this_month_events'] = events
        context['this_month_counts'] = month_event_counts(events)
        return context


class MyProfileView(AgentRequiredMixin, TemplateView):
    template_name = 'accounts/my_profile.html'

    def dispatch(self, request, *args, **kwargs):
        if (
            request.user.is_authenticated and request.user.role == 'agent'
            and not request.user.agent_profile.profile_visible_to_agent
        ):
            messages.info(request, 'Your profile is not available. Contact your administrator.')
            return redirect('agent_home')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.agent_profile
        context['profile'] = profile
        ensure_cap_period(profile)
        context['cap'] = cap_summary(profile)
        context['due_ledger'] = monthly_due_ledger(profile)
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


def notification_preferences(request):
    """An agent controls their own reminder emails. No admin data is exposed."""
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    profile = request.user.agent_profile
    form = NotificationPreferencesForm(request.POST or None, instance=profile)
    if request.method == 'POST' and form.is_valid():
        form.save()
        AuditLog.record(
            request.user, 'Reminder preferences updated', 'AgentProfile', profile.pk,
            'Agent changed their own reminder email preferences.',
        )
        messages.success(request, 'Your reminder preferences have been saved.')
        return redirect('notification_preferences')
    return render(request, 'accounts/notification_preferences.html', {
        'form': form,
        'profile': profile,
    })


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
