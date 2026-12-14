"""Optional Google Workspace directory sync for agent profiles.

This requires a service account with domain-wide delegation and a Workspace
administrator email. Without those credentials, per-user Google Contacts OAuth
still works and this command reports that Workspace access is not configured.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from integrations import google_api
from integrations.models import CalendarConnection
from integrations.services import sync_workspace_directory


class Command(BaseCommand):
    help = 'Fill blank agent profiles from the Google Workspace directory.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--connection-id', type=int,
            help='Use this CalendarConnection only to record the sync timestamp.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report whether Workspace credentials are configured.',
        )

    def handle(self, *args, **options):
        connection = CalendarConnection.objects.select_related('user').order_by('pk').first()
        if options.get('connection_id'):
            connection = CalendarConnection.objects.filter(
                pk=options['connection_id'],
            ).first()
            if connection is None:
                raise CommandError('That Google connection could not be found.')
        if connection is None:
            raise CommandError('Create a Google connection before running this command.')
        if options['dry_run']:
            if not (
                settings.GOOGLE_WORKSPACE_SERVICE_ACCOUNT_FILE
                and settings.GOOGLE_WORKSPACE_ADMIN_EMAIL
            ):
                self.stdout.write('Workspace directory sync is not configured.')
            else:
                self.stdout.write('Workspace directory credentials are configured.')
            return
        try:
            counts = sync_workspace_directory(connection)
        except google_api.GoogleNotConfigured as error:
            raise CommandError(str(error)) from error
        self.stdout.write(self.style.SUCCESS(
            f"Directory users: {counts['users']} read, "
            f"{counts['updated']} profile(s) updated, {counts['skipped']} skipped.",
        ))
