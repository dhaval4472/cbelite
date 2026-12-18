"""Seed approved Manitoba business holiday dates for deadline calculations.

Source for 2026-2027: Manitoba Employment Standards, "General Holidays"
(https://www.gov.mb.ca/labour/standards/doc,gen-holidays-after-april-30-07,factsheet.html).
2028 dates are calculated candidates only and are stored as unconfirmed so they
do not affect financial deadlines until an administrator confirms them.

Existing administrator-maintained holiday rows are never overwritten and
re-running the command is idempotent.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import AuditLog
from transactions.models import BusinessHoliday

OFFICIAL_SOURCE = (
    'Manitoba Employment Standards — General Holidays '
    '(gov.mb.ca/labour/standards/doc,gen-holidays-after-april-30-07,factsheet.html)'
)
UNCONFIRMED_SOURCE = (
    'Calculated candidate — verify against Manitoba government before confirming'
)

# (actual holiday date, name, observed closure date, confirmed)
HOLIDAY_DATA = {
    2026: [
        (date(2026, 1, 1), "New Year's Day", None, True),
        (date(2026, 2, 16), 'Louis Riel Day', None, True),
        (date(2026, 4, 3), 'Good Friday', None, True),
        (date(2026, 5, 18), 'Victoria Day', None, True),
        (date(2026, 7, 1), 'Canada Day', None, True),
        (date(2026, 9, 7), 'Labour Day', None, True),
        (date(2026, 9, 30), 'Orange Shirt Day (National Day for Truth and Reconciliation)', None, True),
        (date(2026, 10, 12), 'Thanksgiving Day', None, True),
        (date(2026, 12, 25), 'Christmas Day', None, True),
    ],
    2027: [
        (date(2027, 1, 1), "New Year's Day", None, True),
        (date(2027, 2, 15), 'Louis Riel Day', None, True),
        (date(2027, 3, 26), 'Good Friday', None, True),
        (date(2027, 5, 24), 'Victoria Day', None, True),
        (date(2027, 7, 1), 'Canada Day', None, True),
        (date(2027, 9, 6), 'Labour Day', None, True),
        (date(2027, 9, 30), 'Orange Shirt Day (National Day for Truth and Reconciliation)', None, True),
        (date(2027, 10, 11), 'Thanksgiving Day', None, True),
        # Actual general holiday is Saturday Dec 25; first normal workday
        # following under Manitoba Employment Standards is Monday Dec 27.
        (date(2027, 12, 25), 'Christmas Day', date(2027, 12, 27), True),
    ],
    2028: [
        (date(2028, 1, 1), "New Year's Day", date(2028, 1, 3), False),
        (date(2028, 2, 21), 'Louis Riel Day', None, False),
        (date(2028, 4, 14), 'Good Friday', None, False),
        (date(2028, 5, 22), 'Victoria Day', None, False),
        (date(2028, 7, 1), 'Canada Day', date(2028, 7, 3), False),
        (date(2028, 9, 4), 'Labour Day', None, False),
        (date(2028, 9, 30), 'Orange Shirt Day (National Day for Truth and Reconciliation)', date(2028, 10, 2), False),
        (date(2028, 10, 9), 'Thanksgiving Day', None, False),
        (date(2028, 12, 25), 'Christmas Day', None, False),
    ],
}


class Command(BaseCommand):
    help = (
        'Idempotently seed verified Manitoba business holidays for a year. '
        'Manual administrator records are preserved; unverified dates are unconfirmed.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--year', type=int, default=None,
            help='Calendar year to seed (2026, 2027 or 2028). Defaults to current year.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Preview changes without writing holiday records.',
        )

    def handle(self, *args, **options):
        year = options.get('year') or timezone.localdate().year
        dry_run = bool(options.get('dry_run'))
        if year not in HOLIDAY_DATA:
            raise CommandError(
                f'No verified holiday dataset is bundled for {year}. '
                f'Available years: {", ".join(str(y) for y in sorted(HOLIDAY_DATA))}.'
            )
        created = 0
        skipped = 0
        for holiday_date, name, observed_date, confirmed in HOLIDAY_DATA[year]:
            existing = BusinessHoliday.objects.filter(date=holiday_date).first()
            if existing is not None:
                skipped += 1
                self.stdout.write(
                    f'Preserved existing holiday {holiday_date:%Y-%m-%d} '
                    f'{existing.name or name} (confirmed={existing.confirmed}).'
                )
                continue
            source = OFFICIAL_SOURCE if confirmed else UNCONFIRMED_SOURCE
            label = 'CONFIRMED' if confirmed else 'UNCONFIRMED — needs administrator review'
            if dry_run:
                self.stdout.write(
                    f'[dry-run] Would add {holiday_date:%Y-%m-%d} {name} '
                    f'({label}) source: {source}'
                )
                continue
            BusinessHoliday.objects.create(
                date=holiday_date,
                name=name,
                observed_date=observed_date,
                confirmed=confirmed,
                source=source,
            )
            AuditLog.record(
                None, 'Trust business holiday seeded', 'BusinessHoliday', '',
                f'{holiday_date:%Y-%m-%d} {name} ({label}).',
            )
            created += 1
            self.stdout.write(f'Added {holiday_date:%Y-%m-%d} {name} ({label}).')
        mode = 'Dry run complete' if dry_run else 'Seeding complete'
        self.stdout.write(self.style.SUCCESS(
            f'{mode} for {year}: {created} created, {skipped} existing preserved.'
        ))
        if year == 2028 and not dry_run:
            self.stdout.write(self.style.WARNING(
                '2028 dates were added as UNCONFIRMED candidates. Review against '
                'the Manitoba government calendar and confirm them in the Trust '
                'compliance holiday calendar before they affect deadlines.'
            ))
