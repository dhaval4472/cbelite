from datetime import date as date_cls

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.db import transaction
from django.http import Http404
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from accounts import throttling
from accounts.emails import (
    send_email_change_notice, send_email_change_verification,
    send_email_verification, send_password_reset,
)
from accounts.forms import (
    OpenHouseSignatureForm,
    AdminAccountForm, AdminDetailsForm, AdminPasswordForm, AgentEmailForm,
    AgentLoginForm, ChangePasswordForm, ForgotPasswordForm, LoginForm,
    NewPasswordForm,
)
from accounts.mixins import AgentRequiredMixin
from accounts.models import AgentInvite, EmailChangeRequest, User, hash_token
from accounts.services import (
    agent_can_accept_invite, password_reset_allowed, record_password_reset_request,
    revoke_outstanding_email_changes, revoke_outstanding_invites,
)
from accounts.tokens import (
    decode_uid, email_verification_token, email_verification_token_valid,
    password_reset_token, password_reset_token_valid,
)
from agents.dashboard import agent_dashboard_metrics
from agents.forms import AgentIncomeGoalForm, NotificationPreferencesForm
from agents.models import ReminderAction
from crm.services import contact_reminder_box
from agents.reminders import (
    agent_action_items, home_followup_groups, month_event_counts, month_events,
    split_action_items,
)
from core.money import to_cents
from agents.services import ensure_cap_period, monthly_due_ledger
from billing.services import cap_summary
from core.mixins import AdminRequiredMixin, BrokerRequiredMixin
from core.models import AuditLog
from crm.models import CrmActivity, CrmContact, Lead
from transactions.services import files_for_user


def _login_candidate(role, identifier):
    queryset = User.objects.filter(role=role)
    if '@' in identifier:
        return queryset.filter(email__iexact=identifier).first()
    return queryset.filter(
        Q(username__iexact=identifier) | Q(email__iexact=identifier),
    ).first()


def _agent_login_destination(request):
    # Email alerts can only return to an assigned file, never an arbitrary URL.
    file_id = request.GET.get('conversation', '')
    if (file_id.isascii() and file_id.isdecimal() and len(file_id) <= 18
            and files_for_user(request.user).filter(pk=file_id).exists()):
        return redirect(reverse('agent_file_detail', args=[file_id]) + '?tab=details#review-conversation')
    return redirect('agent_home')


