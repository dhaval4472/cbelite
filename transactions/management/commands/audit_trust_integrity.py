"""Strictly read-only trust financial integrity diagnostic.

This command inspects existing trust records and reports findings for
administrative review. It never creates profiles, allocations, entries,
approvals, unlocks, audit rows or any other database writes.
"""
from datetime import date, timedelta
from calendar import monthrange

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from contacts.models import FileContact
from transactions.models import (
    QuickBooksReconciliation, TransactionFile, TrustBalancePayment,
    TrustDeposit, TrustFileProfile, TrustPayout, TrustPeriodLock,
)
from transactions.services import (
    WORKFLOW_BUYER_RESALE, transaction_workflow, trust_transactions,
)
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, adjustments_journal,
    balance_payment_reversed_as_of, buyer_deposit_transfer_figures,
    cleared_available_cents, deposit_reversed_as_of, financial_shortfall_state,
    journal_reconciliation, payout_reversed_as_of,
)


def _parse_date(value, label):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise CommandError(f'Enter {label} as YYYY-MM-DD.') from exc


def _user_label(user):
    if user is None:
        return ''
    return (user.get_full_name() or user.username or '').strip()


def _contact_variants(link):
    names = set()
    contact = getattr(link, 'contact', None)
    if contact is not None:
        for value in (
            contact.company, contact.display_name,
            f'{contact.first_name} {contact.last_name}'.strip(),
            contact.first_name, contact.last_name,
        ):
            if value and value.strip():
                names.add(value.strip().casefold())
    for value in (
        link.snapshot_company, link.snapshot_display_name,
        f'{link.snapshot_first_name} {link.snapshot_last_name}'.strip(),
    ):
        if value and value.strip():
            names.add(value.strip().casefold())
    names.discard('')
    return names


def _money(cents):
    value = (cents or 0) / 100
    if value < 0:
        return f'-${abs(value):,.2f}'
    return f'${value:,.2f}'


