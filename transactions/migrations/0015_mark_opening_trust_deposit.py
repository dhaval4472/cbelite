"""Mark the opening trust deposit and create one where a file has none.

The amount and dates entered when a file was created are the opening trust
credit. Marking that row lets the Trust tab show the deposited value from
file creation separately from any trust received later, and lets the two
add up to the same Current Trust figure.

Files that still only hold the original single trust record get one opening
deposit row with exactly that amount and deposit date, so no credit is
counted twice and none is lost.
"""
from django.db import migrations


def mark_opening_deposits(apps, schema_editor):
    TransactionFile = apps.get_model('transactions', 'TransactionFile')
    TrustDeposit = apps.get_model('transactions', 'TrustDeposit')

    for deposit in TrustDeposit.objects.filter(legacy_imported=True):
        TrustDeposit.objects.filter(pk=deposit.pk).update(is_opening=True)

    for file in TransactionFile.objects.filter(trust_balance_cents__gt=0):
        if TrustDeposit.objects.filter(file=file).exists():
            continue
        TrustDeposit.objects.create(
            file=file,
            amount_cents=file.trust_balance_cents,
            date_received=file.date_cheque_received,
            date_deposited=file.date_cheque_deposited,
            deposited=bool(file.date_cheque_deposited),
            is_opening=True,
        )


class Migration(migrations.Migration):

    dependencies = [
        ('transactions', '0014_trustdeposit_is_opening'),
    ]

    operations = [
        migrations.RunPython(mark_opening_deposits, migrations.RunPython.noop),
    ]
