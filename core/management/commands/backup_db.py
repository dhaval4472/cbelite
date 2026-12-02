"""Create a consistent SQLite backup using the supported online backup API."""
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Back up the SQLite database with sqlite3.Connection.backup (safe during writes).'

    def add_arguments(self, parser):
        parser.add_argument('--output', type=str, help='Destination .sqlite3 path.')
        parser.add_argument(
            '--overwrite', action='store_true', help='Replace the destination if it exists.'
        )

    def handle(self, *args, **options):
        source = Path(settings.DATABASES['default']['NAME'])
        if not source.exists():
            raise CommandError(f'Database does not exist: {source}')

        destination = Path(options['output']) if options['output'] else (
            Path(settings.BASE_DIR) / 'backups' / f'{source.stem}-backup.sqlite3'
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and not options['overwrite']:
            raise CommandError(f'{destination} exists. Pass --overwrite to replace it.')

        src = sqlite3.connect(f'file:{source}?mode=ro', uri=True)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        self.stdout.write(self.style.SUCCESS(f'Backup written to {destination}'))
