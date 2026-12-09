"""Import the original single trust record into the new multi-entry table.

The original TransactionFile fields are deliberately kept: they are the
preserved source record and are still displayed for review. A deposit is only
imported as deposited when the stored data actually supports it (positive
amount plus a deposit date); otherwise the cheque stays undeposited.
"""
from django.db import migrations


def import_legacy_trust(apps, schema_editor):
    TransactionFile = apps.get_model('transactions', 'TransactionFile')
    TrustDeposit = apps.get_model('transactions', 'TrustDeposit')

    for transaction_file in TransactionFile.objects.all().iterator():
        amount_cents = transaction_file.trust_balance_cents
        if amount_cents is None:
            amount_cents = transaction_file.cheque_amount_cents
        if (
            amount_cents is None
            and transaction_file.date_cheque_received is None
            and transaction_file.date_cheque_deposited is None
        ):
            continue
        TrustDeposit.objects.create(
            file_id=transaction_file.pk,
            amount_cents=amount_cents,
            date_received=transaction_file.date_cheque_received,
            date_deposited=transaction_file.date_cheque_deposited,
            deposited=bool(
                amount_cents and amount_cents > 0
                and transaction_file.date_cheque_deposited
            ),
            notes='Imported from the original trust deposit record. Review before relying on it.',
            legacy_imported=True,
        )


def remove_imported_trust(apps, schema_editor):
    TrustDeposit = apps.get_model('transactions', 'TrustDeposit')
    TrustDeposit.objects.filter(legacy_imported=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('transactions', '0010_outsidebrokeragepayment_trustbalancepayment_and_more'),
    ]

    operations = [
        migrations.RunPython(import_legacy_trust, remove_imported_trust),
    ]
