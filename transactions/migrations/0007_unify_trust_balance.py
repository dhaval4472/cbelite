from django.db import migrations
from django.db.models import F


def copy_cheque_amount_to_trust_balance(apps, schema_editor):
    TransactionFile = apps.get_model('transactions', 'TransactionFile')
    TransactionFile.objects.filter(
        trust_balance_cents__isnull=True,
        cheque_amount_cents__isnull=False,
    ).update(trust_balance_cents=F('cheque_amount_cents'))


class Migration(migrations.Migration):

    dependencies = [
        ('transactions', '0006_broker_confirmed_defaults_and_finalized_label'),
    ]

    operations = [
        migrations.RunPython(
            copy_cheque_amount_to_trust_balance,
            migrations.RunPython.noop,
        ),
    ]
