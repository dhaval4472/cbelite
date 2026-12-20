"""Explicitly assign the initial Broker designation to an existing active Administrator."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import User
from core.models import AuditLog


class Command(BaseCommand):
    help = (
        'Assign the Broker designation to an existing active Administrator. '
        'Run once when no active Broker exists; never creates users or changes passwords.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True, help='Existing active Administrator email.')

    def handle(self, *args, **options):
        email = (options.get('email') or '').strip().lower()
        if not email:
            raise CommandError('Enter the email of an existing active Administrator.')
        user = User.objects.filter(role='admin', email__iexact=email).first()
        if user is None:
            raise CommandError('No Administrator account exists with that email address.')
        if not user.is_active:
            raise CommandError('That Administrator account is disabled. Enable it before assigning Broker.')
        if user.designation == 'broker':
            self.stdout.write(self.style.SUCCESS(
                f'{user.get_full_name()} ({user.email}) is already an active Broker; no change made.'
            ))
            return
        active_broker = User.objects.filter(
            role='admin', is_active=True, designation='broker',
        ).exclude(pk=user.pk).first()
        if active_broker is not None:
            raise CommandError(
                'An active Broker already exists. Manage designations through Manage Administrators.'
            )
        with transaction.atomic():
            user.designation = 'broker'
            user.save(update_fields=['designation'])
            AuditLog.record(
                None, 'Broker designation assigned', 'User', user.pk,
                f'{user.get_full_name()} ({user.email}) assigned initial Broker designation. '
                'No password, login access, superuser flag or financial data was changed.',
            )
        self.stdout.write(self.style.SUCCESS(
            f'{user.get_full_name()} ({user.email}) is now designated Broker.'
        ))
