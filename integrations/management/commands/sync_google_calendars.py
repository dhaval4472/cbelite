"""Scheduled Google Contacts / Calendar sync.

Run every 10–15 minutes from cron or systemd, for example:
    */15 * * * *  cd /srv/cbelite && .venv/bin/python manage.py sync_google_calendars

Google push notifications can replace polling later, but they need a public
HTTPS webhook and channel renewal; polling is the simpler pilot operation.
"""
from django.core.management.base import BaseCommand, CommandError

from integrations.models import CalendarConnection
from integrations.services import sync_connection


class Command(BaseCommand):
    help = 'Sync connected agents with Google Contacts and Google Calendar.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--connection-id', type=int,
            help='Sync one CalendarConnection primary key only.',
        )
        parser.add_argument(
            '--full', action='store_true',
            help='Ignore saved sync tokens and perform a full calendar sync.',
        )
        parser.add_argument(
            '--contacts-only', action='store_true',
            help='Sync contacts without calendar events.',
        )
        parser.add_argument(
            '--calendar-only', action='store_true',
            help='Sync calendar events without contacts.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='List the connections that would sync without calling Google.',
        )

    def handle(self, *args, **options):
        if options['contacts_only'] and options['calendar_only']:
            raise CommandError('Choose contacts-only or calendar-only, not both.')
        queryset = CalendarConnection.objects.select_related(
            'user', 'user__agent_profile',
        ).filter(
            status__in=['connected', 'error'],
            user__is_active=True,
            user__agent_profile__status='active',
        ).order_by('pk')
        if options.get('connection_id'):
            queryset = queryset.filter(pk=options['connection_id'])
        connections = list(queryset)

        if not connections:
            self.stdout.write('No connected Google accounts to sync.')
            return

        if options['dry_run']:
            for connection in connections:
                self.stdout.write(
                    f'[dry-run] {connection.user.email} · '
                    f'contacts={bool(connection.contacts_sync_token)} · '
                    f'calendar={bool(connection.calendar_sync_token)} · '
                    f'scopes={", ".join(connection.scope_list) or "none"}',
                )
            return

        failed = 0
        for connection in connections:
            results = sync_connection(
                connection,
                full_sync=options['full'],
                include_contacts=not options['calendar_only'],
                include_calendar=not options['contacts_only'],
            )
            label = connection.user.email
            if results['errors']:
                failed += 1
                self.stderr.write(f'{label}: ' + '; '.join(results['errors']))
                continue
            parts = []
            if results['contacts']:
                contacts = results['contacts']
                parts.append(
                    f"contacts {contacts['created']} new, "
                    f"{contacts['updated']} updated, {contacts['skipped']} skipped"
                )
            if results['calendar']:
                calendar = results['calendar']
                parts.append(
                    f"calendar {calendar['imported']} imported, "
                    f"{calendar['created']} created, {calendar['updated']} updated, "
                    f"{calendar['cancelled']} cancelled, "
                    f"{calendar['conflicts']} conflict(s)"
                )
            self.stdout.write(f'{label}: ' + ('; '.join(parts) or 'nothing to sync'))

        if failed:
            raise CommandError(f'{failed} Google connection(s) reported an error.')
        self.stdout.write(self.style.SUCCESS('Google sync finished.'))
