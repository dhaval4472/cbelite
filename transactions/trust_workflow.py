"""Reviewable expanded trust-module services (client draft Dec 2026).

The established Trust tab workflow keeps working for existing records. These
services add the draft specification's stricter controls behind an explicit
brokerage/accountant/lawyer review flag where required; no service sends money,
issues cheques or communicates with a bank/QuickBooks.
"""
from calendar import monthrange
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from core.money import format_cad_cents
from core.models import AuditLog, BusinessConfig
from transactions.models import (
    BusinessHoliday, NonTrustReceipt, QuickBooksReconciliation,
    TrustBalancePayment, TrustDeposit, TrustFileProfile, TrustPeriodLock,
    TrustPayout,
)
from transactions.services import (
    balance_type, outside_brokerage_required_cents, trust_current_balance_cents,
    trust_ledger_trial_balance, trust_transactions,
)

ALLOWED_PAYOUT_PURPOSES = {
    'outside_brokerage',
    'brokerage_account',
    'seller_lawyer',
    'deposit_refund',
    'listing_brokerage',
    'trust_return',
}
# Mapping from the client draft's purpose names to the existing payout types.
PURPOSE_LABELS = {
    'outside_brokerage': 'Other brokerage share',
    'brokerage_account': 'Brokerage commission transfer to chequing',
    'seller_lawyer': 'Excess to the appropriate lawyer',
    'deposit_refund': 'Deposit refund',
    'trust_return': 'Deposit refund',
    'listing_brokerage': 'Deposit to listing brokerage',
}


def reviewed_workflow_enabled():
    return BusinessConfig.get_singleton().trust_reviewed_workflow_enabled


def _require_admin_actor(actor):
    if actor is not None and getattr(actor, 'role', None) != 'admin':
        raise PermissionError('Only an authorized office administrator may post trust entries.')
    return actor


def trust_profile_for(transaction_file):
    profile, _ = TrustFileProfile.objects.get_or_create(
        file=transaction_file,
        defaults={
            'side': transaction_file.representation,
            'deal_type': transaction_file.deal_type or 'resale',
            'status': 'open',
        },
    )
    return profile


def _month_end(value):
    return date(value.year, value.month, monthrange(value.year, value.month)[1])


def period_is_locked(value):
    if value is None:
        return False
    return TrustPeriodLock.objects.filter(
        month_end=_month_end(value), unlocked_at__isnull=True,
    ).exists()


def lock_period(month_end_value, actor=None):
    month_end_value = _month_end(month_end_value)
    if reviewed_workflow_enabled() is False:
        # Locks are still reviewable/recorded; the flag gates automatic
        # real-money enforcement, not the administrator's lock record.
        pass
    lock, created = TrustPeriodLock.objects.update_or_create(
        month_end=month_end_value,
        defaults={
            'locked_at': timezone.now(),
            'locked_by': actor,
            'unlocked_at': None,
            'unlocked_by': None,
            'unlock_reason': '',
        },
    )
    if created:
        AuditLog.record(
            actor, 'Trust period locked', 'TrustPeriodLock', lock.pk,
            f'Trust period {month_end_value:%B %Y} locked for QuickBooks review.',
        )
    return lock


def unlock_period(month_end_value, actor=None, reason=''):
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Unlocking a trust period requires a reason.')
    month_end_value = _month_end(month_end_value)
    lock = TrustPeriodLock.objects.filter(
        month_end=month_end_value, unlocked_at__isnull=True,
    ).first()
    if lock is None:
        raise ValueError('That trust period is not locked.')
    lock.unlocked_at = timezone.now()
    lock.unlocked_by = actor
    lock.unlock_reason = reason
    lock.save(update_fields=['unlocked_at', 'unlocked_by', 'unlock_reason'])
    AuditLog.record(
        actor, 'Trust period unlocked', 'TrustPeriodLock', lock.pk,
        f'Trust period {month_end_value:%B %Y} unlocked. Reason: {reason}',
    )
    return lock


def deposit_deadline(received_date):
    """Next business day after receipt, skipping weekends and maintained holidays."""
    if received_date is None:
        return None
    holidays = set(BusinessHoliday.objects.values_list('date', flat=True))
    candidate = received_date + timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in holidays:
        candidate += timedelta(days=1)
    return candidate