def _login_view(request, role, template_name):
    if request.user.is_authenticated and request.user.role == role:
        if role == 'agent' and request.GET.get('conversation'):
            return _agent_login_destination(request)
        return redirect('home')

    if role == 'agent':
        # Keep accepting a legacy email POST key while the UI uses username.
        data = request.POST.copy() if request.method == 'POST' else None
        if data is not None and not data.get('username') and data.get('email'):
            data['username'] = data['email']
        form = AgentLoginForm(data)
        identifier_field = 'username'
    else:
        form = LoginForm(request.POST or None)
        identifier_field = 'email'

    context = {
        'form': form,
        'role': role,
        'template_name': template_name,
    }

    if request.method == 'POST':
        identifier = (request.POST.get(identifier_field) or '').strip().lower()
        if role == 'agent' and not identifier:
            identifier = (request.POST.get('email') or '').strip().lower()
        if throttling.is_locked(identifier):
            form.add_error(None, 'Too many failed attempts. Please wait before trying again.')
        elif form.is_valid():
            identifier = form.cleaned_data[identifier_field]
            user = authenticate(
                request,
                username=identifier,
                password=form.cleaned_data['password'],
            )
            if user is None or user.role != role:
                throttling.record_failure(request, identifier)
                blocked_agent = False
                if role == 'agent':
                    candidate = _login_candidate('agent', identifier)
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
                    if blocked_agent
                    else (
                        'Invalid username or password for this sign-in page.'
                        if role == 'agent'
                        else 'Invalid email or password for this sign-in page.'
                    ),
                )
            else:
                throttling.clear_failures(identifier)
                login(request, user)
                messages.success(request, f'Welcome, {user.get_short_name()}.')
                return redirect('overview') if role == 'admin' else _agent_login_destination(request)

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
        return 'This invitation link was replaced or cancelled. Ask your administrator to set a new password.'
    if not invite.is_usable:
        if invite.mark_expired():
            AuditLog.record(
                None, 'Agent invite expired', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Expired invitation link opened for {invite.email}; no password was set.',
            )
        return 'This invitation link has expired. Ask your administrator to set a new password.'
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
        throttling.clear_failures(user.username or user.email or '')
        AuditLog.record(
            None, 'Agent invite used', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            'An initial password was set from a legacy invitation link; value not stored.',
        )
        messages.success(
            request,
            'Your password is set. Sign in with your username and new password.',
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
    """Request a reset link without revealing whether the account exists."""
    if request.user.is_authenticated and request.user.role == 'agent':
        return redirect('agent_home')

    data = request.POST.copy() if request.method == 'POST' else None
    if data is not None and not data.get('identifier') and data.get('email'):
        data['identifier'] = data['email']
    form = ForgotPasswordForm(data)
    submitted = False
    if request.method == 'POST' and form.is_valid():
        identifier = form.cleaned_data['identifier']
        ip_address = request.META.get('REMOTE_ADDR', '')
        if not password_reset_allowed(identifier, ip_address):
            form.add_error(
                None,
                'Too many password reset requests. Please wait before trying again.',
            )
        else:
            record_password_reset_request(identifier, ip_address)
            submitted = True
            user = User.objects.filter(role='agent').filter(
                Q(username__iexact=identifier) | Q(email__iexact=identifier),
            ).select_related('agent_profile').first()
            if user is not None and agent_can_accept_invite(user):
                if user.can_reset_password_by_email():
                    token = password_reset_token(user)
                    try:
                        send_password_reset(user, token, request)
                    except Exception:
                        AuditLog.record(
                            None, 'Agent password reset email failed', 'AgentProfile',
                            getattr(user.agent_profile, 'pk', ''),
                            'Reset email could not be sent; no token was stored.',
                        )
                    else:
                        AuditLog.record(
                            None, 'Agent password reset requested', 'AgentProfile',
                            getattr(user.agent_profile, 'pk', ''),
                            'Reset link sent to the account verified email; no password stored.',
                        )
                else:
                    AuditLog.record(
                        None, 'Agent password reset requires admin', 'AgentProfile',
                        getattr(user.agent_profile, 'pk', ''),
                        'Password reset requested without a verified email; admin fallback needed.',
                    )

    return render(request, 'accounts/password_reset_request.html', {
        'form': form, 'submitted': submitted,
    })


def _valid_reset_user(uidb64, token):
    user = _agent_from_uid(uidb64)
    if user is None or not password_reset_token_valid(user, token):
        return None
    if not agent_can_accept_invite(user) or not user.can_reset_password_by_email():
        return None
    return user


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
        throttling.clear_failures(user.username or user.email or '')
        AuditLog.record(
            None, 'Agent password reset completed', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            'A new password was set from a reset link; value not stored.',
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
            'title': 'Verify your new email address',
            'problem': 'This verification link is not valid.',
            'link_state': 'invalid',
        })
    profile = getattr(user, 'agent_profile', None)
    if profile is not None and profile.status == 'moved':
        change.cancel()
        AuditLog.record(
            None, 'Agent email change cancelled', 'AgentProfile', profile.pk,
            f'Verification for {change.new_email} refused because the account is closed; '
            'saved email unchanged.',
        )
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new email address',
            'problem': 'This agent account is closed, so the saved email cannot be changed.',
            'link_state': 'invalid',
        })
    if change.verified_at:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new email address',
            'problem': 'This email change has already been verified.',
            'link_state': 'invalid',
        })
    if change.cancelled_at:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new email address',
            'problem': 'This email change was cancelled. Ask your administrator to start again.',
            'link_state': 'invalid',
        })
    if not change.is_usable:
        if change.mark_expired():
            AuditLog.record(
                None, 'Agent email change expired', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Verification link for {change.new_email} expired; saved email unchanged.',
            )
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your new email address',
            'problem': 'This verification link has expired. Ask your administrator to resend it.',
            'link_state': 'invalid',
        })

    error = ''
    if request.method == 'POST':
        if (user.email or '') != (change.old_email or ''):
            change.cancel()
            error = 'The saved email has already changed. Ask your administrator to start again.'
        elif User.objects.filter(
            email__iexact=change.new_email,
        ).exclude(pk=user.pk).exists():
            change.cancel()
            AuditLog.record(
                None, 'Agent email change cancelled', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'{change.new_email} is used by another account; saved email unchanged.',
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
                    user.email_verified_at = timezone.now()
                    user.save(update_fields=['email', 'email_verified_at'])
            if not claimed:
                return render(request, 'accounts/account_link.html', {
                    'title': 'Verify your new email address',
                    'problem': 'This verification link has already been used.',
                    'link_state': 'invalid',
                })
            change.refresh_from_db()
            revoke_outstanding_email_changes(
                user, actor=None, reason='another request was verified',
            )
            revoke_outstanding_invites(user, actor=None, reason='email changed')
            AuditLog.record(
                None, 'Agent email changed', 'AgentProfile',
                getattr(getattr(user, 'agent_profile', None), 'pk', ''),
                f'Email changed from {change.old_email or "none"} to {change.new_email} after verification.',
            )
            try:
                send_email_change_notice(change, request)
            except Exception:
                pass
            messages.success(
                request,
                f'Your email address is now {change.new_email}. It is verified and can receive password reset links.',
            )
            return redirect('agent_login' if not request.user.is_authenticated else 'my_profile')

    return render(request, 'accounts/email_change_confirm.html', {
        'change': change,
        'agent_name': user.get_full_name(),
        'error': error,
    })


def _agent_account_context(request, email_form=None):
    profile = request.user.agent_profile
    connection = getattr(request.user, 'calendar_connection', None)
    return {
        'profile': profile,
        'email_form': email_form or AgentEmailForm(user=request.user),
        'google_connection': connection,
        'google_configured': bool(
            settings.GOOGLE_OAUTH_CLIENT_ID
            and settings.GOOGLE_OAUTH_CLIENT_SECRET
        ),
    }


def agent_account_settings(request):
    """Profile/settings area for the one-time email and optional Google link."""
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    return render(
        request, 'accounts/account_settings.html', _agent_account_context(request),
    )


@require_POST
def agent_email_add(request):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    user = request.user
    if user.email:
        messages.error(
            request,
            'An email is already saved on this account. Only an administrator can change it.',
        )
        return redirect('my_profile_account')
    form = AgentEmailForm(request.POST, user=user)
    if not form.is_valid():
        return render(
            request, 'accounts/account_settings.html',
            _agent_account_context(request, email_form=form),
        )
    user.email = form.cleaned_data['email']
    user.email_verified_at = None
    user.save(update_fields=['email', 'email_verified_at'])
    token = email_verification_token(user)
    try:
        send_email_verification(user, token, request)
    except Exception:
        AuditLog.record(
            request.user, 'Agent email verification email failed', 'AgentProfile',
            user.agent_profile.pk,
            'Verification email could not be sent; no token was stored.',
        )
        messages.warning(
            request,
            'Your email was saved, but the verification email could not be sent. '
            'Use Resend verification or ask your administrator.',
        )
    else:
        AuditLog.record(
            request.user, 'Agent email added', 'AgentProfile', user.agent_profile.pk,
            'Agent added a contact email; verification link sent, no token stored.',
        )
        messages.success(
            request,
            f'A verification link was sent to {user.email}. The address is not used for '
            'password reset until it is verified.',
        )
    return redirect('my_profile_account')


@require_POST
def agent_email_resend(request):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    user = request.user
    if not user.email:
        messages.error(request, 'Add an email address before requesting verification.')
        return redirect('my_profile_account')
    if user.email_verified:
        messages.info(request, 'That email address is already verified.')
        return redirect('my_profile_account')
    token = email_verification_token(user)
    try:
        send_email_verification(user, token, request)
    except Exception:
        AuditLog.record(
            request.user, 'Agent email verification email failed', 'AgentProfile',
            user.agent_profile.pk,
            'Verification email could not be resent; no token was stored.',
        )
        messages.error(request, 'The verification email could not be sent. Try again later.')
    else:
        AuditLog.record(
            request.user, 'Agent email verification resent', 'AgentProfile',
            user.agent_profile.pk,
            'Verification email resent; no token was stored.',
        )
        messages.success(request, f'A new verification link was sent to {user.email}.')
    return redirect('my_profile_account')


def agent_email_verify(request, uidb64, token):
    """Open the one-time link, then POST to mark the address verified."""
    user = _agent_from_uid(uidb64)
    if user is None or not user.email or user.email_verified:
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your email address',
            'problem': (
                'This verification link is not valid, or the address is already verified.'
            ),
            'link_state': 'invalid',
        })
    if not email_verification_token_valid(user, token):
        return render(request, 'accounts/account_link.html', {
            'title': 'Verify your email address',
            'problem': 'This verification link is invalid or has expired. Request a new one from your profile.',
            'link_state': 'invalid',
        })
    if request.method == 'POST':
        if not email_verification_token_valid(user, token):
            return render(request, 'accounts/account_link.html', {
                'title': 'Verify your email address',
                'problem': 'This verification link is no longer valid. Request a new one.',
                'link_state': 'invalid',
            })
        user.email_verified_at = timezone.now()
        user.save(update_fields=['email_verified_at'])
        AuditLog.record(
            None, 'Agent email verified', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            'Agent verified the saved email address; no token was stored.',
        )
        messages.success(
            request,
            'Your email address is verified and can now receive password reset links.',
        )
        return redirect('my_profile_account' if request.user.is_authenticated else 'agent_login')
    return render(request, 'accounts/email_verify.html', {
        'email': user.email,
        'agent_name': user.get_full_name(),
    })


