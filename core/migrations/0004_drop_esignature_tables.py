"""Drop the retired E-Signatures tables.

The feature and its app are removed. These tables may still exist on databases
created before the removal, so this migration drops them after the agreed
backup. Fresh databases never create them.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0003_broker_confirmed_defaults_and_finalized_label'),
    ]

    operations = [
        migrations.RunSQL(
            'DROP TABLE IF EXISTS esignatures_signaturefield;',
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            'DROP TABLE IF EXISTS esignatures_signingevent;',
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            'DROP TABLE IF EXISTS esignatures_signer;',
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            'DROP TABLE IF EXISTS esignatures_signingrequest;',
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            "DELETE FROM django_migrations WHERE app = 'esignatures';",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