def is_late_deposit(entry):
    deadline = deposit_deadline(entry.date_received)
    if deadline is None or entry.date_deposited is None:
        return False
    return entry.date_deposited > deadline


def is_post_dated_cheque(entry):
    return bool(
        entry.cheque_date and entry.date_received
        and entry.cheque_date > entry.date_received
    )


def allocate_receipt_number():
    deposit_max = TrustDeposit.objects.order_by('-receipt_no').values_list(
        'receipt_no', flat=True,
    ).first() or 0
    balance_max = TrustBalancePayment.objects.order_by('-receipt_no').values_list(
        'receipt_no', flat=True,
    ).first() or 0
    return max(deposit_max, balance_max) + 1


def _posted_credit_cents(entry):
    """Signed balance effect for a posted credit-side entry (or None)."""
    if not entry.is_posted:
        return None
    return entry.amount_cents


def _posted_payout_cents(payout):
    if not payout.is_posted:
        return None
    return -abs(payout.amount_cents)


def ledger_rows_with_candidate(transaction_file, candidate=None):
    """Running dated balance including a proposed candidate entry for checks."""
    rows = []
    for deposit in transaction_file.trust_deposits.all():
        if deposit.is_posted:
            rows.append((deposit.date_deposited, 'deposit', deposit.pk, deposit.amount_cents))
    for payment in transaction_file.trust_balance_payments.all():
        if payment.is_posted:
            rows.append((payment.date_deposited, 'balance', payment.pk, payment.amount_cents))
    for payout in transaction_file.trust_payouts.all():
        if payout.is_posted:
            rows.append((payout.date_paid, 'payout', payout.pk, -abs(payout.amount_cents)))
    if candidate is not None:
        rows.append((candidate['date'], candidate.get('kind', 'candidate'),
                     candidate.get('pk', 10**9), candidate['signed_cents']))
    rows.sort(key=lambda row: (row[0], row[1], row[3] if False else row[2]))
    running = 0
    negative_on = None
    for row_date, _kind, _pk, signed in rows:
        running += signed
        if running < 0 and negative_on is None:
            negative_on = row_date
    return negative_on, running


def cleared_available_cents(transaction_file, as_of=None):
    """Cleared credits minus posted issued payouts for one file."""
    credits = 0
    for deposit in transaction_file.trust_deposits.all():
        if not deposit.is_posted or deposit.date_cleared is None:
            continue
        if as_of is not None and deposit.date_cleared > as_of:
            continue
        credits += deposit.amount_cents
    for payment in transaction_file.trust_balance_payments.all():
        if not payment.is_posted or payment.date_cleared is None:
            continue
        if as_of is not None and payment.date_cleared > as_of:
            continue
        credits += payment.amount_cents
    payouts = 0
    for payout in transaction_file.trust_payouts.all():
        if not payout.is_posted:
            continue
        if as_of is not None and payout.date_paid > as_of:
            continue
        # A payout reversed by a recorded deposit/balance reversal is no
        # longer an outstanding paid amount.
        if TrustDeposit.objects.filter(reverses_payout=payout).exists() or \
                TrustBalancePayment.objects.filter(reverses_payout=payout).exists():
            continue
        payouts += abs(payout.amount_cents)
    return credits - payouts