@require_POST
def dismiss_agent_onboarding(request):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    profile = request.user.agent_profile
    profile.onboarding_dismissed_at = timezone.now()
    profile.save(update_fields=['onboarding_dismissed_at', 'updated_at'])
    messages.info(
        request,
        'Setup skipped. You can add your email or connect Google any time from My Profile → Account setup.',
    )
    return redirect('agent_home')


def _touch_completed_activity(activity):
    if (
        activity.crm_contact_id and activity.completed_on
        and activity.kind in {'call', 'email', 'meeting'}
    ):
        contact = activity.crm_contact
        if contact.last_contacted_at is None or contact.last_contacted_at < activity.completed_on:
            contact.last_contacted_at = activity.completed_on
            contact.save(update_fields=['last_contacted_at', 'updated_at'])


@require_POST
def agent_reminder_action(request):
    """Complete or postpone one Today's Actions item after re-checking ownership."""
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    profile = request.user.agent_profile
    today = timezone.localdate()
    item_key = (request.POST.get('item_key') or '').strip()
    action = request.POST.get('action')
    items = agent_action_items(profile, today=today, horizon_days=365)
    item = next((entry for entry in items if entry['key'] == item_key), None)
    if item is None:
        messages.error(request, 'That reminder is no longer available. Refresh the page.')
        return redirect('agent_home')
    if action not in {'complete', 'postpone'}:
        messages.error(request, 'Unknown reminder action.')
        return redirect('agent_home')

    postpone_date = None
    if action == 'postpone':
        raw_date = (request.POST.get('postpone_date') or '').strip()
        try:
            postpone_date = date_cls.fromisoformat(raw_date)
        except (TypeError, ValueError):
            messages.error(request, 'Choose a valid date to postpone this reminder.')
            return redirect('agent_home')
        if postpone_date < today:
            messages.error(request, 'Choose today or a future date.')
            return redirect('agent_home')

    source_type = item['source_type']
    source_id = item['source_id']
    with transaction.atomic():
        if source_type == 'activity':
            activity = CrmActivity.objects.filter(
                pk=source_id, agent=profile,
            ).select_related('crm_contact', 'lead__crm_contact').first()
            if activity is None:
                messages.error(request, 'That activity is no longer available.')
                return redirect('agent_home')
            if activity.is_read_only_history:
                messages.error(
                    request,
                    'This activity belongs to the read-only history of a voided '
                    'or deleted Contact and cannot be changed.',
                )
                return redirect('agent_home')
            if action == 'complete':
                activity.completed_on = today
                activity.save(update_fields=['completed_on', 'updated_at'])
                _touch_completed_activity(activity)
            else:
                activity.due_date = postpone_date
                activity.save(update_fields=['due_date', 'updated_at'])
        elif source_type == 'crm_contact' and item['kind'] == 'contact_followup':
            contact = CrmContact.objects.filter(pk=source_id, agent=profile).first()
            if contact is None:
                messages.error(request, 'That contact is no longer available.')
                return redirect('agent_home')
            if action == 'complete':
                contact.last_contacted_at = today
                contact.next_follow_up_date = None
            else:
                contact.next_follow_up_date = postpone_date
            contact.save()
        elif source_type == 'crm_contact_inactivity':
            contact = CrmContact.objects.filter(pk=source_id, agent=profile).first()
            if contact is None:
                messages.error(request, 'That contact is no longer available.')
                return redirect('agent_home')
            if action == 'complete':
                contact.last_contacted_at = today
                contact.save(update_fields=['last_contacted_at', 'updated_at'])
            else:
                ReminderAction.objects.update_or_create(
                    user=request.user, item_key=item_key,
                    defaults={
                        'status': 'postponed',
                        'postponed_until': postpone_date,
                        'completed_at': None,
                    },
                )
        elif source_type == 'lead':

            lead = Lead.objects.filter(pk=source_id, agent=profile).first()
            if lead is None:
                messages.error(request, 'That lead is no longer available.')
                return redirect('agent_home')
            if action == 'complete':
                lead.next_action_date = None
            else:
                lead.next_action_date = postpone_date
            lead.save(update_fields=['next_action_date', 'updated_at'])
        else:
            ReminderAction.objects.update_or_create(
                user=request.user, item_key=item_key,
                defaults={
                    'status': 'done' if action == 'complete' else 'postponed',
                    'postponed_until': postpone_date if action == 'postpone' else None,
                    'completed_at': timezone.now() if action == 'complete' else None,
                },
            )
    AuditLog.record(
        request.user,
        'Reminder completed' if action == 'complete' else 'Reminder postponed',
        'ReminderAction', item_key,
        f'{item["kind_label"]} reminder {"completed" if action == "complete" else "postponed"}; '
        'private details were not recorded.',
    )
    messages.success(
        request,
        'Reminder completed.' if action == 'complete' else 'Reminder postponed.',
    )
    return redirect('agent_home')


