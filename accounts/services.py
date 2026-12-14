"""Authentication-adjacent services: invites, email changes and reset limits."""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from django.db.models import Q

from accounts.models import (
    AgentInvite, EmailChangeRequest, LoginAttempt, PasswordResetRequest, User,
    hash_token,
)
from accounts.username_utils import derive_username
from core.models import AuditLog


def agent_can_accept_invite(user) -> bool:
    """Only an enabled, Active agent account may set an initial password."""
    if user is None or user.role != 'agent' or not user.is_active:
        return False
    profile = getattr(user, 'agent_profile', None)
    return bool(profile and profile.can_access_account)


def revoke_outstanding_invites(user, actor=None, reason=''):
    """Revoke every live invite for an account and audit the change."""
    pending = AgentInvite.objects.filter(
        user=user, used_at__isnull=True, revoked_at__isnull=True,
        expired_at__isnull=True,
    )
    count = 0
    for invite in pending:
        invite.revoke()
        count += 1
    if count:
        AuditLog.record(
            actor, 'Agent invite revoked', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            f'{count} outstanding invitation link(s) revoked'
            + (f' — {reason}' if reason else '') + '.',
        )
    return count


def revoke_outstanding_email_changes(user, actor=None, reason=''):
    pending = EmailChangeRequest.objects.filter(
        user=user, verified_at__isnull=True, cancelled_at__isnull=True,
        expired_at__isnull=True,
    )
    count = 0
    for request in pending:
        request.cancel()
        count += 1
    if count:
        AuditLog.record(
            actor, 'Agent email change cancelled', 'AgentProfile',
            getattr(getattr(user, 'agent_profile', None), 'pk', ''),
            f'{count} pending email change request(s) cancelled'
            + (f' — {reason}' if reason else '') + '.',
        )
    return count


def assign_missing_agent_usernames():
    """Backfill deterministic usernames for legacy email-only agent accounts.

    This is the same strategy used by the data migration and remains available
    as a safe idempotent command/operations check. Existing agent emails are
    treated as administrator-verified so password reset keeps working.
    """
    used = {
        value.lower() for value in User.objects.exclude(
            username__isnull=True,
        ).exclude(username='').values_list('username', flat=True)
    }
    updated = 0
    queryset = User.objects.filter(role='agent').filter(
        Q(username__isnull=True) | Q(username=''),
    ).order_by('pk')
    for user in queryset:
        user.username = derive_username(user.email, user.pk, used)
        fields = ['username']
        if user.email and user.email_verified_at is None:
            user.email_verified_at = timezone.now()
            fields.append('email_verified_at')
        user.save(update_fields=fields)
        updated += 1
    return updated


def password_reset_allowed(email: str, ip_address: str = '') -> bool:
    """Simple database-backed rate limit for reset requests."""
    cutoff = timezone.now() - timedelta(
        minutes=settings.PASSWORD_RESET_REQUEST_WINDOW_MINUTES,
    )
    digest = hash_token(email.strip().lower())
    by_email = PasswordResetRequest.objects.filter(
        email_hash=digest, created_at__gte=cutoff,
    ).count()
    by_ip = 0
    if ip_address:
        by_ip = PasswordResetRequest.objects.filter(
            ip_address=ip_address[:64], created_at__gte=cutoff,
        ).count()
    return (
        by_email < settings.PASSWORD_RESET_REQUEST_LIMIT
        and by_ip < settings.PASSWORD_RESET_REQUEST_LIMIT * 4
    )


def record_password_reset_request(email: str, ip_address: str = ''):
    PasswordResetRequest.objects.create(
        email_hash=hash_token(email.strip().lower()),
        ip_address=(ip_address or '')[:64],
    )
    cutoff = timezone.now() - timedelta(days=2)
    PasswordResetRequest.prune(cutoff)
    LoginAttempt.prune(cutoff)