def post_trust_deposit(transaction_file, *, amount_cents, date_received,
                       date_deposited, date_cleared=None, payer='', method='cheque',
                       reference='', cheque_date=None, receipt_no=None, notes='',
                       scan=None, migrated=False, actor=None):
    """Record a money-in entry with the draft receipt/deadline rules."""
    _require_admin_actor(actor)
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a trust deposit amount greater than zero.')
    if date_received is None or date_deposited is None:
        raise ValueError('Date received and date deposited are required.')
    if date_deposited < date_received:
        raise ValueError('Date deposited cannot be earlier than date received.')
    if date_cleared is not None and date_cleared < date_deposited:
        raise ValueError('Date cleared cannot be earlier than date deposited.')
    if date_deposited > timezone.localdate() and not migrated:
        raise ValueError('A deposit cannot be posted in the future.')
    if period_is_locked(date_deposited):
        raise ValueError('That trust period is locked. Unlock it with a reason before posting.')
    if not (payer or '').strip():
        raise ValueError('Enter the payer for the deposit.')
    if is_late_deposit_values(date_received, date_deposited) and not (notes or '').strip():
        raise ValueError('A late deposit needs a note explaining the delay.')
    profile = trust_profile_for(transaction_file)
    if profile.status != 'open':
        raise ValueError('Trust posting is only allowed while the file trust status is Open.')
    with transaction.atomic():
        # Acquire a write lock on SQLite before allocating/checking a receipt.
        TrustFileProfile.objects.get_or_create(
            file=transaction_file,
            defaults={'side': transaction_file.representation, 'deal_type': 'resale'},
        )
        TrustFileProfile.objects.filter(file=transaction_file).update(
            updated_at=timezone.now(),
        )
        if receipt_no is None:
            receipt_no = allocate_receipt_number()
        entry = TrustDeposit.objects.create(
            file=transaction_file,
            amount_cents=amount_cents,
            date_received=date_received,
            date_deposited=date_deposited,
            date_cleared=date_cleared,
            cheque_date=cheque_date,
            payer=payer.strip(),
            method=method or 'cheque',
            reference=(reference or '').strip(),
            notes=(notes or '').strip(),
            receipt_no=receipt_no,
            scan=scan or None,
            migrated=migrated,
            deposited=bool(date_deposited),
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Trust deposit posted', 'TrustDeposit', entry.pk,
            f'{transaction_file.file_number}: {amount_cents} cents received '
            f'{date_received} deposited {date_deposited}; receipt {receipt_no}',
        )
        return entry


def is_late_deposit_values(date_received, date_deposited):
    deadline = deposit_deadline(date_received)
    return bool(deadline and date_deposited and date_deposited > deadline)


def mark_deposit_cleared(entry, cleared_date, actor=None):
    _require_admin_actor(actor)
    if not entry.is_posted:
        raise ValueError('Record the deposit date before marking it cleared.')
    if entry.date_cleared is not None:
        raise ValueError('This deposit is already marked cleared; posted dates cannot be rewritten.')
    if cleared_date is None or cleared_date < entry.date_deposited:
        raise ValueError('Date cleared must be on or after the deposit date.')
    entry.date_cleared = cleared_date
    entry.save(update_fields=['date_cleared', 'updated_at'])
    AuditLog.record(
        actor, 'Trust deposit cleared', 'TrustDeposit', entry.pk,
        f'Deposit cleared {cleared_date}; amount unchanged.',
    )
    return entry


def _original_depositor_name(transaction_file):
    deposit = next(
        (item for item in transaction_file.trust_deposits.all()
         if item.amount_cents and item.amount_cents > 0
         and (item.payer or '').strip()),
        None,
    )
    if deposit is not None:
        return deposit.payer.strip()
    for payment in transaction_file.trust_balance_payments.all():
        if payment.amount_cents and payment.amount_cents > 0 and (payment.received_from or '').strip():
            return payment.received_from.strip()
    return ''


def _outside_brokerage_paid_cents(transaction_file):
    total = 0
    for payout in transaction_file.trust_payouts.all():
        if not payout.is_posted or payout.payment_type != 'outside_brokerage':
            continue
        if TrustDeposit.objects.filter(reverses_payout=payout).exists() or \
                TrustBalancePayment.objects.filter(reverses_payout=payout).exists():
            continue
        total += payout.amount_cents or 0
    return total


def post_trust_payout(transaction_file, *, payment_type, amount_cents, date_paid,
                      paid_to, method='cheque', reference='', cheque_date=None,
                      notes='', date_cleared=None, scan=None, migrated=False,
                      actor=None, enforce_reviewed_rules=None):
    """Post an outgoing trust payment (issued debit) with draft safety checks."""
    _require_admin_actor(actor)
    if payment_type not in ALLOWED_PAYOUT_PURPOSES:
        raise ValueError(
            'Choose an allowed trust payout purpose. Agent pay is recorded from '
            'chequing, not from trust.'
        )
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a trust payout amount greater than zero.')
    if date_paid is None:
        raise ValueError('Enter the date the payment was issued.')
    if not (paid_to or '').strip():
        raise ValueError('Enter the payee.')
    if not (reference or '').strip():
        raise ValueError('Enter the cheque or transfer reference.')
    if date_paid > timezone.localdate() and not migrated:
        raise ValueError('A trust payout cannot be posted in the future.')
    if period_is_locked(date_paid):
        raise ValueError('That trust period is locked. Unlock it with a reason before posting.')
    # Begin a write transaction before reading available funds so concurrent
    # requests on SQLite serialize instead of both passing the same balance.
    with transaction.atomic():
        TrustFileProfile.objects.get_or_create(
            file=transaction_file,
            defaults={'side': transaction_file.representation, 'deal_type': 'resale'},
        )
        TrustFileProfile.objects.filter(file=transaction_file).update(
            updated_at=timezone.now(),
        )
        return _post_trust_payout_locked(
            transaction_file, payment_type=payment_type, amount_cents=amount_cents,
            date_paid=date_paid, paid_to=paid_to, method=method,
            reference=reference, cheque_date=cheque_date, notes=notes,
            date_cleared=date_cleared, scan=scan, migrated=migrated, actor=actor,
            enforce_reviewed_rules=enforce_reviewed_rules,
        )


