"""Read-only audit of historical trust records that need administrator review.

This command never modifies data. It flags legacy/incomplete rows, negative
running balances, duplicate receipt numbers, future-dated postings and other
items that should be reviewed before relying on historical reports.
"""
from collections import Counter

from django.core.management.base import BaseCommand
from django.utils import timezone

from transactions.models import (
    TrustBalancePayment, TrustDeposit, TrustPayout,
)
from transactions.services import trust_transactions
from transactions.models import TransactionFile


class Command(BaseCommand):
    help = 'Read-only audit of historical trust records for manual review.'

    def handle(self, *args, **options):
        today = timezone.localdate()
        issues = []
        receipts = Counter()
        for model, label in (
            (TrustDeposit, 'TrustDeposit'),
            (TrustBalancePayment, 'TrustBalancePayment'),
        ):
            for row in model.objects.select_related('file').all():
                if row.receipt_no is not None:
                    receipts[row.receipt_no] += 1
                if row.is_posted and not row.migrated and row.amount_cents and row.amount_cents > 0:
                    if not (row.payer or row.received_from):
                        issues.append(f'{label} #{row.pk} ({row.file.file_number}): missing payer')
                    if not row.reference:
                        issues.append(f'{label} #{row.pk} ({row.file.file_number}): missing reference')
                    if row.receipt_no is None:
                        issues.append(f'{label} #{row.pk} ({row.file.file_number}): missing receipt number')
                if row.date_deposited and row.date_deposited > today:
                    issues.append(f'{label} #{row.pk} ({row.file.file_number}): future-dated deposit')
        for row in TrustPayout.objects.select_related('file').all():
            if row.date_paid and row.date_paid > today:
                issues.append(
                    f'TrustPayout #{row.pk} ({row.file.file_number}): future-dated payout'
                )
        for number, count in receipts.items():
            if count > 1:
                issues.append(f'Duplicate receipt number {number} appears {count} times')
        for transaction_file in TransactionFile.objects.exclude(status='void'):
            running = 0
            for row in trust_transactions(transaction_file):
                running = row['balance_cents']
                if running < 0:
                    issues.append(
                        f'{transaction_file.file_number}: negative historical trust balance '
                        f'({running} cents) on {row["date"]}'
                    )
                    break
        if not issues:
            self.stdout.write(self.style.SUCCESS('Trust history audit: no flagged issues.'))
            return
        self.stdout.write(self.style.WARNING(
            f'Trust history audit found {len(issues)} item(s) requiring manual review:'
        ))
        for issue in issues:
            self.stdout.write(f'  - {issue}')