class Command(BaseCommand):
    help = (
        'Read-only financial integrity audit of trust refunds, periods, '
        'cleared funds, journals, reversals and builder-lawyer links.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--file', dest='file',
            help='Limit to one transaction file by database ID or file number.',
        )
        parser.add_argument(
            '--as-of', dest='as_of',
            help='Audit snapshot date (YYYY-MM-DD); defaults to the local date.',
        )
        parser.add_argument(
            '--from-date', dest='from_date',
            help='Optional first effective date for report/audit checks.',
        )
        parser.add_argument(
            '--to-date', dest='to_date',
            help='Optional last effective date for report/audit checks.',
        )

    def handle(self, *args, **options):
        as_of = _parse_date(options.get('as_of'), '--as-of') or timezone.localdate()
        from_date = _parse_date(options.get('from_date'), '--from-date')
        to_date = _parse_date(options.get('to_date'), '--to-date')
        if from_date and to_date and from_date > to_date:
            raise CommandError('--from-date cannot be after --to-date.')
        effective_to = min(
            [value for value in (as_of, to_date) if value is not None],
        )
        if from_date and from_date > effective_to:
            raise CommandError('--from-date cannot be after the audit snapshot date.')

        file_filter = (options.get('file') or '').strip()
        all_files = TransactionFile.objects.select_related('trust_profile').order_by(
            'file_number', 'pk',
        )
        if file_filter:
            selected = None
            matches = list(all_files.filter(file_number__iexact=file_filter)[:2])
            if len(matches) > 1:
                raise CommandError(
                    'More than one transaction file matches that file number; '
                    'use the database ID with --file.'
                )
            if matches:
                selected = matches[0]
            elif file_filter.isdigit():
                selected = all_files.filter(pk=int(file_filter)).first()
            if selected is None:
                raise CommandError('No transaction file matched --file.')
            files = [selected]
        else:
            files = list(all_files.exclude(status='void'))

        findings = []  # (is_critical, file_number, message, sort_date)
        affected_numbers = set()

        def add(is_critical, transaction_file, message, event_date=None):
            file_number = transaction_file.file_number if transaction_file else ''
            findings.append((is_critical, file_number, message, event_date))
            if file_number:
                affected_numbers.add(file_number)

        file_ids = [transaction_file.pk for transaction_file in files]
        in_snapshot = lambda value: bool(value and value <= as_of)

        # --- Refund sources, allocations, reversals -----------------------
        refund_payouts = list(
            TrustPayout.objects.select_related('file').prefetch_related(
                'refund_allocations',
            ).filter(
                file_id__in=file_ids,
                payment_type__in=['deposit_refund', 'trust_return'],
                date_paid__isnull=False,
                amount_cents__isnull=False,
            ).exclude(is_void=True).filter(date_paid__lte=as_of).order_by(
                'date_paid', 'pk',
            )
        )
        reversal_payouts = list(
            TrustPayout.objects.select_related(
                'file', 'reverses_deposit', 'reverses_balance_payment',
            ).filter(
                file_id__in=file_ids,
                date_paid__isnull=False,
            ).exclude(is_void=True).filter(date_paid__lte=as_of).order_by(
                'date_paid', 'pk',
            )
        )
        for payout in refund_payouts:
            allocations = list(payout.refund_allocations.all())
            if not allocations and not (
                payout.refund_of_deposit_id or payout.refund_of_balance_payment_id
            ):
                add(
                    False, payout.file,
                    f'Unlinked historical refund payout #{payout.pk} '
                    f'({_money(abs(payout.amount_cents))} dated {payout.date_paid}); '
                    'no source allocation relationship is recorded.',
                    payout.date_paid,
                )
                continue
            if allocations:
                seen_sources = {}
                allocation_total = 0
                for allocation in allocations:
                    source_ids = [
                        ('deposit', allocation.deposit_id),
                        ('balance', allocation.balance_payment_id),
                    ]
                    chosen = [pair for pair in source_ids if pair[1]]
                    if len(chosen) != 1 or (allocation.amount_cents or 0) <= 0:
                        add(
                            True, payout.file,
                            f'Invalid refund allocation #{allocation.pk} on payout '
                            f'#{payout.pk} (exactly one source and a positive amount '
                            'are required).',
                            payout.date_paid,
                        )
                        continue
                    key = chosen[0]
                    seen_sources[key] = seen_sources.get(key, 0) + 1
                    allocation_total += allocation.amount_cents or 0
                    if key[0] == 'deposit':
                        target = TrustDeposit.objects.filter(pk=key[1]).first()
                    else:
                        target = TrustBalancePayment.objects.filter(pk=key[1]).first()
                    if target is None or target.file_id != payout.file_id:
                        add(
                            True, payout.file,
                            f'Refund allocation #{allocation.pk} on payout #{payout.pk} '
                            'references a source that is missing or belongs to another file.',
                            payout.date_paid,
                        )
                for key, count in seen_sources.items():
                    if count > 1:
                        add(
                            True, payout.file,
                            f'Duplicate refund allocation rows ({count}) on payout '
                            f'#{payout.pk} for {key[0]} source #{key[1]}.',
                            payout.date_paid,
                        )
                if allocation_total != abs(payout.amount_cents or 0):
                    add(
                        True, payout.file,
                        f'Refund payout #{payout.pk} allocation total '
                        f'{_money(allocation_total)} does not match payout amount '
                        f'{_money(abs(payout.amount_cents or 0))}.',
                        payout.date_paid,
                    )
            else:
                linked_deposit = payout.refund_of_deposit_id
                linked_balance = payout.refund_of_balance_payment_id
                if linked_deposit and linked_balance:
                    add(
                        True, payout.file,
                        f'Refund payout #{payout.pk} links both a deposit and a '
                        'balance payment; only one original source is authorized.',
                        payout.date_paid,
                    )

        # Build per-source timeline from all refund payouts/reversals.
        reversal_date_by_payout = {}
        for payout in refund_payouts:
            reversal = (
                TrustDeposit.objects.filter(reverses_payout=payout).first()
                or TrustBalancePayment.objects.filter(reverses_payout=payout).first()
            )
            if reversal is not None:
                reversal_date = reversal.date_deposited or reversal.date_received
                reversal_date_by_payout[payout.pk] = reversal_date

        source_models = (
            (TrustDeposit, 'deposit', 'deposit_id'),
            (TrustBalancePayment, 'balance', 'balance_payment_id'),
        )
        source_lookup = {}
        for model, kind, _ in source_models:
            for source in model.objects.filter(
                file_id__in=file_ids, is_void=False,
                date_deposited__isnull=False, amount_cents__gt=0,
            ).filter(date_deposited__lte=as_of):
                source_lookup[(kind, source.pk)] = source

        deltas_by_source = {}
        for payout in refund_payouts:
            allocations = list(payout.refund_allocations.all())
            if allocations:
                for allocation in allocations:
                    if allocation.deposit_id:
                        key = ('deposit', allocation.deposit_id)
                        amount = allocation.amount_cents or 0
                    elif allocation.balance_payment_id:
                        key = ('balance', allocation.balance_payment_id)
                        amount = allocation.amount_cents or 0
                    else:
                        continue
                    if amount <= 0 or key not in source_lookup:
                        continue
                    events = deltas_by_source.setdefault(key, {})
                    events[payout.date_paid] = events.get(payout.date_paid, 0) + amount
                    reversal_date = reversal_date_by_payout.get(payout.pk)
                    if reversal_date is not None and reversal_date <= as_of:
                        events[reversal_date] = events.get(reversal_date, 0) - amount
            else:
                if payout.refund_of_deposit_id:
                    key = ('deposit', payout.refund_of_deposit_id)
                elif payout.refund_of_balance_payment_id:
                    key = ('balance', payout.refund_of_balance_payment_id)
                else:
                    continue
                if key not in source_lookup:
                    continue
                events = deltas_by_source.setdefault(key, {})
                amount = abs(payout.amount_cents or 0)
                events[payout.date_paid] = events.get(payout.date_paid, 0) + amount
                reversal_date = reversal_date_by_payout.get(payout.pk)
                if reversal_date is not None and reversal_date <= as_of:
                    events[reversal_date] = events.get(reversal_date, 0) - amount

        for key, events in deltas_by_source.items():
            source = source_lookup[key]
            running = 0
            over_date = None
            over_amount = 0
            for event_date in sorted(events):
                running += events[event_date]
                if running > (source.amount_cents or 0):
                    over_date = event_date
                    over_amount = running
                    break
            if over_date is not None:
                add(
                    True, source.file,
                    f'Over-allocated refund source {key[0]} #{source.pk} '
                    f'(receipt {source.receipt_no or "—"}): active refund '
                    f'allocations {_money(over_amount)} exceed original '
                    f'{_money(source.amount_cents)} on {over_date}.',
                    over_date,
                )

        # --- Reversal date and relationship integrity ---------------------
        for payout in reversal_payouts:
            if payout.reverses_deposit_id and payout.reverses_balance_payment_id:
                add(
                    True, payout.file,
                    f'Reversal payout #{payout.pk} links two original entries; '
                    'only one reversal relationship is permitted.',
                    payout.date_paid,
                )
            original = payout.reverses_deposit or payout.reverses_balance_payment
            if original is not None:
                original_date = original.date_deposited
                if original_date and payout.date_paid and payout.date_paid < original_date:
                    add(
                        True, payout.file,
                        f'Reversal payout #{payout.pk} dated {payout.date_paid} is '
                        f'earlier than its original entry date {original_date}.',
                        payout.date_paid,
                    )
                if (payout.amount_cents or 0) != abs(original.amount_cents or 0):
                    add(
                        False, payout.file,
                        f'Reversal payout #{payout.pk} amount '
                        f'{_money(abs(payout.amount_cents or 0))} differs from the '
                        f'original entry amount {_money(abs(original.amount_cents or 0))}.',
                        payout.date_paid,
                    )
            elif payout.payment_type in {'nsf_reversal', 'correction_reversal'}:
                add(
                    True, payout.file,
                    f'Credit reversal payout #{payout.pk} is missing its original '
                    'deposit/balance-payment relationship.',
                    payout.date_paid,
                )

        # Payout reversal credits must not predate the original payout.
        for model in (TrustDeposit, TrustBalancePayment):
            for entry in model.objects.filter(
                file_id__in=file_ids, reverses_payout__isnull=False,
                is_void=False,
            ).select_related('file', 'reverses_payout').filter(
                date_deposited__lte=as_of,
            ):
                original = entry.reverses_payout
                if original is not None and original.date_paid \
                        and entry.date_deposited and entry.date_deposited < original.date_paid:
                    add(
                        True, entry.file,
                        f'Payout reversal credit #{entry.pk} dated '
                        f'{entry.date_deposited} is earlier than the original payout '
                        f'#{original.pk} date {original.date_paid}.',
                        entry.date_deposited,
                    )

        # Cross-model duplicate reversal links for one payout.
        for payout in TrustPayout.objects.filter(
            file_id__in=file_ids, date_paid__isnull=False, date_paid__lte=as_of,
        ).exclude(is_void=True):
            reversal_count = (
                TrustDeposit.objects.filter(reverses_payout=payout).count()
                + TrustBalancePayment.objects.filter(reverses_payout=payout).count()
            )
            if reversal_count > 1:
                add(
                    True, payout.file,
                    f'Payout #{payout.pk} has {reversal_count} reversal credit links; '
                    'a payout may be reversed only once.',
                    payout.date_paid,
                )
            for reversal in list(
                TrustDeposit.objects.filter(reverses_payout=payout)
            ) + list(TrustBalancePayment.objects.filter(reverses_payout=payout)):
                if (reversal.amount_cents or 0) != abs(payout.amount_cents or 0):
                    add(
                        True, payout.file,
                        f'Payout reversal credit #{reversal.pk} '
                        f'({_money(reversal.amount_cents)}) does not match original '
                        f'payout #{payout.pk} amount '
                        f'({_money(abs(payout.amount_cents or 0))}).',
                        reversal.date_deposited,
                    )
                if reversal.file_id != payout.file_id:
                    add(
                        True, payout.file,
                        f'Payout reversal credit #{reversal.pk} is linked to a '
                        'different transaction file than its original payout.',
                        reversal.date_deposited,
                    )

        # Reversal-like unlinked credits can inflate buyer/listing summaries
        # because they look like new original deposits instead of restorations.
        for model in (TrustDeposit, TrustBalancePayment):
            for entry in model.objects.filter(
                file_id__in=file_ids, is_void=False, reverses_payout__isnull=True,
                amount_cents__gt=0, date_deposited__isnull=False,
                date_deposited__lte=as_of,
            ).select_related('file'):
                reference = (entry.reference or '').strip()
                if reference.upper().startswith('REV-'):
                    add(
                        True, entry.file,
                        f'Unlinked payout reversal credit #{entry.pk} '
                        f'({_money(entry.amount_cents)} on {entry.date_deposited}, '
                        f'reference {reference}) has no original payout relationship; '
                        'review because it may inflate buyer/listing transferable figures.',
                        entry.date_deposited,
                    )

        # --- Negative adjustments and reporting completeness --------------
        for transaction_file in files:
            file_number = transaction_file.file_number
            # Independent ledger closing sum from raw posted rows as of snapshot.
            deposits = list(TrustDeposit.objects.filter(
                file=transaction_file, is_void=False,
                date_deposited__isnull=False, date_deposited__lte=as_of,
            ))
            balances = list(TrustBalancePayment.objects.filter(
                file=transaction_file, is_void=False,
                date_deposited__isnull=False, date_deposited__lte=as_of,
            ))
            payouts = list(TrustPayout.objects.filter(
                file=transaction_file, is_void=False,
                date_paid__isnull=False, date_paid__lte=as_of,
            ))
            independent_balance = (
                sum(entry.amount_cents or 0 for entry in deposits)
                + sum(entry.amount_cents or 0 for entry in balances)
                - sum(abs(payout.amount_cents or 0) for payout in payouts)
            )
            rows = trust_transactions(transaction_file, as_of=as_of)
            ledger_balance = rows[-1]['balance_cents'] if rows else 0
            if independent_balance != ledger_balance:
                add(
                    True, transaction_file,
                    'Ledger/journal total mismatch: independently summed posted '
                    f'entries {_money(independent_balance)} differ from ledger closing '
                    f'{_money(ledger_balance)}.',
                    as_of,
                )
            if ledger_balance < 0:
                add(
                    True, transaction_file,
                    f'Genuine financial shortfall: trust ledger balance is '
                    f'{_money(ledger_balance)} as of {as_of}.',
                    as_of,
                )

            file_adjustments = list(TrustDeposit.objects.filter(
                file=transaction_file, is_void=False,
                date_deposited__isnull=False, date_deposited__lte=as_of,
                amount_cents__lt=0,
            )) + list(TrustBalancePayment.objects.filter(
                file=transaction_file, is_void=False,
                date_deposited__isnull=False, date_deposited__lte=as_of,
                amount_cents__lt=0,
            ))
            for adjustment in file_adjustments:
                if not (adjustment.notes or '').strip():
                    add(
                        True, transaction_file,
                        f'Negative adjustment #{adjustment.pk} '
                        f'({_money(adjustment.amount_cents)} on '
                        f'{adjustment.date_deposited}) is missing its documented reason.',
                        adjustment.date_deposited,
                    )

            shortfall_state = financial_shortfall_state(
                transaction_file, as_of=as_of,
            )
            profile = getattr(transaction_file, 'trust_profile', None)
            if (
                shortfall_state['posted_balance_cents'] > 0
                and shortfall_state['cleared_available_cents'] < 0
            ):
                add(
                    True, transaction_file,
                    'Available cleared funds shortfall is masked by a positive '
                    f'posted trust balance: Current Trust '
                    f'{_money(shortfall_state["posted_balance_cents"])}, available '
                    f'cleared funds {_money(shortfall_state["cleared_available_cents"])}; '
                    f'financial shortfall {_money(shortfall_state["shortfall_cents"])}.',
                    as_of,
                )
            if shortfall_state['shortfall_cents'] > 0:
                if profile is None or profile.status != 'on_hold':
                    status_label = (
                        profile.get_status_display() if profile is not None else 'Open'
                    )
                    add(
                        True, transaction_file,
                        'Unresolved financial shortfall of '
                        f'{_money(shortfall_state["shortfall_cents"])} remains while '
                        f'trust status is {status_label} (not On Hold); automatic '
                        'financial hold and administrator review are required.',
                        as_of,
                    )
                elif profile.status == 'on_hold':
                    reason_text = (profile.hold_reason or '').lower()
                    if 'nsf' in reason_text or 'shortfall' in reason_text:
                        add(
                            True, transaction_file,
                            'File has an active financial hold for an NSF/shortfall '
                            'event; resolve the genuine shortfall before ordinary payouts.',
                            as_of,
                        )
                    else:
                        add(
                            True, transaction_file,
                            'File remains on an existing hold while a financial shortfall '
                            f'of {_money(shortfall_state["shortfall_cents"])} is still '
                            'active; existing hold reason preserved and additional '
                            'financial review is required.',
                            as_of,
                        )
            elif (
                profile is not None and profile.status == 'on_hold'
                and shortfall_state['financial_hold_reason']
            ):
                add(
                    False, transaction_file,
                    'Financial shortfall hold remains active although the current '
                    'deficiency has been restored to zero; administrator review is '
                    'required before releasing the hold.',
                    as_of,
                )

            # Independent cleared-available check and historical overdrafts.
            expected_cleared = 0
            for entry in list(TrustDeposit.objects.filter(
                file=transaction_file, is_void=False,
            )) + list(TrustBalancePayment.objects.filter(
                file=transaction_file, is_void=False,
            )):
                if not entry.is_posted:
                    continue
                amount = entry.amount_cents or 0
                if amount < 0:
                    if entry.date_deposited and entry.date_deposited <= as_of:
                        expected_cleared += amount
                    continue
                if not entry.date_cleared or entry.date_cleared > as_of:
                    continue
                if isinstance(entry, TrustDeposit):
                    reversed_now = TrustPayout.objects.filter(
                        reverses_deposit=entry, is_void=False,
                        date_paid__isnull=False, date_paid__lte=as_of,
                    ).exists()
                else:
                    reversed_now = TrustPayout.objects.filter(
                        reverses_balance_payment=entry, is_void=False,
                        date_paid__isnull=False, date_paid__lte=as_of,
                    ).exists()
                if reversed_now:
                    continue
                expected_cleared += amount
            for payout in TrustPayout.objects.filter(
                file=transaction_file, is_void=False,
                date_paid__isnull=False, date_paid__lte=as_of,
                reverses_deposit__isnull=True,
                reverses_balance_payment__isnull=True,
            ).exclude(payment_type__in=['nsf_reversal', 'correction_reversal']):
                expected_cleared -= abs(payout.amount_cents or 0)
            actual_cleared = cleared_available_cents(transaction_file, as_of=as_of)
            if expected_cleared != actual_cleared:
                add(
                    True, transaction_file,
                    'Cleared available funds mismatch: independent calculation '
                    f'{_money(expected_cleared)} vs service {_money(actual_cleared)} '
                    f'as of {as_of}.',
                    as_of,
                )

            event_dates = set()
            for entry in list(deposits) + list(balances):
                if entry.date_deposited:
                    event_dates.add(entry.date_deposited)
                if entry.date_cleared and entry.date_cleared <= as_of:
                    event_dates.add(entry.date_cleared)
            for payout in payouts:
                if payout.date_paid:
                    event_dates.add(payout.date_paid)
            for check_date in sorted(event_dates):
                available = cleared_available_cents(transaction_file, as_of=check_date)
                if available < 0:
                    affecting_adjustments = [
                        adjustment for adjustment in file_adjustments
                        if adjustment.date_deposited
                        and adjustment.date_deposited <= check_date
                    ]
                    if affecting_adjustments:
                        refs = ', '.join(
                            f'#{adjustment.pk}'
                            for adjustment in affecting_adjustments
                        )
                        message = (
                            f'Negative adjustment(s) {refs} contributed to a '
                            f'historical cleared-funds overdraft of '
                            f'{_money(available)} on {check_date}; review the '
                            'affected payments and record an authorized correction.'
                        )
                    else:
                        message = (
                            f'Potential historical cleared-fund overdraft of '
                            f'{_money(available)} on {check_date}; review later-dated '
                            'adjustments, reversals and NSF events.'
                        )
                    add(False, transaction_file, message, check_date)
                    break

            if transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE:
                original_buyer_deposits = [
                    entry for entry in deposits
                    if (entry.amount_cents or 0) > 0
                    and not entry.reverses_payout_id
                    and not deposit_reversed_as_of(entry, as_of)
                ]
                original_buyer_gross = sum(
                    entry.amount_cents for entry in original_buyer_deposits
                )
                original_buyer_cleared = sum(
                    entry.amount_cents for entry in original_buyer_deposits
                    if entry.date_cleared and entry.date_cleared <= as_of
                )
                adjustment_deduction = 0
                for adjustment in file_adjustments:
                    if isinstance(adjustment, TrustDeposit):
                        if deposit_reversed_as_of(adjustment, as_of):
                            continue
                    else:
                        if balance_payment_reversed_as_of(adjustment, as_of):
                            continue
                    adjustment_deduction += abs(adjustment.amount_cents or 0)
                active_refunds = 0
                active_transfers = 0
                for payout in payouts:
                    if payout.is_credit_reversal:
                        continue
                    if payout_reversed_as_of(payout, as_of):
                        continue
                    if payout.payment_type in {'listing_brokerage', 'seller_lawyer'}:
                        active_transfers += abs(payout.amount_cents or 0)
                    elif payout.payment_type in {'deposit_refund', 'trust_return'}:
                        active_refunds += abs(payout.amount_cents or 0)
                expected_total = original_buyer_gross - adjustment_deduction
                expected_cleared = original_buyer_cleared - adjustment_deduction
                expected_remaining = max(
                    0, expected_cleared - active_transfers - active_refunds,
                )
                figures = buyer_deposit_transfer_figures(
                    transaction_file, as_of=as_of,
                )
                if (
                    figures['total_buyer_deposit_cents'] != expected_total
                    or figures['cleared_buyer_deposit_cents'] != expected_cleared
                    or figures['refunded_cents'] != active_refunds
                    or figures['transferred_cents'] != active_transfers
                    or figures['remaining_transferable_cents'] != expected_remaining
                ):
                    add(
                        True, transaction_file,
                        'Buyer refund/listing transfer figures are inconsistent with '
                        'the original buyer deposit principal and active payments; a '
                        'refund or listing-transfer reversal credit may be counted twice.',
                        as_of,
                    )
                if (
                    figures['total_buyer_deposit_cents'] > original_buyer_gross
                    or figures['remaining_transferable_cents']
                    > max(0, actual_cleared)
                ):
                    add(
                        True, transaction_file,
                        'Buyer/listing transferable figures exceed original buyer '
                        'deposit principal or overall cleared funds; review refund and '
                        'listing brokerage reversal relationships.',
                        as_of,
                    )

        # --- Journal reconciliation over the selected scope ----------------
        if not file_filter:
            journal = journal_reconciliation(
                from_date, effective_to, as_of=effective_to,
            )
            if not journal['reconciled']:
                add(
                    True, None,
                    'Journal/ledger reconciliation does not balance: calculated '
                    f'closing {_money(journal["calculated_closing_cents"])}, ledger '
                    f'closing {_money(journal["ledger_closing_cents"])}, trial balance '
                    f'{_money(journal["trial_balance_closing_cents"])}, difference '
                    f'{_money(journal["difference_cents"])}.',
                    effective_to,
                )
            # Independent negative adjustment total check (reporting omission).
            independent_adjustments = 0
            for model in (TrustDeposit, TrustBalancePayment):
                for entry in model.objects.filter(
                    file_id__in=file_ids, is_void=False,
                    date_deposited__isnull=False, amount_cents__lt=0,
                    date_deposited__lte=effective_to,
                ).filter(
                    Q(date_deposited__gte=from_date) if from_date else Q(),
                ):
                    independent_adjustments += entry.amount_cents or 0
            if independent_adjustments != journal['adjustments_net_cents']:
                add(
                    True, None,
                    'Negative adjustments omitted from reporting: independent '
                    f'total {_money(independent_adjustments)} vs adjustments journal '
                    f'{_money(journal["adjustments_net_cents"])}.',
                    effective_to,
                )
        else:
            selected_file = files[0]
            adjustment_total = adjustments_journal(
                from_date, effective_to, as_of=effective_to, file=selected_file,
            )['net_cents']
            expected_adjustment = 0
            for model in (TrustDeposit, TrustBalancePayment):
                for entry in model.objects.filter(
                    file=selected_file, is_void=False,
                    date_deposited__isnull=False, amount_cents__lt=0,
                    date_deposited__lte=effective_to,
                ):
                    if from_date and entry.date_deposited < from_date:
                        continue
                    expected_adjustment += entry.amount_cents or 0
            if adjustment_total != expected_adjustment:
                add(
                    True, selected_file,
                    'Negative adjustments omitted from selected-file reporting.',
                    effective_to,
                )

        # --- Builder-lawyer associations ----------------------------------
        builder_by_file = {}
        for link in FileContact.objects.filter(
            file_id__in=file_ids, role='lawyer_builder',
        ).select_related('contact'):
            builder_by_file.setdefault(link.file_id, set()).update(
                _contact_variants(link)
            )
        for transaction_file in files:
            profile = getattr(transaction_file, 'trust_profile', None)
            is_new_home = (
                (transaction_file.deal_type or 'resale') == 'new_home'
                or (profile is not None and profile.deal_type == 'new_home')
            )
            if not is_new_home:
                continue
            explicit_names = builder_by_file.get(transaction_file.pk, set())
            for payout in TrustPayout.objects.filter(
                file=transaction_file, payment_type='seller_lawyer',
                is_void=False, date_paid__isnull=False,
            ).filter(date_paid__lte=as_of):
                if not explicit_names or (
                    (payout.paid_to or '').strip().casefold() not in explicit_names
                ):
                    add(
                        False, transaction_file,
                        f'New Home excess payout #{payout.pk} dated {payout.date_paid} '
                        'is not linked to an explicit Builder\'s Lawyer contact on this '
                        'file; review historical recipient authority.',
                        payout.date_paid,
                    )
            if profile is not None and not explicit_names and (
                (profile.seller_lawyer or '').strip()
                or (profile.buyer_lawyer or '').strip()
            ):
                add(
                    False, transaction_file,
                    'New Home file has seller/buyer lawyer profile text but no explicit '
                    'Builder\'s Lawyer contact relationship; review before a future '
                    'excess return.',
                    as_of,
                )

        # --- Reconciliation evidence and historical consistency -----------
        reconciliations = list(
            QuickBooksReconciliation.objects.filter(
                month_end__lte=effective_to,
            ).order_by('month_end')
        )
        recon_by_month = {recon.month_end: recon for recon in reconciliations}
        for recon in reconciliations:
            if from_date and recon.month_end < from_date:
                continue
            if to_date and recon.month_end > to_date:
                continue
            if not recon.uploaded_file:
                add(
                    False, None,
                    f'QuickBooks reconciliation for {recon.month_end:%B %Y} lacks '
                    'supporting evidence.',
                    recon.month_end,
                )
            actual = actual_portal_trust_balance_cents(recon.month_end)
            status = recon.status_for(actual)
            if status != 'Reconciled':
                add(
                    False, None,
                    f'Historical reconciliation inconsistency for {recon.month_end:%B %Y}: '
                    f'status {status}. Renew review after verifying the ledger.',
                    recon.month_end,
                )
        # Completed months with posted activity or locks but no reconciliation.
        start_month = date(effective_to.year, effective_to.month, 1)
        if from_date:
            start_month = date(from_date.year, from_date.month, 1)
        cursor = start_month
        month_ends = []
        while cursor <= effective_to:
            month_ends.append(date(
                cursor.year, cursor.month,
                monthrange(cursor.year, cursor.month)[1],
            ))
            cursor = (
                date(cursor.year + 1, 1, 1)
                if cursor.month == 12 else date(cursor.year, cursor.month + 1, 1)
            )
        locked_months = set(
            TrustPeriodLock.objects.filter(
                month_end__in=month_ends, unlocked_at__isnull=True,
            ).values_list('month_end', flat=True)
        )
        active_months = set()
        for model, field_name in (
            (TrustDeposit, 'date_deposited'),
            (TrustBalancePayment, 'date_deposited'),
            (TrustPayout, 'date_paid'),
        ):
            for value in model.objects.filter(
                file__in=files, is_void=False,
                **{f'{field_name}__isnull': False},
            ).filter(**{f'{field_name}__lte': effective_to}).values_list(
                field_name, flat=True,
            ):
                if value:
                    active_months.add(date(
                        value.year, value.month,
                        monthrange(value.year, value.month)[1],
                    ))
        for month_end in month_ends:
            if month_end >= as_of:
                continue
            if month_end in recon_by_month:
                continue
            if month_end in locked_months or month_end in active_months:
                add(
                    False, None,
                    f'Completed accounting month {month_end:%B %Y} has trust activity '
                    'or a period lock but no QuickBooks reconciliation record.',
                    month_end,
                )

        # Apply optional from/to date bounds to reported findings (undated
        # findings remain in scope).
        if from_date or to_date:
            filtered = []
            for finding in findings:
                event_date = finding[3]
                if event_date is not None:
                    if from_date and event_date < from_date:
                        continue
                    if to_date and event_date > to_date:
                        continue
                filtered.append(finding)
            findings = filtered

        # De-duplicate identical findings from overlapping checks.
        seen = set()
        unique_findings = []
        for finding in findings:
            key = (finding[0], finding[1], finding[2])
            if key in seen:
                continue
            seen.add(key)
            unique_findings.append(finding)
        findings = unique_findings

        warnings = [item for item in findings if not item[0]]
        criticals = [item for item in findings if item[0]]
        findings_files = {item[1] for item in findings if item[1]}
        passed_files = [
            transaction_file for transaction_file in files
            if transaction_file.file_number not in findings_files
        ]
        file_label = ', '.join(
            transaction_file.file_number for transaction_file in files
        ) if files else '—'
        self.stdout.write(
            f'Trust integrity audit (READ-ONLY) — snapshot {as_of.isoformat()}'
            + (f'; range {from_date} to {to_date}' if from_date or to_date else '')
        )
        if file_filter:
            self.stdout.write(f'File filter: {file_label}')
        self.stdout.write(f'Files checked: {len(files)}')
        self.stdout.write(
            f'Passed checks: {len(passed_files)} file(s) with no findings'
        )
        self.stdout.write(f'Warnings: {len(warnings)}')
        self.stdout.write(f'Critical issues: {len(criticals)}')
        if affected_numbers:
            self.stdout.write(
                'Affected file numbers: ' + ', '.join(sorted(affected_numbers))
            )
        else:
            self.stdout.write('Affected file numbers: none')
        if criticals:
            self.stdout.write(self.style.ERROR('Critical issues:'))
            for _critical, file_number, message, _event_date in criticals:
                prefix = f'{file_number}: ' if file_number else ''
                self.stdout.write(self.style.ERROR(f'  - {prefix}{message}'))
        if warnings:
            self.stdout.write(self.style.WARNING('Warnings:'))
            for _critical, file_number, message, _event_date in warnings:
                prefix = f'{file_number}: ' if file_number else ''
                self.stdout.write(self.style.WARNING(f'  - {prefix}{message}'))
        if not findings:
            self.stdout.write(self.style.SUCCESS(
                'No trust integrity findings detected in the selected scope.'
            ))
        suggestions = []
        if any('Over-allocated refund' in item[2] for item in findings):
            suggestions.append(
                'Review over-allocated refund sources and their allocation history; '
                'do not create automatic balancing entries or automatic allocations.'
            )
        if any('Unlinked historical refund' in item[2] for item in findings):
            suggestions.append(
                'Review unlinked historical refunds and link them only from reliable '
                'source evidence; do not infer allocation relationships by name.'
            )
        if any(
            'Unlinked payout reversal credit' in item[2]
            or 'Buyer refund/listing transfer figures' in item[2]
            or 'reversal credit links' in item[2]
            for item in findings
        ):
            suggestions.append(
                'Review buyer refund and listing brokerage transfer reversal '
                'relationships; ensure each reversed payout restores the original '
                'amount exactly once and is not treated as new deposit principal.'
            )
        if any('adjustment' in item[2].lower() for item in findings):
            suggestions.append(
                'Review standalone negative adjustments, required reasons and linked '
                'reversal/correction relationships.'
            )
        if any("Builder's Lawyer" in item[2] or 'builder' in item[2].lower()
               for item in findings):
            suggestions.append(
                'For New Home files, attach the explicitly authorized Builder\'s Lawyer '
                'under the Contacts tab and review historical excess-return authority.'
            )
        if any(
            'reconciliation' in item[2].lower() or 'reconcil' in item[2].lower()
            for item in findings
        ):
            suggestions.append(
                'Complete missing QuickBooks reconciliations and supporting evidence, '
                'and renew review for changed historical ledger snapshots.'
            )
        if any(
            'shortfall' in item[2].lower() or 'overdraft' in item[2].lower()
            for item in findings
        ):
            suggestions.append(
                'Review genuine NSF/shortfall and cleared-fund overdraft findings; do '
                'not clamp authoritative figures or release holds without documented review.'
            )
        if not suggestions:
            suggestions.append(
                'No administrative correction is required for the selected scope; '
                'retain source records for future audits.'
            )
        self.stdout.write('Suggested administrative review:')
        for suggestion in suggestions:
            self.stdout.write(f'  - {suggestion}')
        self.stdout.write('No database records were created, changed, unlocked or approved.')