def _post_trust_payout_locked(transaction_file, *, payment_type, amount_cents,
                              date_paid, paid_to, method, reference, cheque_date,
                              notes, date_cleared, scan, migrated, actor,
                              enforce_reviewed_rules=None):
    profile = trust_profile_for(transaction_file)
    if profile.status != 'open':
        raise ValueError(
            'Trust payouts are only allowed while the file trust status is Open'
            + (f' (currently {profile.get_status_display()})' if profile.status else '')
            + '.'
        )
    if trust_current_balance_cents(transaction_file) < amount_cents:
        raise ValueError(
            'The payout is more than the file trust balance. Another file\'s '
            'money can never cover this payout.'
        )
    # Reviewed rules only enforce cleared-funds/purpose gates when not explicitly disabled.
    # The service is the reviewable strict path; existing live views keep
    # their established behavior until the brokerage enables the reviewed flag.
    enforce = True if enforce_reviewed_rules is None else enforce_reviewed_rules
    if enforce:
        available = cleared_available_cents(transaction_file, as_of=date_paid)
        if amount_cents > available:
            raise ValueError(
                'Payouts are limited to cleared available funds less issued '
                f'payouts ({format_cad_cents(available)} available).'
            )
        if payment_type == 'brokerage_account':
            required = outside_brokerage_required_cents(transaction_file)
            paid = _outside_brokerage_paid_cents(transaction_file)
            if required > 0 and paid < required:
                raise ValueError(
                    'The outside brokerage share must be recorded as paid before '
                    'transferring the brokerage share from trust.'
                )
        if profile.condition_status == 'subject' and payment_type in {'deposit_refund', 'trust_return'}:
            original = _original_depositor_name(transaction_file)
            if not original or paid_to.strip().casefold() != original.casefold():
                raise ValueError(
                    'While conditions are not satisfied, a deposit refund can only '
                    'be paid to the original depositor.'
                )
    # Backdated entry may never create a negative running balance on any date.
    negative_on, final_balance = ledger_rows_with_candidate(
        transaction_file,
        {'date': date_paid, 'kind': 'payout_candidate', 'pk': 10**9,
         'signed_cents': -abs(amount_cents)},
    )
    if negative_on is not None or final_balance < 0:
        raise ValueError(
            f'This backdated payout would make the running trust balance negative '
            f'on {negative_on or date_paid}. It was not posted.'
        )
    with transaction.atomic():
        payout = TrustPayout.objects.create(
            file=transaction_file,
            payment_type=payment_type,
            amount_cents=amount_cents,
            paid_to=paid_to.strip(),
            date_paid=date_paid,
            cheque_date=cheque_date,
            date_cleared=date_cleared,
            method=method or 'cheque',
            reference=reference.strip(),
            notes=(notes or '').strip(),
            scan=scan or None,
            migrated=migrated,
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Trust payout posted', 'TrustPayout', payout.pk,
            f'{transaction_file.file_number}: {amount_cents} cents '
            f'{payout.entry_type} to {payout.paid_to} dated {date_paid}.',
        )
        return payout


