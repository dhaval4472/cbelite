"""Safely backfill usernames for legacy agent accounts."""
from django.core.management.base import BaseCommand

from accounts.services import assign_missing_agent_usernames


class Command(BaseCommand):
    help = 'Assign deterministic unique usernames to legacy agent accounts.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report whether any legacy agent accounts need a username.',
        )

    def handle(self, *args, **options):
        if options['dry_run']:
            from django.db.models import Q

            from accounts.models import User

            count = User.objects.filter(role='agent').filter(
                Q(username__isnull=True) | Q(username=''),
            ).count()
            self.stdout.write(f'{count} legacy agent account(s) need a username.')
            return
        count = assign_missing_agent_usernames()
        self.stdout.write(self.style.SUCCESS(
            f'Assigned usernames to {count} legacy agent account(s).',
        ))
