"""Expire one-time account links and record the outcome in the audit log.

Run daily from cron, for example:
    20 2 * * *  cd /srv/cbelite && .venv/bin/python manage.py expire_account_links
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import AgentInvite, EmailChangeRequest
from core.models import AuditLog


class Command(BaseCommand):
    help = 'Mark expired agent invitations and email-change requests.'

    def handle(self, *args, **options):
        now = timezone.now()
        invites = 0
        for invite in AgentInvite.objects.filter(
            used_at__isnull=True, revoked_at__isnull=True,
            expired_at__isnull=True, expires_at__lte=now,
        ).select_related('user__agent_profile'):
            invite.mark_expired()
            profile = getattr(invite.user, 'agent_profile', None)
            AuditLog.record(
                None, 'Agent invite expired', 'AgentProfile',
                getattr(profile, 'pk', ''),
                f'Invitation for {invite.email} expired without being used.',
            )
            invites += 1

        changes = 0
        for change in EmailChangeRequest.objects.filter(
            verified_at__isnull=True, cancelled_at__isnull=True,
            expired_at__isnull=True, expires_at__lte=now,
        ).select_related('user__agent_profile'):
            change.mark_expired()
            profile = getattr(change.user, 'agent_profile', None)
            AuditLog.record(
                None, 'Agent email change expired', 'AgentProfile',
                getattr(profile, 'pk', ''),
                f'Verification for {change.new_email} expired; login email unchanged.',
            )
            changes += 1

        self.stdout.write(self.style.SUCCESS(
            f'Expired {invites} invitation(s) and {changes} email change request(s).',
        ))