def reverse_deposit_nsf(deposit, reversal_date=None, actor=None, reason=''):
    """Reverse a deposited credit (NSF/returned cheque) once, never editing it."""
    _require_admin_actor(actor)
    existing = TrustPayout.objects.filter(reverses_deposit=deposit).first()
    if existing is not None:
        return existing, True
    if not deposit.is_posted:
        raise ValueError('Only a posted deposit can be reversed.')
    reversal_date = reversal_date or timezone.localdate()
    if period_is_locked(reversal_date):
        raise ValueError('That trust period is locked; unlock it with a reason before posting.')
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for the NSF / returned deposit reversal.')
    transaction_file = deposit.file
    with transaction.atomic():
        payout = TrustPayout.objects.create(
            file=transaction_file,
            payment_type='nsf_reversal',
            amount_cents=abs(deposit.amount_cents),
            paid_to=(deposit.payer or 'Original depositor')[:150],
            date_paid=reversal_date,
            method='other',
            reference=f'NSF-{deposit.pk}',
            notes=reason,
            reverses_deposit=deposit,
            created_by=actor,
        )
        negative_on, balance = ledger_rows_with_candidate(
            transaction_file, None,
        )
        if balance < 0:
            profile = trust_profile_for(transaction_file)
            profile.status = 'on_hold'
            profile.hold_reason = (
                f'NSF reversal of deposit #{deposit.pk} created an urgent '
                f'shortfall of {format_cad_cents(abs(balance))}.'
            )
            profile.updated_by = actor
            profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
        AuditLog.record(
            actor, 'Trust deposit reversed (NSF)', 'TrustDeposit', deposit.pk,
            f'{transaction_file.file_number}: reversal payout #{payout.pk} for '
            f'{payout.amount_cents} cents. Reason: {reason}',
        )
        return payout, False


def reverse_payout(payout, reversal_date=None, actor=None, reason=''):
    """Credit back a posted payout via a reversal deposit, once."""
    _require_admin_actor(actor)
    existing = TrustDeposit.objects.filter(reverses_payout=payout).first()
    if existing is not None:
        return existing, True
    if not payout.is_posted:
        raise ValueError('Only a posted payout can be reversed.')
    reversal_date = reversal_date or timezone.localdate()
    if period_is_locked(reversal_date):
        raise ValueError('That trust period is locked; unlock it with a reason before posting.')
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for the reversal.')
    with transaction.atomic():
        entry = TrustDeposit.objects.create(
            file=payout.file,
            amount_cents=abs(payout.amount_cents),
            date_received=reversal_date,
            date_deposited=reversal_date,
            date_cleared=reversal_date,
            method='other',
            payer=(payout.paid_to or 'Reversal')[:150],
            reference=f'REV-{payout.pk}',
            notes=reason,
            reverses_payout=payout,
            receipt_no=allocate_receipt_number(),
            deposited=True,
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Trust payout reversed', 'TrustPayout', payout.pk,
            f'{payout.file.file_number}: reversal credit #{entry.pk} for '
            f'{entry.amount_cents} cents. Reason: {reason}',
        )
        return entry, False


def close_trust_file(transaction_file, actor=None):
    _require_admin_actor(actor)
    profile = trust_profile_for(transaction_file)
    balance = trust_current_balance_cents(transaction_file)
    if balance != 0:
        raise ValueError(
            f'A trust file can close only at zero balance '
            f'(current balance {format_cad_cents(balance)}).'
        )
    profile.status = 'closed'
    profile.updated_by = actor
    profile.save(update_fields=['status', 'updated_by', 'updated_at'])
    AuditLog.record(
        actor, 'Trust file closed', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number} closed at zero trust balance.',
    )
    return profile


def set_trust_hold(transaction_file, reason, actor=None):
    profile = trust_profile_for(transaction_file)
    profile.status = 'on_hold'
    profile.hold_reason = (reason or '').strip()
    profile.updated_by = actor
    profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
    AuditLog.record(
        actor, 'Trust file placed on hold', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number}: {profile.hold_reason}',
    )
    return profile


def record_non_trust_receipt(transaction_file, *, amount_cents, received_on,
                             source='buyer_commission', reference='', notes='',
                             actor=None):
    """Record money received directly to chequing; never a trust entry."""
    _require_admin_actor(actor)
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a non-trust receipt amount greater than zero.')
    if received_on is None:
        raise ValueError('Enter the date the non-trust money was received.')
    if source not in dict(NonTrustReceipt.SOURCE_CHOICES):
        raise ValueError('Choose a valid non-trust receipt source.')
    with transaction.atomic():
        receipt = NonTrustReceipt.objects.create(
            file=transaction_file,
            source=source,
            amount_cents=amount_cents,
            received_on=received_on,
            reference=(reference or '').strip(),
            notes=(notes or '').strip(),
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Non-trust receipt recorded', 'NonTrustReceipt', receipt.pk,
            f'{transaction_file.file_number}: {amount_cents} cents received outside trust '
            f'({receipt.get_source_display()}).',
        )
        return receipt