@require_POST
def agent_income_goal(request):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    profile = request.user.agent_profile
    form = AgentIncomeGoalForm(request.POST, profile=profile)
    if form.is_valid():
        profile.yearly_income_goal_cents = to_cents(
            form.cleaned_data.get('yearly_income_goal') or 0,
        )
        profile.save(update_fields=['yearly_income_goal_cents', 'updated_at'])
        AuditLog.record(
            request.user, 'Income goal updated', 'AgentProfile', profile.pk,
            'Agent updated their own yearly income goal; amount not recorded in audit.',
        )
        messages.success(request, 'Your yearly income goal was saved.')
    else:
        messages.error(request, 'The income goal could not be saved. Check the amount.')
    return redirect('agent_home')


def _agent_dashboard_request_params(request):
    selected_range = (
        request.GET.get('range')
        or request.GET.get('period')
        or 'month'
    )
    if selected_range not in {'week', 'month', 'year'}:
        selected_range = 'month'
    selected_metric = (request.GET.get('metric') or 'sales_volume').strip()
    compare_requested = (request.GET.get('compare') or '').lower() in {
        '1', 'true', 'on', 'yes',
    }
    return selected_range, selected_metric, compare_requested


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
        context['show_setup_prompt'] = profile.onboarding_dismissed_at is None
        context['google_connection'] = getattr(
            self.request.user, 'calendar_connection', None,
        )
        context['google_configured'] = bool(
            settings.GOOGLE_OAUTH_CLIENT_ID
            and settings.GOOGLE_OAUTH_CLIENT_SECRET
        )
        today = timezone.localdate()
        action_items = agent_action_items(profile, today=today, horizon_days=60)
        context['action_groups'] = split_action_items(action_items, today)
        context['today_action_count'] = (
            len(context['action_groups']['overdue'])
            + len(context['action_groups']['today'])
        )
        followups = home_followup_groups(
            profile, action_items, today=today, horizon_days=60,
        )
        context['client_followups'] = followups['client']
        context['file_followups'] = followups['file']
        due_followups = [
            item for item in followups['client'] + followups['file']
            if item['due_date'] <= today
        ]
        context['followup_due_count'] = len(due_followups)
        context['client_due_count'] = sum(item['due_date'] <= today for item in followups['client'])
        context['file_due_count'] = len(due_followups) - context['client_due_count']
        if due_followups:
            context['toast_notifications'] = [{
                'kind': 'warning',
                'message': (
                    f'{len(due_followups)} client or file follow-up'
                    f'{"s" if len(due_followups) != 1 else ""} need attention today.'
                ),
                'url': '#followups',
                'label': 'View follow-ups',
            }]
        selected_range, selected_metric, compare_requested = (
            _agent_dashboard_request_params(self.request)
        )
        context['dashboard'] = agent_dashboard_metrics(
            profile, today=today, period=selected_range,
            metric=selected_metric, compare=compare_requested,
        )
        context['goal_form'] = AgentIncomeGoalForm(profile=profile)
        context['reminder_box'] = contact_reminder_box(profile, today=today)
        context['contact_lifecycle_counts'] = {
            'lead': CrmContact.objects.filter(agent=profile, classification='lead').count(),
            'database': CrmContact.objects.filter(agent=profile, classification='database').count(),
        }
        return context


