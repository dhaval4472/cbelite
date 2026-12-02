import os
import sqlite3
import tempfile

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings


class BackupAndRestoreTests(SimpleTestCase):
    """Verify SQLite's supported backup path and a restore into a temp DB."""

    def _make_source(self, directory):
        source = os.path.join(directory, 'source.sqlite3')
        connection = sqlite3.connect(source)
        connection.execute('CREATE TABLE pilot_row (id INTEGER PRIMARY KEY, label TEXT)')
        connection.execute("INSERT INTO pilot_row (label) VALUES ('fictional-demo')")
        connection.commit()
        connection.close()
        return source

    def _db_settings(self, source):
        return {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': source,
                'OPTIONS': {'timeout': 20, 'transaction_mode': 'IMMEDIATE'},
            }
        }

    def test_backup_command_writes_consistent_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_source(directory)
            backup = os.path.join(directory, 'backup.sqlite3')
            with override_settings(DATABASES=self._db_settings(source)):
                call_command('backup_db', output=backup)
            self.assertTrue(os.path.exists(backup))

            connection = sqlite3.connect(backup)
            rows = connection.execute('SELECT label FROM pilot_row').fetchall()
            connection.close()
            self.assertEqual(rows, [('fictional-demo',)])

    def test_restore_into_temporary_database(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_source(directory)
            backup = os.path.join(directory, 'backup.sqlite3')
            with override_settings(DATABASES=self._db_settings(source)):
                call_command('backup_db', output=backup)

            restored = os.path.join(directory, 'restored.sqlite3')
            backup_connection = sqlite3.connect(backup)
            restored_connection = sqlite3.connect(restored)
            try:
                backup_connection.backup(restored_connection)
            finally:
                restored_connection.close()
                backup_connection.close()

            connection = sqlite3.connect(restored)
            rows = connection.execute('SELECT label FROM pilot_row').fetchall()
            connection.close()
            self.assertEqual(rows, [('fictional-demo',)])
            self.assertGreater(os.path.getsize(restored), 0)

    def test_existing_backup_requires_explicit_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            source = self._make_source(directory)
            backup = os.path.join(directory, 'backup.sqlite3')
            open(backup, 'wb').close()
            with override_settings(DATABASES=self._db_settings(source)):
                with self.assertRaises(CommandError):
                    call_command('backup_db', output=backup)
                call_command('backup_db', output=backup, overwrite=True)
            self.assertGreater(os.path.getsize(backup), 0)