# -- reports (all read-only, based on existing trust rows) -----------------

def _date_in_range(value, start, end):
    if value is None:
        return False
    if start and value < start:
        return False
    if end and value > end:
        return False
    return True


def receipts_journal(date_from=None, date_to=None):
    rows = []
    for entry in TrustDeposit.objects.select_related('file').order_by(
        'date_deposited', 'pk',
    ):
        if not entry.is_posted or entry.amount_cents <= 0:
            continue
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        rows.append({
            'date': entry.date_deposited,
            'date_received': entry.date_received,
            'date_cleared': entry.date_cleared,
            'file': entry.file,
            'file_number': entry.file.file_number,
            'receipt_no': entry.receipt_no,
            'payer': entry.payer or '',
            'method': entry.get_method_display(),
            'reference': entry.reference,
            'amount_cents': entry.amount_cents,
            'late': is_late_deposit(entry),
            'deadline': deposit_deadline(entry.date_received),
            'migrated': entry.migrated,
            'kind': 'deposit',
        })
    for entry in TrustBalancePayment.objects.select_related('file').order_by(
        'date_deposited', 'pk',
    ):
        if not entry.is_posted or entry.amount_cents <= 0:
            continue
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        rows.append({
            'date': entry.date_deposited,
            'date_received': entry.date_received,
            'date_cleared': entry.date_cleared,
            'file': entry.file,
            'file_number': entry.file.file_number,
            'receipt_no': entry.receipt_no,
            'payer': entry.payer or entry.received_from or '',
            'method': entry.get_method_display(),
            'reference': entry.reference,
            'amount_cents': entry.amount_cents,
            'late': False,
            'deadline': None,
            'migrated': entry.migrated,
            'kind': 'balance',
        })
    rows.sort(key=lambda row: (row['date'], row['file_number'], row['kind']))
    return {
        'rows': rows,
        'total_cents': sum(row['amount_cents'] for row in rows),
        'count': len(rows),
        'date_from': date_from,
        'date_to': date_to,
    }


def disbursements_journal(date_from=None, date_to=None):
    rows = []
    payouts = TrustPayout.objects.select_related('file').order_by(
        'reference', 'date_paid', 'pk',
    )
    numeric_refs = []
    for payout in payouts:
        if not payout.is_posted or not _date_in_range(payout.date_paid, date_from, date_to):
            continue
        ref = (payout.reference or '').strip()
        digits = ''.join(ch for ch in ref if ch.isdigit())
        numeric = int(digits) if digits else None
        if numeric is not None:
            numeric_refs.append(numeric)
        rows.append({
            'date': payout.date_paid,
            'date_cleared': payout.date_cleared,
            'file': payout.file,
            'file_number': payout.file.file_number,
            'payee': payout.paid_to,
            'purpose': payout.entry_type,
            'method': payout.get_method_display(),
            'reference': ref,
            'numeric_ref': numeric,
            'amount_cents': abs(payout.amount_cents),
            'migrated': payout.migrated,
            'entry': payout,
        })
    rows.sort(key=lambda row: (
        row['numeric_ref'] if row['numeric_ref'] is not None else 10**18,
        row['reference'], row['date'], row['file_number'],
    ))
    previous_number = None
    for row in rows:
        row['gap_before'] = False
        number = row['numeric_ref']
        if number is not None:
            if previous_number is not None and number - previous_number > 1:
                row['gap_before'] = True
            previous_number = number
    return {
        'rows': rows,
        'total_cents': sum(row['amount_cents'] for row in rows),
        'count': len(rows),
        'gap_count': sum(1 for row in rows if row['gap_before']),
        'gap_note': 'Possible gaps in cheque/reference numbering are flagged for review; a gap is not necessarily an error.',
        'date_from': date_from,
        'date_to': date_to,
    }