class AgentPerformanceView(AgentRequiredMixin, TemplateView):
    """Authenticated partial response for asynchronous performance graph updates."""

    template_name = 'accounts/partials/performance_graph.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.agent_profile
        selected_range, selected_metric, compare_requested = (
            _agent_dashboard_request_params(self.request)
        )
        context['dashboard'] = agent_dashboard_metrics(
            profile, today=timezone.localdate(), period=selected_range,
            metric=selected_metric, compare=compare_requested,
        )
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

    def post(self, request):
        form = OpenHouseSignatureForm(request.POST)
        if 'signature' not in request.POST:
            return redirect('my_profile')
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(signature_form=form))
        profile = request.user.agent_profile
        profile.open_house_signature = form.cleaned_data['signature']
        profile.save(update_fields=['open_house_signature'])
        AuditLog.record(request.user, 'Open house signature changed', 'AgentProfile', profile.pk,
                        'Updated open house email signature.')
        messages.success(request, 'Open house email signature saved.')
        return redirect('my_profile')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.agent_profile
        context.setdefault('signature_form', OpenHouseSignatureForm(initial={
            'signature': profile.open_house_signature,
        }))
        context['profile'] = profile
        context['google_connection'] = getattr(
            self.request.user, 'calendar_connection', None,
        )
        ensure_cap_period(profile)
        context['cap'] = cap_summary(profile)
        context['due_ledger'] = monthly_due_ledger(profile)
        profile_tab = self.request.GET.get('tab', 'profile')
        if profile_tab not in {'profile', 'monthly-dues'}:
            profile_tab = 'profile'
        context['profile_tab'] = profile_tab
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

    throttle_key = request.user.username or request.user.email or str(request.user.pk)
    if throttling.is_locked(throttle_key):
        return render(request, 'accounts/password_change.html', {
            'form': ChangePasswordForm(user=request.user),
            'lockout_error': 'Too many failed attempts. Please wait before trying again.',
        })

    form = ChangePasswordForm(request.POST, user=request.user)
    if not form.is_valid():
        # Only a wrong current password counts towards the lockout; a mismatch
        # or a weak new password must not lock the agent out.
        if 'current_password' in form.errors:
            throttling.record_failure(request, throttle_key)
        return render(request, 'accounts/password_change.html', {'form': form})

    request.user.set_password(form.cleaned_data['new_password1'])
    request.user.save(update_fields=['password'])
    update_session_auth_hash(request, request.user)
    throttling.clear_failures(
        request.user.username or request.user.email or '',
    )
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


