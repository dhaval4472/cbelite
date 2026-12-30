"""Run at Winnipeg midnight and catch up after downtime."""
from django.core.management.base import BaseCommand

from transactions.services import due_listings, expire_listing


class Command(BaseCommand):
    help = 'Automatically void eligible Seller and Dual drafts on their listing expiry date.'

    def handle(self, *args, **options):
        # Read the candidate IDs before writing. Each file is rechecked atomically.
        candidates = list(due_listings().order_by().values_list('pk', flat=True))
        expired = sum(expire_listing(pk) for pk in candidates)
        self.stdout.write(f'Listings voided: {expired}. Skipped: {len(candidates) - expired}.')