def outstanding_items(as_of=None):
    undeposited, uncleared, uncleared_cheques = [], [], []
    for entry in TrustDeposit.objects.select_related('file').order_by('date_received', 'pk'):
        if not entry.is_posted and entry.amount_cents:
            undeposited.append({
                'kind': 'Deposit / cheque', 'entry': entry, 'file': entry.file,
                'date': entry.date_received, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
        elif entry.is_posted and entry.date_cleared is None and entry.amount_cents > 0:
            uncleared.append({
                'kind': 'Deposit', 'entry': entry, 'file': entry.file,
                'date': entry.date_deposited, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
    for entry in TrustBalancePayment.objects.select_related('file').order_by('date_received', 'pk'):
        if not entry.is_posted and entry.amount_cents:
            undeposited.append({
                'kind': 'Balance payment', 'entry': entry, 'file': entry.file,
                'date': entry.date_received, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
        elif entry.is_posted and entry.date_cleared is None and entry.amount_cents > 0:
            uncleared.append({
                'kind': 'Balance payment', 'entry': entry, 'file': entry.file,
                'date': entry.date_deposited, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
    for payout in TrustPayout.objects.select_related('file').order_by('date_paid', 'pk'):
        if payout.is_posted and payout.date_cleared is None:
            uncleared_cheques.append({
                'kind': payout.entry_type, 'entry': payout, 'file': payout.file,
                'date': payout.date_paid, 'amount_cents': abs(payout.amount_cents),
                'reference': payout.reference,
            })
    return {
        'undeposited': undeposited,
        'uncleared_deposits': uncleared,
        'uncleared_payouts': uncleared_cheques,
        'count': len(undeposited) + len(uncleared) + len(uncleared_cheques),
        'as_of': as_of,
    }


def late_deposits(date_from=None, date_to=None):
    rows = []
    for entry in TrustDeposit.objects.select_related('file').filter(
        date_received__isnull=False, date_deposited__isnull=False,
    ).order_by('date_received', 'pk'):
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        deadline = deposit_deadline(entry.date_received)
        if deadline and entry.date_deposited > deadline:
            rows.append({
                'file': entry.file,
                'file_number': entry.file.file_number,
                'date_received': entry.date_received,
                'deadline': deadline,
                'date_deposited': entry.date_deposited,
                'days_late': (entry.date_deposited - deadline).days,
                'note': entry.notes,
                'amount_cents': entry.amount_cents,
                'entry': entry,
            })
    return {'rows': rows, 'count': len(rows), 'date_from': date_from, 'date_to': date_to}


def stale_balances(days=90, as_of=None):
    as_of = as_of or timezone.localdate()
    cutoff = as_of - timedelta(days=days)
    rows = []
    files = set(
        list(TrustDeposit.objects.filter(date_deposited__isnull=False).values_list('file_id', flat=True))
        + list(TrustPayout.objects.filter(date_paid__isnull=False).values_list('file_id', flat=True))
        + list(TrustBalancePayment.objects.filter(date_deposited__isnull=False).values_list('file_id', flat=True))
    )
    from transactions.models import TransactionFile
    for transaction_file in TransactionFile.objects.filter(
        pk__in=files, review_status='approved',
    ).exclude(status__in=['void', 'cancelled']).select_related('agent'):
        profile = getattr(transaction_file, 'trust_profile', None)
        if profile is not None and profile.status == 'closed':
            continue
        rows_all = trust_transactions(transaction_file, as_of=as_of)
        balance = rows_all[-1]['balance_cents'] if rows_all else 0
        if balance <= 0:
            continue
        last_date = rows_all[-1]['date'] if rows_all else None
        if last_date is not None and last_date <= cutoff:
            rows.append({
                'file': transaction_file,
                'file_number': transaction_file.file_number,
                'address': transaction_file.address,
                'balance_cents': balance,
                'last_activity': last_date,
                'days_inactive': (as_of - last_date).days,
            })
    rows.sort(key=lambda row: (-row['days_inactive'], row['file_number']))
    return {'rows': rows, 'count': len(rows), 'days': days, 'as_of': as_of}


def file_trust_summary(transaction_file):
    from billing.services import billing_sides_summary, billing_totals_summary
    from agents.models import AgentCommissionRecord

    sides = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides)
    trust_rows = trust_transactions(transaction_file)
    profile = getattr(transaction_file, 'trust_profile', None)
    attachments = []
    for deposit in transaction_file.trust_deposits.all():
        if deposit.scan:
            attachments.append({'label': f'Deposit #{deposit.pk}', 'file': deposit.scan})
    for payment in transaction_file.trust_balance_payments.all():
        if payment.scan:
            attachments.append({'label': f'Balance #{payment.pk}', 'file': payment.scan})
    for payout in transaction_file.trust_payouts.all():
        if payout.scan:
            attachments.append({'label': f'Payout #{payout.pk}', 'file': payout.scan})
    agent_payments = [
        {
            'agent': payout.created_by.get_full_name() if payout.created_by else '',
            'amount_cents': payout.amount_cents,
            'date': payout.date_paid,
            'payee': payout.paid_to,
            'from_chequing_note': payout.payment_type == 'agent_payout',
        }
        for payout in transaction_file.trust_payouts.all()
        if payout.payment_type == 'agent_payout'
    ]
    return {
        'file': transaction_file,
        'profile': profile,
        'billing_sides': sides,
        'commission_totals': totals,
        'commission_records': list(
            transaction_file.commission_records.select_related('agent').all()
        ),
        'trust_rows': trust_rows,
        'current_balance_cents': trust_rows[-1]['balance_cents'] if trust_rows else 0,
        'cleared_available_cents': cleared_available_cents(transaction_file),
        'paid_out_cents': sum(
            abs(payout.amount_cents) for payout in transaction_file.trust_payouts.all()
            if payout.is_posted
        ),
        'agent_payments': agent_payments,
        'non_trust_receipts': list(transaction_file.non_trust_receipts.all()),
        'attachments': attachments,
    }


def fiscal_year_bounds(reference_date=None):
    """Trust fiscal year: June 1 to May 31 (separate from cap calendar year)."""
    reference_date = reference_date or timezone.localdate()
    if reference_date.month >= 6:
        start = date(reference_date.year, 6, 1)
    else:
        start = date(reference_date.year - 1, 6, 1)
    end = date(start.year + 1, 5, 31)
    return start, end


def year_end_package(fiscal_year_end=None):
    if fiscal_year_end is None:
        _, fiscal_year_end = fiscal_year_bounds()
    else:
        fiscal_year_end = date(fiscal_year_end.year, 5, 31)
    start = date(fiscal_year_end.year - 1, 6, 1)
    month_ends = []
    year, month = start.year, start.month
    for _ in range(12):
        month_ends.append(date(year, month, monthrange(year, month)[1]))
        month += 1
        if month > 12:
            month = 1
            year += 1
    trial_balances = []
    for month_end in month_ends:
        report = trust_ledger_trial_balance(as_of=month_end)
        trial_balances.append({
            'month_end': month_end,
            'trial_balance': report,
            'total_cents': report['all_total_cents'],
        })
    reconciliations = list(
        QuickBooksReconciliation.objects.filter(
            month_end__gte=start, month_end__lte=fiscal_year_end,
        ).order_by('month_end')
    )
    from transactions.models import TransactionFile
    file_ledgers = []
    file_ids = set(
        list(TrustDeposit.objects.filter(date_deposited__gte=start, date_deposited__lte=fiscal_year_end).values_list('file_id', flat=True))
        + list(TrustPayout.objects.filter(date_paid__gte=start, date_paid__lte=fiscal_year_end).values_list('file_id', flat=True))
        + list(TrustBalancePayment.objects.filter(date_deposited__gte=start, date_deposited__lte=fiscal_year_end).values_list('file_id', flat=True))
    )
    for transaction_file in TransactionFile.objects.filter(pk__in=file_ids).order_by('file_number'):
        file_ledgers.append({
            'file': transaction_file,
            'file_number': transaction_file.file_number,
            'rows': trust_transactions(transaction_file),
        })
    return {
        'fiscal_year_start': start,
        'fiscal_year_end': fiscal_year_end,
        'month_ends': month_ends,
        'trial_balances': trial_balances,
        'receipts': receipts_journal(start, fiscal_year_end),
        'disbursements': disbursements_journal(start, fiscal_year_end),
        'file_ledgers': file_ledgers,
        'reconciliations': reconciliations,
    }


def reconcile_to_quickbooks(transaction_file, as_of_date):
    """Compare one file's trust balance with the external QuickBooks balance.

    Returns a read-only comparison; the portal never claims to synchronise or
    automatically reconcile bank accounts.
    """
    rows = trust_transactions(transaction_file, as_of=as_of_date)
    balance = rows[-1]['balance_cents'] if rows else 0
    return {
        'file': transaction_file,
        'as_of': as_of_date,
        'portal_balance_cents': balance,
        'balance_type': balance_type(balance),
    }