@require_POST
def agent_payout_notification_dismiss(request, pk):
    """Persistently dismiss one of the signed-in agent's payout notifications."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    from transactions.models import AgentPayoutNotification
    profile = request.user.agent_profile
    notification = get_object_or_404(
        AgentPayoutNotification, pk=pk, agent=profile,
    )
    if notification.dismissed_at is None:
        now = timezone.now()
        notification.dismissed_at = now
        if notification.read_at is None:
            notification.read_at = now
        notification.save(update_fields=['dismissed_at', 'read_at'])
    return redirect('agent_home')


def agent_payout_notification_open(request, pk):
    """Mark the agent's payout notification read and open the authorized file."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login')
    from transactions.models import AgentPayoutNotification
    profile = request.user.agent_profile
    notification = get_object_or_404(
        AgentPayoutNotification.objects.select_related('payout', 'file'),
        pk=pk, agent=profile,
    )
    file_id = notification.file_id_for_link
    if file_id is None or not files_for_user(request.user).filter(pk=file_id).exists():
        raise Http404('File not available.')
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=['read_at'])
    return redirect('agent_file_detail', pk=file_id)


def _admin_login_redirect(request):
    """Return a redirect unless the user is an active authorized Broker."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('admin_login')
    from company.permissions import can_manage_administrators
    if not can_manage_administrators(request.user):
        messages.error(
            request,
            'Broker access is required to manage administrator accounts.',
        )
        return redirect('overview')
    return None


def _other_active_broker_exists(user):
    return User.objects.filter(
        role='admin', is_active=True, designation='broker',
    ).exclude(pk=user.pk).exists()


class AdminAccountListView(BrokerRequiredMixin, ListView):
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
                designation=form.cleaned_data.get('designation') or 'administrator',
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

    original_designation = admin.designation
    form = AdminDetailsForm(request.POST or None, instance=admin)
    if request.method == 'POST' and form.is_valid():
        requested_designation = (
            form.cleaned_data.get('designation')
            or original_designation or 'administrator'
        )
        if (
            admin.is_active and original_designation == 'broker'
            and requested_designation != 'broker'
            and not _other_active_broker_exists(admin)
        ):
            form.add_error(
                'designation',
                'The last active Broker cannot be demoted. Assign another active Broker first.',
            )
            admin.designation = original_designation
        else:
            saved = form.save(commit=False)
            saved.designation = requested_designation
            saved.save()
            AuditLog.record(
                request.user, 'Admin account updated', 'User', saved.pk,
                f'{saved.get_full_name()} ({saved.email}) — {saved.designation_label}',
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
            if target.is_active and target.designation == 'broker' and not _other_active_broker_exists(target):
                messages.error(request, 'The last active Broker cannot be disabled.')
                return redirect('admin_edit', pk=target.pk)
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
