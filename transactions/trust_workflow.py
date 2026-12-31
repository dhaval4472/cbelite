"""Reviewable expanded trust-module services (client draft Dec 2026).

The established Trust tab workflow keeps working for existing records. These
services add the draft specification's stricter controls behind an explicit
brokerage/accountant/lawyer review flag where required; no service sends money,
issues cheques or communicates with a bank/QuickBooks.
"""
from calendar import monthrange
from datetime import date, timedelta
import hashlib
import json

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from core.money import format_cad_cents, from_cents
from core.models import AuditLog, BusinessConfig
from transactions.models import (
    BusinessHoliday, BusinessHolidayCalendarReview, NonTrustReceipt,
    QuickBooksReconciliation, QuickBooksReconciliationHistory, TransactionFile,
    TrustBalancePayment, TrustDeposit, TrustFileProfile,
    TrustMigrationReview, TrustPeriodLock, TrustPayout, TrustReceiptCounter,
)
from transactions.services import (
    balance_type, outside_brokerage_required_cents, trust_account_report,
    trust_current_balance_cents, trust_entry_payer_display,
    trust_ledger_trial_balance, trust_transactions,
)

LEDGER_FINGERPRINT_VERSION = 2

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
    'listing_brokerage': 'Listing Brokerage',
}


def reviewed_workflow_enabled():
    return BusinessConfig.get_singleton().trust_reviewed_workflow_enabled


def _require_admin_actor(actor):
    if actor is None or getattr(actor, 'role', None) != 'admin':
        raise PermissionError('Only an authorized office administrator may post trust entries.')
    return actor


def _plain_money(cents):
    amount = from_cents(cents)
    if amount < 0:
        return f'-${abs(amount):,.2f}'
    return f'${amount:,.2f}'


def _check_not_future(value, label):
    if value is not None and value > timezone.localdate():
        raise ValueError(f'{label} cannot be in the future.')


def _check_period_unlocked(value):
    if value is not None and period_is_locked(value):
        raise ValueError(
            'That trust period is locked. Unlock it with a reason before posting.'
        )


def actual_portal_trust_balance_cents(as_of_date):
    """Authoritative brokerage-wide portal trust balance as of a date.

    Uses the same all-files total as the trial balance, with no search or
    display filters. Pending transactions, non-trust receipts and future
    transactions are excluded by the underlying trust ledger calculation.
    """
    if as_of_date is None:
        return 0
    return trust_ledger_trial_balance(as_of=as_of_date)['all_total_cents']


def historical_clearance_value(clearance_date, as_of_date):
    """Date-aware representation of clearance metadata for historical snapshots.

    A clearance recorded after the selected as-of date is represented as
    uncleared (blank) for that earlier date. A clearance on or before the
    as-of date is represented by its ISO date. This shared helper is used for
    deposits, balance payments and payouts so later legitimate banking activity
    cannot invalidate an earlier reconciliation.
    """
    if clearance_date is None:
        return ''
    if as_of_date is not None and clearance_date > as_of_date:
        return ''
    return clearance_date.isoformat()


def ledger_fingerprint(as_of_date):
    """Deterministic, date-aware revision fingerprint of the trust ledger.

    Includes every posted trust entry dated on or before ``as_of_date`` (and
    legacy accepted trust records still used by the trial balance). Offsetting
    entries, reversals, NSF adjustments and in-period clearance changes alter
    the fingerprint. Clearance dates after ``as_of_date`` are normalized to
    uncleared so later banking activity does not change an earlier snapshot.
    Entries dated after ``as_of_date`` are excluded, as are non-financial
    profile changes and non-trust receipts.
    """
    if as_of_date is None:
        return ''
    from transactions.models import TransactionFile

    def iso(value):
        return value.isoformat() if value is not None else ''

    def clearance(value):
        return historical_clearance_value(value, as_of_date)

    deposit_rows = []
    for row in TrustDeposit.objects.exclude(
        file__status='void',
    ).filter(
        date_deposited__isnull=False,
        date_deposited__lte=as_of_date,
    ).exclude(amount_cents__isnull=True).exclude(amount_cents=0).order_by('pk').values_list(
        'pk', 'file_id', 'amount_cents', 'date_received', 'date_deposited',
        'date_cleared', 'cheque_date', 'payer', 'method', 'reference',
        'receipt_no', 'migrated', 'reverses_payout_id', 'notes',
    ):
        deposit_rows.append([
            row[0], row[1], row[2], iso(row[3]), iso(row[4]), clearance(row[5]),
            iso(row[6]), row[7] or '', row[8] or '', row[9] or '',
            row[10], bool(row[11]), row[12], row[13] or '',
        ])
    balance_rows = []
    for row in TrustBalancePayment.objects.exclude(
        file__status='void',
    ).filter(
        date_deposited__isnull=False,
        date_deposited__lte=as_of_date,
    ).exclude(amount_cents__isnull=True).exclude(amount_cents=0).order_by('pk').values_list(
        'pk', 'file_id', 'amount_cents', 'received_from', 'date_received',
        'date_deposited', 'date_cleared', 'cheque_date', 'payer', 'method',
        'reference', 'receipt_no', 'migrated', 'reverses_payout_id', 'notes',
    ):
        balance_rows.append([
            row[0], row[1], row[2], row[3] or '', iso(row[4]), iso(row[5]),
            clearance(row[6]), iso(row[7]), row[8] or '', row[9] or '',
            row[10] or '', row[11], bool(row[12]), row[13], row[14] or '',
        ])
    payout_rows = []
    for row in TrustPayout.objects.exclude(
        file__status='void',
    ).filter(
        date_paid__isnull=False,
        date_paid__lte=as_of_date,
    ).exclude(amount_cents__isnull=True).exclude(amount_cents=0).order_by('pk').values_list(
        'pk', 'file_id', 'payment_type', 'side', 'amount_cents', 'paid_to',
        'date_paid', 'cheque_date', 'date_cleared', 'reference', 'method',
        'notes', 'migrated', 'reverses_deposit_id',
        'reverses_balance_payment_id', 'refund_of_deposit_id',
    ):
        payout_rows.append([
            row[0], row[1], row[2] or '', row[3] or '', row[4],
            row[5] or '', iso(row[6]), iso(row[7]), clearance(row[8]),
            row[9] or '', row[10] or '', row[11] or '', bool(row[12]),
            row[13], row[14], row[15],
        ])
    # Legacy accepted trust fields remain part of the trial balance when a file
    # has no deposit rows. Include them so changes are detected there too.
    legacy_rows = []
    for row in TransactionFile.objects.exclude(
        status='void',
    ).filter(
        trust_deposits__isnull=True,
        trust_balance_cents__gt=0,
        date_cheque_deposited__isnull=False,
        date_cheque_deposited__lte=as_of_date,
    ).order_by('pk').values_list(
        'pk', 'trust_balance_cents', 'date_cheque_received',
        'date_cheque_deposited',
    ):
        legacy_rows.append([
            row[0], row[1], iso(row[2]), iso(row[3]),
        ])
    payload = {
        'version': LEDGER_FINGERPRINT_VERSION,
        'as_of': as_of_date.isoformat(),
        'deposits': deposit_rows,
        'balance_payments': balance_rows,
        'payouts': payout_rows,
        'legacy': legacy_rows,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def holiday_calendar_revision():
    """Deterministic revision of confirmed business holiday dates."""
    rows = []
    for holiday in BusinessHoliday.objects.filter(confirmed=True).order_by('date', 'pk'):
        rows.append([
            holiday.date.isoformat(),
            holiday.observed_date.isoformat() if holiday.observed_date else '',
            holiday.name or '',
        ])
    raw = json.dumps(rows, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def deadline_context(source_date):
    """Deadline plus the holiday-calendar context used when it was calculated."""
    return {
        'deadline': deposit_deadline(source_date),
        'source_date': source_date,
        'holiday_revision': holiday_calendar_revision(),
        'calculated_at': timezone.now(),
    }


def entry_deadline_info(entry):
    """Return preserved deadline metadata, or an explicitly marked inferred one."""
    corrected = getattr(entry, 'deadline_corrected_date', None)
    recorded = getattr(entry, 'deadline_date', None)
    if corrected is not None:
        return {
            'deadline': corrected,
            'original_deadline': recorded,
            'basis': 'Corrected',
            'source_date': getattr(entry, 'deadline_source_date', None)
            or getattr(entry, 'date_received', None),
            'holiday_revision': getattr(entry, 'deadline_holiday_revision', ''),
        }
    if recorded is not None:
        return {
            'deadline': recorded,
            'original_deadline': recorded,
            'basis': 'Recorded',
            'source_date': getattr(entry, 'deadline_source_date', None)
            or getattr(entry, 'date_received', None),
            'holiday_revision': getattr(entry, 'deadline_holiday_revision', ''),
        }
    source = getattr(entry, 'date_received', None)
    return {
        'deadline': deposit_deadline(source),
        'original_deadline': None,
        'basis': 'Inferred (legacy)',
        'source_date': source,
        'holiday_revision': '',
    }


def correct_deadline(target, *, corrected_date, reason, actor=None):
    """Record an authorized, audited historical deadline correction.

    The original calculated deadline is never overwritten; the corrected date
    is stored separately and shown beside it.
    """
    _require_admin_actor(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason for correcting the historical deadline.')
    if corrected_date is None:
        raise ValueError('Enter the corrected deadline date.')
    now = timezone.now()
    is_profile = isinstance(target, TrustFileProfile)
    if is_profile:
        original = target.listing_transfer_deadline
        target.listing_transfer_deadline_corrected_date = corrected_date
        target.listing_transfer_deadline_correction_reason = reason
        target.listing_transfer_deadline_corrected_by = actor
        target.listing_transfer_deadline_corrected_at = now
        target.save(update_fields=[
            'listing_transfer_deadline_corrected_date',
            'listing_transfer_deadline_correction_reason',
            'listing_transfer_deadline_corrected_by',
            'listing_transfer_deadline_corrected_at',
        ])
        audit_object_type = 'TrustFileProfile'
        summary = (
            f'Listing transfer deadline corrected: original '
            f'{original or "not recorded"}, corrected {corrected_date}. '
            f'Reason: {reason}'
        )
    else:
        original = getattr(target, 'deadline_date', None)
        target.deadline_corrected_date = corrected_date
        target.deadline_correction_reason = reason
        target.deadline_corrected_by = actor
        target.deadline_corrected_at = now
        target.save(update_fields=[
            'deadline_corrected_date', 'deadline_correction_reason',
            'deadline_corrected_by', 'deadline_corrected_at',
        ])
        audit_object_type = type(target).__name__
        summary = (
            f'Deadline corrected for entry #{target.pk}: original '
            f'{original or "not recorded (inferred)"}, corrected {corrected_date}. '
            f'Reason: {reason}'
        )
    AuditLog.record(
        actor, 'Trust deadline corrected', audit_object_type, target.pk, summary,
    )
    return target


def reconciliation_configuration_warnings():
    config = BusinessConfig.get_singleton()
    if config.trust_reconciliation_evidence_required:
        return []
    return [
        'Configuration warning: monthly reconciliation supporting-document '
        'enforcement is marked disabled, but the approved workflow requires '
        'evidence. Reconciliation completion and period locking still require '
        'an attached supporting document.'
    ]


def _later_period_block_reason(value, *, action='posting'):
    """Block backdated postings/clearances altering a later protected period."""
    if value is None:
        return ''
    target_month_end = _month_end(value)
    later_lock = TrustPeriodLock.objects.filter(
        month_end__gt=target_month_end, unlocked_at__isnull=True,
    ).order_by('month_end').first()
    if later_lock is not None:
        if action == 'clearance':
            return (
                'This clearance date would change the financial records of the '
                f'locked accounting period ending {later_lock.month_end:%B %d, %Y}. '
                'Unlock the affected period with a reason before recording this '
                'historical clearance.'
            )
        return (
            f'This posting is in an earlier accounting period than the locked '
            f'period ending {later_lock.month_end:%B %d, %Y}. Reopen the later '
            'period before posting a backdated entry.'
        )
    for recon in QuickBooksReconciliation.objects.filter(
        month_end__gt=target_month_end,
    ).order_by('month_end'):
        if (
            recon.trust_account_balance_cents is None
            or recon.trial_balance_cents is None
            or recon.requires_review
        ):
            continue
        actual = actual_portal_trust_balance_cents(recon.month_end)
        current_fingerprint = ledger_fingerprint(recon.month_end)
        status = recon.status_for(actual, current_fingerprint)
        if status in {'Reconciled', 'Supporting Document Required'} and \
                actual == recon.trust_account_balance_cents:
            if action == 'clearance':
                return (
                    'This clearance date would change the reconciled accounting '
                    f'period ending {recon.month_end:%B %d, %Y}. Complete a renewed '
                    'reconciliation review before recording this historical clearance.'
                )
            return (
                f'This posting would change the reconciled accounting period '
                f'ending {recon.month_end:%B %d, %Y}. Complete a renewed '
                'reconciliation review before posting a backdated entry.'
            )
    return ''


def _check_posting_period(value):
    _check_period_unlocked(value)
    reason = _later_period_block_reason(value)
    if reason:
        raise ValueError(reason)


def _check_clearance_period(value):
    """Accounting-period protection shared by every clearance operation."""
    _check_period_unlocked(value)
    reason = _later_period_block_reason(value, action='clearance')
    if reason:
        raise ValueError(reason)


def _check_profile_open(profile, *, action='posting'):
    if profile.status == 'on_hold':
        reason = f' Reason: {profile.hold_reason}' if profile.hold_reason else ''
        raise ValueError(
            f'This trust file is on hold; ordinary {action} is blocked until '
            f'a reason-required hold release is recorded.{reason}'
        )
    if profile.status == 'closed':
        raise ValueError(
            f'This trust file is closed; {action} is not allowed until the trust '
            'file is reopened by an authorized administrator.'
        )


def _date_ordered_dates(date_received, date_deposited, date_cleared, *,
                        cheque_date=None, label='deposit'):
    if date_deposited and date_received and date_deposited < date_received:
        raise ValueError(f'Date deposited cannot be earlier than date received.')
    if date_cleared and not date_deposited:
        raise ValueError('Enter the deposit date before recording a clearance date.')
    if date_cleared and date_deposited and date_cleared < date_deposited:
        raise ValueError('Date cleared cannot be earlier than date deposited.')
    if cheque_date and date_received and date_deposited and cheque_date > date_received \
            and date_deposited < cheque_date:
        raise ValueError(
            'A post-dated cheque must remain pending until its cheque date or later.'
        )


def validate_trust_credit_fields(transaction_file, *, amount_cents,
                                 date_received=None, date_deposited=None,
                                 date_cleared=None, cheque_date=None,
                                 payer='', method='', reference='', notes='',
                                 migrated=False, exclude_pk=None, scan=None,
                                 late_proof=None, balance_payment=False):
    """Shared server-side validation for incoming trust credit/adjustment rows."""
    from transactions.services import commission_payout_summary, resale_settlement
    if amount_cents and amount_cents > 0 and resale_settlement(transaction_file):
        if commission_payout_summary(transaction_file)['income_locked']:
            raise ValueError('Trust already matches Billing. No additional receipt is needed.')
    if amount_cents is None or amount_cents == 0:
        raise ValueError('Enter a trust amount greater than zero (or a negative adjustment).')
    if transaction_file_completed(transaction_file):
        raise ValueError(
            'This file is Completed / 100% and locked against financial changes. '
            'Reopen completion with a reason first.'
        )
    if amount_cents < 0 and not (notes or '').strip():
        raise ValueError('Give a reason for the adjustment so the history explains it.')
    _check_not_future(date_received, 'Date received')
    _check_not_future(date_deposited, 'Date deposited')
    _check_not_future(date_cleared, 'Date cleared')
    _date_ordered_dates(
        date_received, date_deposited, date_cleared, cheque_date=cheque_date,
    )
    if date_deposited is not None:
        _check_posting_period(date_deposited)
        profile = trust_profile_for(transaction_file)
        # Genuine incoming receipts may still be recorded while a trust file is
        # on hold so an administrator can resolve an NSF/shortfall. Negative
        # adjustments and closed files remain blocked; withdrawals are blocked
        # by validate_trust_payout_fields().
        if amount_cents > 0 and profile.status == 'on_hold':
            pass
        else:
            _check_profile_open(profile, action='trust posting')
        if transaction_file.status == 'cancelled' and not migrated:
            raise ValueError(
                'New trust deposits are not allowed on a cancelled file; use the '
                'refund/return workflow for remaining trust funds.'
            )
        if transaction_file.deal_type == 'shay_homes' \
                or profile.initial_deposit_held_by_builder:
            # Builder-held funds are not brokerage trust money; only amounts
            # actually received and deposited by the brokerage may be posted.
            pass
        if transaction_file.representation == 'buyer' \
                and (transaction_file.deal_type or 'resale') == 'resale' \
                and not migrated:
            config = BusinessConfig.get_singleton()
            activation = config.buyer_trust_deposit_start_date
            if activation is not None and date_deposited < activation:
                raise ValueError(
                    'Buyer trust deposits are not active until '
                    f'{activation:%B} {activation.day}, {activation.year}.'
                )
        if not balance_payment and is_late_deposit_values(date_received, date_deposited) and not (notes or '').strip():
            raise ValueError('A late deposit needs a note or explanation before saving.')
        if amount_cents > 0 and not migrated:
            allowed_methods = {
                value for value, _ in TrustDeposit._meta.get_field('method').choices
            }
            method = (method or 'cheque').strip()
            if method not in allowed_methods:
                raise ValueError('Choose an approved trust payment method.')
            buyer_resale = (
                transaction_file.representation == 'buyer'
                and (transaction_file.deal_type or 'resale') == 'resale'
            )
            if buyer_resale and method not in {'cheque', 'bank_draft', 'e_transfer'}:
                raise ValueError(
                    'Choose an approved buyer deposit method: Cheque, Bank Draft or E-transfer.'
                )
            if method == 'other' and not (notes or '').strip():
                raise ValueError(
                    'Describe the specifically approved payment method in the notes.'
                )
            if not (payer or '').strip():
                raise ValueError('Enter the payer for the trust deposit.')
            if date_received is None:
                raise ValueError('Enter the date the payment was received.')
            has_scan = bool(scan)
            if not balance_payment and not (reference or '').strip() and method == 'cheque' and not has_scan:
                raise ValueError(
                    'Enter the cheque number, attach a cheque scan, or use another method.'
                )
    if date_cleared is not None:
        _check_clearance_period(date_cleared)
    # A posted negative adjustment must not create a negative historical running balance.
    if date_deposited is not None and amount_cents < 0:
        negative_on, final_balance = ledger_rows_with_candidate(
            transaction_file,
            {'date': date_deposited, 'kind': 'adjustment_candidate',
             'pk': (exclude_pk or 0) + 10**8, 'signed_cents': amount_cents},
        )
        if negative_on is not None or final_balance < 0:
            raise ValueError(
                'This adjustment would take Current Trust below zero and make the '
                f'historical running trust balance negative on {negative_on or date_deposited}.'
            )
        cleared_error = negative_adjustment_cleared_funds_error(
            transaction_file, date_deposited=date_deposited,
            amount_cents=amount_cents,
        )
        if cleared_error:
            raise ValueError(cleared_error)
    return True


def validate_trust_payout_fields(transaction_file, *, payment_type,
                                 amount_cents, date_paid=None,
                                 date_cleared=None, paid_to='', method='',
                                 reference='', notes='', scan=None,
                                 cheque_date=None, migrated=False,
                                 exclude_pk=None, refund_deposit_id=None,
                                 refund_balance_payment_id=None,
                                 instruction_date=None,
                                 refund_recipient_type=''):
    """Single authoritative validation for every outgoing trust withdrawal."""
    if payment_type in {'agent_payout'}:
        raise ValueError(
            'Agent commissions must be paid from the brokerage chequing account, '
            'not directly from trust.'
        )
    if payment_type in {'other'}:
        raise ValueError(
            'Choose an approved trust payment purpose. Unrestricted other '
            'payments are not allowed.'
        )
    if payment_type not in ALLOWED_PAYOUT_PURPOSES:
        raise ValueError(
            'Choose an approved trust payment purpose. Agent pay is recorded from '
            'chequing, not from trust.'
        )
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a trust payout amount greater than zero.')
    if date_paid is not None:
        _check_not_future(date_paid, 'Date issued / paid')
    if date_cleared is not None:
        _check_not_future(date_cleared, 'Date cleared')
        _check_clearance_period(date_cleared)
        if cheque_date and date_cleared < cheque_date:
            raise ValueError('The recipient deposit cannot precede the cheque date.')
        if date_paid is not None and date_cleared < date_paid:
            raise ValueError('Date cleared cannot be earlier than the date issued.')
    if date_paid is not None:
        _check_posting_period(date_paid)
    profile = trust_profile_for(transaction_file)
    _check_profile_open(profile, action='withdrawals')
    if transaction_file.is_completed:
        raise ValueError(
            'This file is Completed / 100% and locked against financial changes. '
            'Reopen completion with a reason first.'
        )
    if transaction_file.status == 'void':
        raise ValueError('Voided files cannot record trust payments.')
    if transaction_file.status == 'cancelled' and payment_type != 'trust_return':
        raise ValueError(
            'Only a Return Trust payment is allowed on a cancelled file.'
        )
    if payment_type == 'trust_return' and transaction_file.status != 'cancelled':
        raise ValueError('Trust returns are only available on cancelled files.')

    from transactions.services import (
        NEW_HOME_WORKFLOWS, WORKFLOW_BUYER_NEW_HOME, WORKFLOW_BUYER_RESALE,
        listing_brokerage_transfer_applies, payout_applies, transaction_workflow,
    )
    workflow_kind = transaction_workflow(transaction_file)
    deposit_transfer = bool(
        workflow_kind == WORKFLOW_BUYER_RESALE
        and payment_type in {'listing_brokerage', 'seller_lawyer'}
    )
    if workflow_kind == WORKFLOW_BUYER_RESALE \
            and payment_type not in {
                'deposit_refund', 'trust_return',
                'listing_brokerage', 'seller_lawyer',
            }:
        raise ValueError(
            'Buyer Resale files only allow an authorized buyer deposit refund, '
            'deposit transfer or cancellation trust return. Buyer-side '
            'commission is received directly into chequing.'
        )
    if payment_type == 'listing_brokerage' and not deposit_transfer:
        raise ValueError(
            'Deposit transfer to listing brokerage is only available for eligible '
            'Buyer Resale files.'
        )
    if payment_type in {'outside_brokerage', 'brokerage_account', 'seller_lawyer'} \
            and not payout_applies(transaction_file) \
            and not deposit_transfer:
        raise ValueError(
            'The commission settlement workflow does not apply to this transaction.'
        )
    if workflow_kind == 'buyer_shay_restricted':
        raise ValueError('Buyer-only Shay Homes files do not support trust payouts.')

    if deposit_transfer:
        authorized_names = buyer_deposit_transfer_authorized_names(
            transaction_file, payment_type, profile=profile,
        )
        authorized = authorized_buyer_deposit_transfer_name(
            transaction_file, payment_type, profile=profile,
        )
        if not authorized_names or not authorized:
            if payment_type == 'listing_brokerage':
                raise ValueError('Please add the Listing Brokerage in Contacts.')
            raise ValueError("Please add the Seller's Lawyer in Contacts.")
        if not (paid_to or '').strip():
            raise ValueError('Enter the recipient.')
        if (paid_to or '').strip().casefold() not in authorized_names:
            if payment_type == 'listing_brokerage':
                raise ValueError(
                    'The recipient details are no longer current. Choose the '
                    f'authorized Listing Brokerage recipient: {authorized}.'
                )
            raise ValueError(
                'The recipient details are no longer current. Choose the '
                f"authorized Seller's Lawyer recipient: {authorized}."
            )

    if date_paid is not None:
        # Payee, reference and issued-date checks apply to posted outgoing money.
        available = cleared_available_cents(transaction_file, as_of=date_paid)

        if deposit_transfer:
            if not listing_brokerage_transfer_applies(transaction_file):
                raise ValueError(
                    'Deposit transfer is only available for eligible Buyer Resale files.'
                )
            acceptance = profile.acceptance_date
            if acceptance is None:
                raise ValueError(
                    'Record the offer acceptance date before transferring the buyer deposit.'
                )
            if acceptance > timezone.localdate():
                raise ValueError(
                    'The offer acceptance date cannot be in the future.'
                )
            if date_paid < acceptance:
                raise ValueError(
                    'The payment issue date cannot be earlier than the offer acceptance date.'
                )
            transfer_figures = buyer_deposit_transfer_figures(
                transaction_file, as_of=date_paid,
            )
            if transfer_figures['cleared_buyer_deposit_cents'] <= 0:
                raise ValueError('Buyer deposit has not cleared.')
            available_to_transfer = transfer_figures['remaining_transferable_cents']
            if amount_cents > available_to_transfer:
                raise ValueError(
                    'The transfer exceeds the remaining transferable buyer deposit. '
                    f'Available buyer deposit for transfer: {_plain_money(available_to_transfer)}.'
                )

        if not (paid_to or '').strip():
            raise ValueError('Enter the payee.')
        if not migrated and not (reference or '').strip():
            raise ValueError('Enter the cheque or electronic transfer reference.')

        # Deposit-specific refund eligibility, recipient authority and caps.
        if payment_type in {'deposit_refund', 'trust_return'}:
            payee = (paid_to or '').strip()
            legacy_cancelled_return = is_legacy_cancelled_trust_return(
                transaction_file, payment_type=payment_type, payee=payee,
                date_paid=date_paid, exclude_payout_id=exclude_pk,
            )
            if not legacy_cancelled_return:
                plan_refund_sources(
                    transaction_file, payee=payee, amount_cents=amount_cents,
                    date_paid=date_paid, profile=profile, scan=scan,
                    deposit_id=refund_deposit_id,
                    balance_payment_id=refund_balance_payment_id,
                    exclude_payout_id=exclude_pk,
                )
            if amount_cents > available:
                raise ValueError('Refunds may be paid only from cleared funds.')

        current_balance = trust_current_balance_cents(transaction_file)
        if amount_cents > current_balance:
            if amount_cents > available:
                raise ValueError(
                    'The payment is more than Current Trust '
                    f'({format_cad_cents(current_balance)}) and exceeds cleared '
                    f'available funds ({format_cad_cents(available)} available). '
                    "Another file's money can never cover this payout."
                )
            raise ValueError(
                'The payment is more than Current Trust. Another file\'s money '
                'can never cover this payout.'
            )
        if amount_cents > available:
            raise ValueError(
                'Payouts are limited to cleared available funds less issued '
                f'payouts ({format_cad_cents(available)} available).'
            )
        timeline_error = cleared_available_timeline_error(
            transaction_file, date_paid=date_paid, amount_cents=amount_cents,
        )
        if timeline_error:
            raise ValueError(timeline_error)
        negative_on, final_balance = ledger_rows_with_candidate(
            transaction_file,
            {'date': date_paid, 'kind': 'payout_candidate',
             'pk': (exclude_pk or 0) + 10**8,
             'signed_cents': -abs(amount_cents)},
        )
        if negative_on is not None or final_balance < 0:
            raise ValueError(
                'This backdated payout would make the running trust balance negative '
                f'on {negative_on or date_paid}. It was not posted.'
            )

        # Commission payout sequencing and excess/shortfall restrictions.
        summary = None
        if payment_type in {'outside_brokerage', 'brokerage_account', 'seller_lawyer'} \
                and not deposit_transfer:
            from transactions.services import commission_payout_summary
            summary = commission_payout_summary(transaction_file)
            if summary['resale'] and payment_type in {'outside_brokerage', 'brokerage_account'}:
                if not summary['started']:
                    raise ValueError('Start the commission payout from matched, cleared trust first.')
                from transactions.services import _active_posted_payouts
                if any(row.date_cleared and row.date_cleared > date_paid
                       for row in _active_posted_payouts(transaction_file)
                       if row.method == 'cheque' and row.payment_type in {'seller_lawyer', 'outside_brokerage'}):
                    raise ValueError('Payment cannot precede confirmation of the previous cheque deposit.')
            if summary['waiting_cheque']:
                raise ValueError('Confirm the recipient deposited the outstanding cheque first.')
            if payment_type == 'outside_brokerage':
                if (summary['resale'] and summary['started'] and (method or 'cheque') == 'cheque'
                        and amount_cents < summary['outside_remaining_cents']):
                    raise ValueError('Enter the exact remaining outside brokerage amount including GST.')
                if summary['started'] and summary['stale_reason']:
                    raise ValueError(
                        'The payout is flagged for review. Recalculate it before '
                        'recording another payment.'
                    )
                if summary['complete'] and amount_cents > max(
                    summary['outside_required_cents'] - summary['outside_paid_cents'], 0,
                ):
                    raise ValueError(
                        'The outside brokerage payment cannot be more than the '
                        'remaining amount payable.'
                    )
            elif payment_type == 'brokerage_account':
                if summary['outside_remaining_cents'] > 0:
                    raise ValueError(
                        'The outside brokerage share must be recorded as paid before '
                        'transferring the brokerage share from trust.'
                    )
                if summary['started'] and summary['stale_reason']:
                    raise ValueError(
                        'The payout is flagged for review. Recalculate it before '
                        'recording another payment.'
                    )
                if workflow_kind == WORKFLOW_BUYER_NEW_HOME:
                    from transactions.services import buyer_new_home_commission_figures
                    figures = buyer_new_home_commission_figures(
                        transaction_file,
                        expected_cents=summary['expected_cents'],
                        outside_required_cents=summary['outside_required_cents'],
                        as_of=date_paid,
                    )
                    if amount_cents > figures['eligible_cleared_remaining_cents']:
                        raise ValueError(
                            'Only eligible cleared builder commission can be '
                            'transferred. Available to transfer: '
                            f"{_plain_money(figures['eligible_cleared_remaining_cents'])}."
                        )
            elif payment_type == 'seller_lawyer':
                if not summary['applies']:
                    raise ValueError(
                        'An excess return payment is only available on an applicable '
                        'commission settlement file.'
                    )
                if summary['started']:
                    raise ValueError(
                        'The commission payout has already started. Record any further '
                        'payment as a reviewed correction instead.'
                    )
                if summary['status'] != 'excess':
                    raise ValueError(
                        "The excess return payment is only offered while Current Trust "
                        'is more than the expected total.'
                    )
                if workflow_kind in NEW_HOME_WORKFLOWS:
                    authorized_names = builder_lawyer_authorized_names(
                        transaction_file,
                    )
                    if not authorized_names:
                        raise ValueError(
                            "Please add the builder's lawyer under the Contacts tab "
                            'before recording an excess return.'
                        )
                    if (paid_to or '').strip().casefold() not in authorized_names:
                        authorized_display = (
                            authorized_builder_lawyer_name(transaction_file)
                            or 'the linked Builder\'s Lawyer contact'
                        )
                        raise ValueError(
                            'The excess return recipient must be the authorized '
                            f"builder's lawyer from the transaction Contacts tab "
                            f'({authorized_display}).'
                        )
                if amount_cents > summary['excess_cents']:
                    raise ValueError(
                        'The excess return cannot exceed the authorized excess amount '
                        f'({format_cad_cents(summary["excess_cents"])}).'
                    )

        # Prevent duplicate posted submissions of the same payment.
        duplicate_qs = TrustPayout.objects.filter(
            file=transaction_file,
            payment_type=payment_type,
            amount_cents=amount_cents,
            date_paid=date_paid,
            paid_to__iexact=(paid_to or '').strip(),
            reference__iexact=(reference or '').strip(),
            reverses_deposit__isnull=True,
            reverses_balance_payment__isnull=True,
        )
        if exclude_pk:
            duplicate_qs = duplicate_qs.exclude(pk=exclude_pk)
        if duplicate_qs.exists():
            raise ValueError(
                'A matching trust payment was already recorded. This looks like a '
                'duplicate submission; no second payment was posted.'
            )
    if date_paid is not None:
        # Ordinary outgoing trust withdrawals are cheque or recorded
        # electronic transfer only. Historical migrated rows keep their stored
        # method; internal reversals are created directly by reversal services.
        allowed_methods = {
            'cheque', 'e_transfer', 'direct_transfer', 'wire_transfer', 'eft',
        }
        method = (method or 'cheque').strip()
        if method not in allowed_methods and not migrated:
            if method == 'money_order':
                raise ValueError(
                    'Money orders are not an approved outgoing Trust withdrawal method. '
                    'Use cheque or a recorded electronic transfer.'
                )
            if method == 'other':
                raise ValueError(
                    'Unrestricted "Other" is not an approved outgoing Trust withdrawal method. '
                    'Use cheque or a recorded electronic transfer.'
                )
            raise ValueError('Choose an approved outgoing Trust payment method.')
    return True


def _link_has_snapshot_identity(link):
    """Whether this file-contact link carries its own effective identity.

    A file-specific edit updates the FileContact snapshot while leaving the
    reusable address-book Contact unchanged. The snapshot is therefore the
    single source of truth for the current file once any identity is captured.
    """
    return any(
        (getattr(link, field_name, '') or '').strip()
        for field_name in (
            'snapshot_first_name', 'snapshot_last_name', 'snapshot_company',
        )
    )


def _file_contact_variants(link):
    """Accepted name forms for the current effective contact on this file."""
    names = set()
    if _link_has_snapshot_identity(link):
        first = (link.snapshot_first_name or '').strip()
        last = (link.snapshot_last_name or '').strip()
        person = f'{first} {last}'.strip()
        company = (link.snapshot_company or '').strip()
        display = (
            f'{person} ({company})' if person and company
            else (person or company or (link.snapshot_display_name or '').strip())
        )
        values = (company, display, person, first, last)
    else:
        contact = getattr(link, 'contact', None)
        values = ()
        if contact is not None:
            values = (
                contact.company, contact.display_name,
                f'{contact.first_name} {contact.last_name}'.strip(),
                contact.first_name, contact.last_name,
            )
    for value in values:
        if value and value.strip():
            names.add(value.strip().casefold())
    names.discard('')
    return names


def verified_purchaser_names(transaction_file):
    from contacts.models import FileContact
    names = set()
    for link in FileContact.objects.filter(
        file=transaction_file, role__in=['buyer', 'dual'],
    ).select_related('contact'):
        names.update(_file_contact_variants(link))
    return names


def verified_seller_lawyer_names(transaction_file):
    from contacts.models import FileContact
    names = set()
    for link in FileContact.objects.filter(
        file=transaction_file, role__in=['lawyer_seller', 'lawyer_dual'],
    ).select_related('contact'):
        names.update(_file_contact_variants(link))
    return names


def authorized_builder_lawyer_links(transaction_file):
    """Explicit Builder's Lawyer relationships only; never fall back to seller/buyer lawyers."""
    from contacts.models import FileContact
    return list(
        FileContact.objects.filter(
            file=transaction_file, role='lawyer_builder',
        ).select_related('contact').order_by('-pk')
    )


def builder_lawyer_authorized_names(transaction_file):
    names = set()
    for link in authorized_builder_lawyer_links(transaction_file):
        names.update(_file_contact_variants(link))
    return names


def authorized_builder_lawyer_name(transaction_file):
    """Display name for the explicitly linked Builder's Lawyer contact."""
    for link in authorized_builder_lawyer_links(transaction_file):
        contact = getattr(link, 'contact', None)
        snapshot_person = (
            f'{link.snapshot_first_name} {link.snapshot_last_name}'.strip()
        )
        name = (
            (link.snapshot_company or '').strip()
            or snapshot_person
            or (getattr(contact, 'company', '') or '').strip()
            or (
                f'{getattr(contact, "first_name", "")} '
                f'{getattr(contact, "last_name", "")}'.strip()
            )
            or (getattr(contact, 'display_name', '') or '').strip()
            or (f'Contact #{link.contact_id}' if link.contact_id else '')
        ).strip()
        if name:
            return name
    return ''


def _refund_source_payer(kind, entry):
    if kind == 'deposit':
        return (entry.payer or '').strip()
    return (entry.payer or entry.received_from or '').strip()


def _refund_payout_bundle(transaction_file, *, exclude_payout_id=None):
    """Existing refund payouts with allocation rows and reversal dates."""
    from transactions.models import TrustPayout
    payouts = TrustPayout.objects.filter(
        file=transaction_file,
        payment_type__in=['deposit_refund', 'trust_return'],
        date_paid__isnull=False,
        amount_cents__isnull=False,
    ).exclude(is_void=True).prefetch_related('refund_allocations').order_by(
        'date_paid', 'pk',
    )
    if exclude_payout_id:
        payouts = payouts.exclude(pk=exclude_payout_id)
    bundle = []
    for payout in payouts:
        bundle.append({
            'payout': payout,
            'allocations': list(payout.refund_allocations.all()),
            'reversal_date': payout_reversal_date(payout),
        })
    return bundle


def _source_allocation_for_bundle(source, item):
    """Amount of one refund payout allocated to this exact source record."""
    entry = source['entry']
    allocations = item.get('allocations') or []
    payout = item['payout']
    if allocations:
        total = 0
        for allocation in allocations:
            if source['kind'] == 'deposit' \
                    and allocation.deposit_id == entry.pk:
                total += allocation.amount_cents or 0
            elif source['kind'] == 'balance' \
                    and allocation.balance_payment_id == entry.pk:
                total += allocation.amount_cents or 0
        return total
    # Legacy linked refund without an allocation row.
    if source['kind'] == 'deposit' and payout.refund_of_deposit_id == entry.pk:
        return abs(payout.amount_cents or 0)
    if source['kind'] == 'balance' and payout.refund_of_balance_payment_id == entry.pk:
        return abs(payout.amount_cents or 0)
    return 0


def _refund_allocated_to_source(source, *, as_of=None, exclude_payout_id=None,
                                bundle=None):
    """Active allocations to this source as of a reporting date.

    Historical reporting considers only allocations effective by ``as_of`` and
    restores an allocation once its linked reversal is effective. New-refund
    authorization separately uses the full timeline check below so a later
    existing refund cannot be ignored by a backdated request.
    """
    if bundle is None:
        bundle = _refund_payout_bundle(
            source['file'], exclude_payout_id=exclude_payout_id,
        )
    total = 0
    for item in bundle:
        amount = _source_allocation_for_bundle(source, item)
        if amount <= 0:
            continue
        payout = item['payout']
        if as_of is not None and payout.date_paid and payout.date_paid > as_of:
            continue
        reversal_date = item.get('reversal_date')
        if reversal_date is not None and (
            as_of is None or reversal_date <= as_of
        ):
            continue
        total += amount
    return total


def _refund_source_reversed_cents(source, *, as_of=None, bundle=None):
    if bundle is None:
        bundle = _refund_payout_bundle(source['file'])
    total = 0
    for item in bundle:
        amount = _source_allocation_for_bundle(source, item)
        if amount <= 0:
            continue
        reversal_date = item.get('reversal_date')
        if reversal_date is None:
            continue
        payout = item['payout']
        if as_of is not None and (
            (payout.date_paid and payout.date_paid > as_of)
            or reversal_date > as_of
        ):
            continue
        total += amount
    return total


def _refund_source_existing_timeline(source, bundle):
    """Build dated allocation deltas and detect any historical over-allocation."""
    deltas = {}
    items = []
    for item in bundle:
        amount = _source_allocation_for_bundle(source, item)
        if amount <= 0:
            continue
        payout = item['payout']
        if not payout.date_paid:
            continue
        reversal_date = item.get('reversal_date')
        deltas[payout.date_paid] = deltas.get(payout.date_paid, 0) + amount
        if reversal_date is not None:
            deltas[reversal_date] = deltas.get(reversal_date, 0) - amount
        items.append({
            'amount': amount,
            'date': payout.date_paid,
            'reversal_date': reversal_date,
            'payout': payout,
        })
    running = 0
    over_date = None
    over_amount = None
    for event_date in sorted(deltas):
        running += deltas[event_date]
        if running > source['original_cents'] and over_date is None:
            over_date = event_date
            over_amount = running
    return {
        'deltas': deltas,
        'items': items,
        'over_date': over_date,
        'over_amount': over_amount,
    }


def _refund_source_capacity(source, *, date_paid, bundle):
    """Maximum new allocation this source can support on ``date_paid``.

    The proposed refund remains active from ``date_paid`` onward, so every
    later existing allocation (and reversal timeline) is included. Existing
    allocations before the proposed date remain part of the historical peak.
    """
    timeline = _refund_source_existing_timeline(source, bundle)
    deltas = dict(timeline['deltas'])
    dates = sorted(set(deltas) | {date_paid})
    running = 0
    max_after = None
    for event_date in dates:
        running += deltas.get(event_date, 0)
        if event_date >= date_paid:
            max_after = running if max_after is None else max(max_after, running)
    original = source['original_cents']
    capacity = max(0, original - (max_after or 0))
    return {
        'capacity_cents': capacity,
        'over_date': timeline['over_date'],
        'over_amount': timeline['over_amount'],
        'items': timeline['items'],
        'active_items': [
            item for item in timeline['items']
            if item['date'] <= date_paid < (item['reversal_date'] or date.max)
        ],
        'later_items': [
            item for item in timeline['items']
            if item['date'] > date_paid
            and not (
                item['reversal_date'] is not None
                and item['reversal_date'] <= date_paid
            )
        ],
    }


def _refund_capacity_error(source, payee, amount_cents, capacity_state):
    """Readable explanation for a source-specific refund over-allocation."""
    if capacity_state['over_date'] is not None:
        return (
            'This original deposit has a historical refund over-allocation on '
            f'{capacity_state["over_date"]:%B} {capacity_state["over_date"].day}, '
            f'{capacity_state["over_date"].year} and requires administrator review '
            'before another refund.'
        )
    capacity = capacity_state['capacity_cents']
    if amount_cents > capacity:
        blocking = capacity_state.get('active_items') or []
        if capacity <= 0 and blocking:
            first = max(blocking, key=lambda item: item['date'])
            message = (
                'This deposit has already been fully refunded. A refund dated '
                f'{first["date"]:%B} {first["date"].day}, {first["date"].year} '
                'is recorded against this receipt.'
            )
            if first.get('reversal_date'):
                message += (
                    ' Its reversal is effective '
                    f'{first["reversal_date"]:%B} {first["reversal_date"].day}, '
                    f'{first["reversal_date"].year}; a replacement refund cannot '
                    'overlap the original refund period.'
                )
            return message
        if capacity <= 0 and capacity_state.get('later_items'):
            later = min(capacity_state['later_items'], key=lambda item: item['date'])
            return (
                'This deposit has already been fully refunded. A refund dated '
                f'{later["date"]:%B} {later["date"].day}, {later["date"].year} '
                'is recorded against this receipt. No additional refundable amount '
                'is available at this effective date.'
            )
        if capacity <= 0:
            return (
                f'Refund exceeds the original refundable amount for {payee} '
                '(no remaining refundable balance).'
            )
        return (
            f'Refund exceeds the original refundable amount for {payee} '
            f'({format_cad_cents(capacity)} remaining).'
        )
    return ''


def _all_refund_sources(transaction_file, *, as_of=None, exclude_payout_id=None,
                        refund_bundle=None):
    bundle = (
        refund_bundle if refund_bundle is not None
        else _refund_payout_bundle(
            transaction_file, exclude_payout_id=exclude_payout_id,
        )
    )
    sources = []
    for deposit in transaction_file.trust_deposits.order_by('date_deposited', 'pk'):
        if deposit.is_void or not deposit.is_posted or (deposit.amount_cents or 0) <= 0:
            continue
        if deposit.reverses_payout_id:
            # A payout reversal credit restores the ledger/available funds but is
            # not a new original depositor refund source.
            continue
        if as_of is not None and deposit.date_deposited and deposit.date_deposited > as_of:
            continue
        reversed_flag = deposit_reversed_as_of(deposit, as_of)
        cleared = bool(
            deposit.date_cleared and (as_of is None or deposit.date_cleared <= as_of)
        )
        source = {
            'kind': 'deposit', 'entry': deposit, 'file': transaction_file,
            'payer': _refund_source_payer('deposit', deposit),
            'original_cents': deposit.amount_cents,
            'receipt_no': deposit.receipt_no,
            'date_deposited': deposit.date_deposited,
            'date_cleared': deposit.date_cleared,
            'reversed': reversed_flag,
            'cleared': cleared,
        }
        source['refunded_cents'] = _refund_allocated_to_source(
            source, as_of=as_of, bundle=bundle,
        )
        source['reversed_cents'] = _refund_source_reversed_cents(
            source, as_of=as_of, bundle=bundle,
        )
        timeline = _refund_source_existing_timeline(source, bundle)
        source['overallocated_on'] = timeline['over_date']
        source['remaining_cents'] = max(
            0, deposit.amount_cents - source['refunded_cents'],
        )
        source['eligible'] = bool(
            cleared and not reversed_flag and source['remaining_cents'] > 0
            and timeline['over_date'] is None
        )
        sources.append(source)
    for payment in transaction_file.trust_balance_payments.order_by('date_deposited', 'pk'):
        if payment.is_void or not payment.is_posted or (payment.amount_cents or 0) <= 0:
            continue
        if payment.reverses_payout_id:
            continue
        if as_of is not None and payment.date_deposited and payment.date_deposited > as_of:
            continue
        reversed_flag = balance_payment_reversed_as_of(payment, as_of)
        cleared = bool(
            payment.date_cleared and (as_of is None or payment.date_cleared <= as_of)
        )
        source = {
            'kind': 'balance', 'entry': payment, 'file': transaction_file,
            'payer': _refund_source_payer('balance', payment),
            'original_cents': payment.amount_cents,
            'receipt_no': payment.receipt_no,
            'date_deposited': payment.date_deposited,
            'date_cleared': payment.date_cleared,
            'reversed': reversed_flag,
            'cleared': cleared,
        }
        source['refunded_cents'] = _refund_allocated_to_source(
            source, as_of=as_of, bundle=bundle,
        )
        source['reversed_cents'] = _refund_source_reversed_cents(
            source, as_of=as_of, bundle=bundle,
        )
        timeline = _refund_source_existing_timeline(source, bundle)
        source['overallocated_on'] = timeline['over_date']
        source['remaining_cents'] = max(
            0, payment.amount_cents - source['refunded_cents'],
        )
        source['eligible'] = bool(
            cleared and not reversed_flag and source['remaining_cents'] > 0
            and timeline['over_date'] is None
        )
        sources.append(source)
    return sources


def plan_refund_sources(transaction_file, *, payee, amount_cents, date_paid,
                        profile, scan=None, deposit_id=None,
                        balance_payment_id=None, exclude_payout_id=None):
    """Validate deposit-specific refund eligibility and return an allocation plan.

    Authorization is timeline-safe: every existing refund allocation is
    considered, including later-dated allocations the proposed backdated
    refund would overlap, unless its linked reversal is effective by the
    proposed date. Several matching source receipts require explicit source
    selection so one depositor's money is never silently allocated by name.
    """
    payee = (payee or '').strip()
    if not payee:
        raise ValueError('Enter the authorized refund recipient.')
    if deposit_id is not None and balance_payment_id is not None:
        raise ValueError('Choose only one original refund source for this refund.')
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a trust payout amount greater than zero.')
    bundle = _refund_payout_bundle(
        transaction_file, exclude_payout_id=exclude_payout_id,
    )
    sources = _all_refund_sources(
        transaction_file, as_of=date_paid, exclude_payout_id=exclude_payout_id,
        refund_bundle=bundle,
    )
    condition = getattr(profile, 'condition_status', 'subject')
    recipient_type = 'original_depositor'
    firm_sale = condition == 'satisfied'
    purchaser_names = set()
    lawyer_names = set()
    if firm_sale:
        if not scan:
            raise ValueError(
                'Firm-sale refund requires written instructions from the seller\'s '
                'lawyer and an uploaded supporting document.'
            )
        purchaser_names = verified_purchaser_names(transaction_file)
        lawyer_names = verified_seller_lawyer_names(transaction_file)
        if not purchaser_names and not lawyer_names:
            raise ValueError(
                'Firm-sale refund requires a verified purchaser or seller\'s lawyer '
                'contact on the transaction Contacts tab. Add the missing contact '
                'before recording this refund.'
            )
        name_key = payee.casefold()
        if name_key in lawyer_names:
            recipient_type = 'seller_lawyer'
        elif name_key in purchaser_names:
            recipient_type = 'purchaser'
        else:
            raise ValueError(
                'Firm-sale refund recipient must be either a verified purchaser or '
                'the verified seller\'s lawyer from the transaction Contacts tab.'
            )
    else:
        if condition == 'collapsed':
            if not (getattr(profile, 'collapse_confirmed', False)
                    and getattr(profile, 'collapse_document', None)):
                raise ValueError(
                    'Upload and confirm the condition-not-satisfied evidence before '
                    'refunding a collapsed transaction.'
                )
        recipient_type = 'original_depositor'

    # Explicit source selection, if supplied.
    if deposit_id is not None or balance_payment_id is not None:
        if deposit_id is not None:
            source = next(
                (item for item in sources
                 if item['kind'] == 'deposit' and item['entry'].pk == int(deposit_id)),
                None,
            )
            if source is None:
                from transactions.models import TrustDeposit as _TD
                original = _TD.objects.filter(pk=deposit_id).first()
                if original is None or original.file_id != transaction_file.pk:
                    if original is not None:
                        raise ValueError(
                            'Refund source must belong to this transaction file.'
                        )
                    raise ValueError(
                        'Choose an original posted positive deposit on this transaction file.'
                    )
                if original.is_void or not original.is_posted or (original.amount_cents or 0) <= 0:
                    raise ValueError(
                        'Choose an original posted positive deposit on this transaction file.'
                    )
                if original.date_deposited and original.date_deposited > date_paid:
                    raise ValueError(
                        'Refund date cannot be earlier than the original deposit date of '
                        f'{original.date_deposited:%B} {original.date_deposited.day}, '
                        f'{original.date_deposited.year}.'
                    )
                raise ValueError(
                    'Choose an original posted positive deposit on this transaction file.'
                )
        else:
            source = next(
                (item for item in sources
                 if item['kind'] == 'balance' and item['entry'].pk == int(balance_payment_id)),
                None,
            )
            if source is None:
                from transactions.models import TrustBalancePayment as _TB
                original = _TB.objects.filter(pk=balance_payment_id).first()
                if original is None or original.file_id != transaction_file.pk:
                    if original is not None:
                        raise ValueError(
                            'Refund source must belong to this transaction file.'
                        )
                    raise ValueError(
                        'Choose an original posted positive balance payment on this transaction file.'
                    )
                if original.is_void or not original.is_posted or (original.amount_cents or 0) <= 0:
                    raise ValueError(
                        'Choose an original posted positive balance payment on this transaction file.'
                    )
                if original.date_deposited and original.date_deposited > date_paid:
                    raise ValueError(
                        'Refund date cannot be earlier than the original deposit date of '
                        f'{original.date_deposited:%B} {original.date_deposited.day}, '
                        f'{original.date_deposited.year}.'
                    )
                raise ValueError(
                    'Choose an original posted positive balance payment on this transaction file.'
                )
        if not source['cleared']:
            raise ValueError(
                'Refund of an uncleared deposit is not allowed; refunds may be paid '
                'only from cleared funds.'
            )
        if source['reversed']:
            raise ValueError('A returned/NSF deposit cannot be refunded.')
        if not firm_sale and source['payer'].casefold() != payee.casefold():
            raise ValueError(
                'While conditions are not satisfied, a deposit refund can only be '
                'paid to the original depositor.'
            )
        capacity_state = _refund_source_capacity(
            source, date_paid=date_paid, bundle=bundle,
        )
        error = _refund_capacity_error(
            source, payee, amount_cents, capacity_state,
        )
        if error:
            raise ValueError(error)
        candidates = [source]
    else:
        raw_matching = [
            item for item in sources
            if firm_sale or item['payer'].casefold() == payee.casefold()
        ]
        status_eligible = [
            item for item in raw_matching
            if item['cleared'] and not item['reversed']
        ]
        if len(status_eligible) > 1:
            raise ValueError(
                'More than one cleared original deposit matches this refund. '
                'Choose the original refund source receipt explicitly; '
                'refunds are never allocated automatically across multiple sources.'
            )
        candidates = [item for item in status_eligible if item['eligible']]

    if not candidates:
        # Explain whether the failure is uncleared/reversed money or wrong payee.
        raw_matching = [
            item for item in sources
            if firm_sale or item['payer'].casefold() == payee.casefold()
        ]
        if not raw_matching and not firm_sale:
            raise ValueError(
                'While conditions are not satisfied, a deposit refund can only be '
                'paid to the original depositor.'
            )
        if any(item['reversed'] for item in raw_matching):
            raise ValueError('A returned/NSF deposit cannot be refunded.')
        if any(not item['cleared'] for item in raw_matching):
            raise ValueError(
                'Refund of an uncleared deposit is not allowed; refunds may be paid '
                'only from cleared funds.'
            )
        if raw_matching:
            # One matching source may be fully refunded or historically
            # over-allocated; give its exact reason/date.
            for item in raw_matching:
                capacity_state = _refund_source_capacity(
                    item, date_paid=date_paid, bundle=bundle,
                )
                error = _refund_capacity_error(
                    item, payee, amount_cents, capacity_state,
                )
                if error:
                    raise ValueError(error)
            raise ValueError(
                f'Refund exceeds the original refundable amount for {payee} '
                '(no remaining refundable balance).'
            )
        raise ValueError(
            'Refund recipient must match an original depositor with refundable funds.'
        )

    source = candidates[0]
    capacity_state = _refund_source_capacity(
        source, date_paid=date_paid, bundle=bundle,
    )
    error = _refund_capacity_error(
        source, payee, amount_cents, capacity_state,
    )
    if error:
        raise ValueError(error)
    allocation = {
        'kind': source['kind'],
        'deposit': source['entry'] if source['kind'] == 'deposit' else None,
        'balance_payment': source['entry'] if source['kind'] == 'balance' else None,
        'amount_cents': amount_cents,
        'source': source,
    }
    return {'allocations': [allocation], 'recipient_type': recipient_type}


def is_legacy_cancelled_trust_return(transaction_file, *, payment_type, payee,
                                     date_paid, exclude_payout_id=None):
    """Cancelled-file Return Trust without a reliable named source relationship.

    Named original sources are still allocated when the recipient matches one;
    an unnamed historical or client/lawyer return on a cancelled file keeps
    working as an unlinked legacy return rather than guessing a depositor.
    """
    if payment_type != 'trust_return' or transaction_file.status != 'cancelled':
        return False
    if trust_current_balance_cents(transaction_file) <= 0:
        return False
    sources = _all_refund_sources(
        transaction_file, as_of=date_paid, exclude_payout_id=exclude_payout_id,
    )
    if not sources:
        return True
    target = (payee or '').strip().casefold()
    matches = [
        source for source in sources
        if (source.get('payer') or '').strip().casefold() == target
    ]
    return not matches


def refund_plan_for_payment(transaction_file, *, payment_type, payee,
                            amount_cents, date_paid, scan=None,
                            refund_deposit_id=None,
                            refund_balance_payment_id=None,
                            exclude_payout_id=None):
    if payment_type not in {'deposit_refund', 'trust_return'}:
        return None
    profile = trust_profile_for(transaction_file)
    legacy_cancelled_return = is_legacy_cancelled_trust_return(
        transaction_file, payment_type=payment_type, payee=payee,
        date_paid=date_paid, exclude_payout_id=exclude_payout_id,
    )
    if legacy_cancelled_return:
        return None
    return plan_refund_sources(
        transaction_file, payee=payee, amount_cents=amount_cents,
        date_paid=date_paid, profile=profile, scan=scan,
        deposit_id=refund_deposit_id,
        balance_payment_id=refund_balance_payment_id,
        exclude_payout_id=exclude_payout_id,
    )


def create_refund_allocations(payout, plan, actor=None):
    from transactions.models import TrustRefundAllocation
    for allocation in plan.get('allocations', []):
        TrustRefundAllocation.objects.create(
            payout=payout,
            deposit=allocation.get('deposit'),
            balance_payment=allocation.get('balance_payment'),
            amount_cents=allocation['amount_cents'],
            created_by=actor,
        )


def refund_primary_fields(plan):
    allocations = plan.get('allocations', []) if plan else []
    first = allocations[0] if allocations else None
    return {
        'refund_of_deposit': first.get('deposit') if first else None,
        'refund_of_balance_payment': first.get('balance_payment') if first else None,
        'refund_recipient_type': plan.get('recipient_type', '') if plan else '',
    }


def refund_deposit_for_payee(transaction_file, payee):
    """Return the earliest eligible cleared deposit matching a refund payee."""
    target = (payee or '').strip().casefold()
    if not target:
        return None
    for source in _all_refund_sources(transaction_file):
        if source['kind'] == 'deposit' and source['eligible'] \
                and source['payer'].casefold() == target:
            return source['entry']
    return None

def trust_profile_for(transaction_file):
    deal_type = transaction_file.deal_type or 'resale'
    profile, _ = TrustFileProfile.objects.get_or_create(
        file=transaction_file,
        defaults={
            'side': transaction_file.representation,
            'deal_type': deal_type,
            'status': 'open',
            'initial_deposit_held_by_builder': (
                deal_type == 'shay_homes'
                and transaction_file.representation in {'seller', 'dual'}
            ),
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
    """Lock an ended accounting month after a balanced, current reconciliation."""
    _require_admin_actor(actor)
    month_end_value = _month_end(month_end_value)
    today = timezone.localdate()
    if month_end_value >= today:
        raise ValueError('That accounting month has not ended yet.')
    with transaction.atomic():
        existing = TrustPeriodLock.objects.filter(
            month_end=month_end_value, unlocked_at__isnull=True,
        ).first()
        if existing is not None:
            return existing
        recon = QuickBooksReconciliation.objects.select_for_update().filter(
            month_end=month_end_value,
        ).first()
        if recon is not None:
            # Acquire the write transaction before calculating the final ledger
            # revision so a concurrent posting cannot slip in between the
            # reconciliation validation and the lock insert.
            QuickBooksReconciliation.objects.filter(pk=recon.pk).update(
                requires_review=recon.requires_review,
            )
        if recon is None:
            raise ValueError(
                'Complete the QuickBooks reconciliation before locking this accounting period.'
            )
        if recon.trust_account_balance_cents is None:
            raise ValueError(
                'Complete the QuickBooks reconciliation before locking this accounting period.'
            )
        if recon.requires_review:
            raise ValueError(
                'Financial activity or an unlock changed this accounting period since '
                'the previous reconciliation review. Complete a renewed QuickBooks '
                'reconciliation before locking this period.'
            )
        if (
            not recon.ledger_fingerprint
            or recon.ledger_fingerprint_version != LEDGER_FINGERPRINT_VERSION
            or not recon.reviewed_by_id
            or not recon.reviewed_at
            or getattr(recon.reviewed_by, 'role', None) != 'admin'
        ):
            raise ValueError(
                'This reconciliation lacks the required authorized reviewer or ledger '
                'revision metadata (current fingerprint version required). Complete a '
                'renewed QuickBooks reconciliation before locking this period.'
            )
        actual_portal = actual_portal_trust_balance_cents(month_end_value)
        current_fingerprint = ledger_fingerprint(month_end_value)
        if (
            recon.ledger_fingerprint != current_fingerprint
            or recon.trial_balance_cents != actual_portal
        ):
            raise ValueError(
                'Financial activity has changed since the previous reconciliation '
                'review (the ledger revision no longer matches). Complete a renewed '
                'QuickBooks reconciliation before locking this period.'
            )
        difference = actual_portal - recon.trust_account_balance_cents
        if difference != 0:
            raise ValueError(
                'This month cannot be locked because a reconciliation difference of '
                f'{_plain_money(abs(difference))} remains.'
            )
        if not recon.uploaded_file:
            raise ValueError(
                'Upload the required reconciliation supporting document before '
                'locking this accounting period.'
            )
        lock = TrustPeriodLock.objects.create(
            month_end=month_end_value,
            locked_at=timezone.now(),
            locked_by=actor,
        )
        AuditLog.record(
            actor, 'Trust period locked', 'TrustPeriodLock', lock.pk,
            f'Trust period {month_end_value:%B %Y} locked after reconciliation: '
            f'portal {actual_portal} cents, QuickBooks '
            f'{recon.trust_account_balance_cents} cents, difference 0, '
            f'ledger revision {current_fingerprint}.',
        )
        return lock


def unlock_period(month_end_value, actor=None, reason=''):
    _require_admin_actor(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Unlocking a trust period requires a reason.')
    month_end_value = _month_end(month_end_value)
    with transaction.atomic():
        lock = TrustPeriodLock.objects.filter(
            month_end=month_end_value, unlocked_at__isnull=True,
        ).order_by('-pk').first()
        if lock is None:
            raise ValueError('That trust period is not locked.')
        lock.unlocked_at = timezone.now()
        lock.unlocked_by = actor
        lock.unlock_reason = reason
        lock.save(update_fields=['unlocked_at', 'unlocked_by', 'unlock_reason'])
        recon = QuickBooksReconciliation.objects.filter(
            month_end=month_end_value,
        ).first()
        if recon is not None:
            recon.requires_review = True
            recon.save(update_fields=['requires_review'])
        AuditLog.record(
            actor, 'Trust period unlocked', 'TrustPeriodLock', lock.pk,
            f'Trust period {month_end_value:%B %Y} unlocked. Reason: {reason}. '
            'Reconciliation review is required before locking again.',
        )
        return lock


def save_reconciliation_record(*, month_end, trust_account_balance_cents,
                              notes='', upload=None, actor=None):
    """Create or replace a monthly reconciliation with lock protection.

    Replacing a reconciliation preserves the previous values, evidence and
    reviewer metadata in history. A locked month's reconciliation cannot be
    changed through this service (or through the model guard) until the month
    is unlocked with a reason. The reviewed ledger fingerprint and actual portal
    balance snapshot are always recalculated on the backend.
    """
    _require_admin_actor(actor)
    if month_end is None:
        raise ValueError('Choose a valid accounting month for the reconciliation.')
    month_end = _month_end(month_end)
    with transaction.atomic():
        # Re-check inside the write transaction so a concurrent lock cannot be
        # bypassed between validation and replacement.
        if period_is_locked(month_end):
            raise ValueError(
                f'{month_end:%B %Y} is locked. Unlock it with a reason before '
                'changing its reconciliation.'
            )
        actual_portal = actual_portal_trust_balance_cents(month_end)
        current_fingerprint = ledger_fingerprint(month_end)
        existing = QuickBooksReconciliation.objects.select_for_update().filter(
            month_end=month_end,
        ).first()
        if period_is_locked(month_end):
            raise ValueError(
                f'{month_end:%B %Y} is locked. Unlock it with a reason before '
                'changing its reconciliation.'
            )
        previous_summary = ''
        if existing is not None:
            previous_summary = (
                f' Previous: QuickBooks {existing.trust_account_balance_cents} cents, '
                f'portal snapshot {existing.trial_balance_cents} cents, ledger '
                f'revision {existing.ledger_fingerprint or "none"}, evidence '
                f'{existing.uploaded_file.name.rsplit("/", 1)[-1] if existing.uploaded_file else "none"}.'
            )
            QuickBooksReconciliationHistory.objects.create(
                month_end=existing.month_end,
                trust_account_balance_cents=existing.trust_account_balance_cents,
                trial_balance_cents=existing.trial_balance_cents,
                uploaded_file=existing.uploaded_file.name if existing.uploaded_file else '',
                notes=existing.notes,
                ledger_fingerprint=existing.ledger_fingerprint,
                ledger_fingerprint_version=existing.ledger_fingerprint_version,
                reviewed_by=existing.reviewed_by,
                reviewed_at=existing.reviewed_at,
                uploaded_by=existing.uploaded_by,
                replaced_by=actor,
                original_record_id=existing.pk,
            )
        now = timezone.now()
        record, created = QuickBooksReconciliation.objects.update_or_create(
            month_end=month_end,
            defaults={
                'trust_account_balance_cents': trust_account_balance_cents,
                'trial_balance_cents': actual_portal,
                # Old evidence is preserved in history and never silently
                # reused as proof for a renewed reconciliation.
                'uploaded_file': upload if upload is not None else '',
                'notes': (notes or '').strip(),
                'ledger_fingerprint': current_fingerprint,
                'ledger_fingerprint_version': LEDGER_FINGERPRINT_VERSION,
                'requires_review': False,
                'reviewed_at': now,
                'reviewed_by': actor,
                'uploaded_by': actor,
            },
        )
        difference = record.difference_for_portal(actual_portal)
        status = record.status_for(actual_portal, current_fingerprint)
        AuditLog.record(
            actor,
            'QuickBooks reconciliation uploaded' if created else 'QuickBooks reconciliation replaced',
            'QuickBooksReconciliation', record.pk,
            f'{month_end:%B %Y} reconciliation saved; actual portal {actual_portal} cents, '
            f'QuickBooks {trust_account_balance_cents} cents, difference {difference} cents, '
            f'ledger revision {current_fingerprint}, status {status}.{previous_summary}',
        )
        return record


def holiday_configuration_warnings(today=None):
    """Visible warnings when the maintained holiday calendar is incomplete."""
    today = today or timezone.localdate()
    confirmed = list(BusinessHoliday.objects.filter(confirmed=True))
    confirmed_years = {holiday.date.year for holiday in confirmed}
    confirmed_years.update(
        holiday.observed_date.year for holiday in confirmed if holiday.observed_date
    )
    reviewed_years = set(
        BusinessHolidayCalendarReview.objects.values_list('year', flat=True)
    )
    warnings = []
    if not confirmed:
        warnings.append(
            'Business holiday calendar is not configured. Add or seed confirmed '
            'Manitoba business holiday dates so deposit and transfer deadlines '
            'are calculated correctly.'
        )
    for year in (today.year, today.year + 1):
        unconfirmed_count = BusinessHoliday.objects.filter(
            confirmed=False,
        ).filter(Q(date__year=year) | Q(observed_date__year=year)).count()
        if year not in confirmed_years:
            warnings.append(
                f'Business holiday calendar is not configured for {year}. Please '
                'review the holiday dates to ensure deposit and transfer deadlines '
                'are calculated correctly.'
            )
        if unconfirmed_count:
            warnings.append(
                f'Business holiday calendar for {year} contains {unconfirmed_count} '
                'unconfirmed candidate date(s). Review and confirm them before '
                'they affect financial deadlines.'
            )
        if year in confirmed_years and year not in reviewed_years:
            warnings.append(
                f'Business holiday calendar for {year} has not been reviewed and '
                'confirmed complete by an administrator. A single holiday does not '
                'establish that the year is complete.'
            )
    return warnings

def deposit_deadline(received_date):
    """Next business day after receipt/acceptance.

    Skips weekends and confirmed dates from the maintained Manitoba business
    holiday calendar (including a separately maintained observed date). The
    same calculation is used for deposit deadlines and listing-transfer
    deadlines.
    """
    if received_date is None:
        return None
    holidays = set()
    for holiday in BusinessHoliday.objects.filter(confirmed=True):
        holidays.add(holiday.date)
        if holiday.observed_date:
            holidays.add(holiday.observed_date)
    candidate = received_date + timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in holidays:
        candidate += timedelta(days=1)
    return candidate


def _brokerage_contact_display(link):
    """Display the current file brokerage company name from the file snapshot."""
    snapshot_company = (link.snapshot_company or '').strip()
    snapshot_person = (
        f'{link.snapshot_first_name} {link.snapshot_last_name}'.strip()
    )
    if _link_has_snapshot_identity(link):
        return snapshot_company or snapshot_person
    contact = getattr(link, 'contact', None)
    person = (
        f'{getattr(contact, "first_name", "")} '
        f'{getattr(contact, "last_name", "")}'.strip()
    )
    for value in (
        (getattr(contact, 'company', '') or '').strip(),
        person,
        (link.snapshot_display_name or '').strip(),
    ):
        if value:
            return value
    return f'Contact #{link.contact_id}' if getattr(link, 'contact_id', None) else ''


def _lawyer_contact_display(link):
    """Display the current file lawyer name and law firm from the snapshot."""
    if _link_has_snapshot_identity(link):
        person = (
            f'{link.snapshot_first_name} {link.snapshot_last_name}'.strip()
        )
        company = (link.snapshot_company or '').strip()
    else:
        contact = getattr(link, 'contact', None)
        person = (
            f'{getattr(contact, "first_name", "")} '
            f'{getattr(contact, "last_name", "")}'.strip()
        )
        company = (getattr(contact, 'company', '') or '').strip()
    if person and company:
        return f'{person} ({company})'
    if person:
        return person
    if company:
        return company
    return (link.snapshot_display_name or '').strip() or (
        f'Contact #{link.contact_id}' if getattr(link, 'contact_id', None) else ''
    )


def _unique_names(values):
    names = []
    seen = set()
    for value in values:
        cleaned = (value or '').strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            names.append(cleaned)
    return names


def listing_brokerage_transfer_recipients(transaction_file, profile=None):
    """Eligible Listing Brokerage recipients already linked in file Contacts."""
    from contacts.models import FileContact

    links = (
        FileContact.objects.filter(
            file=transaction_file, role='opposite_brokerage',
        ).select_related('contact').order_by('-pk')
    )
    return _unique_names(_brokerage_contact_display(link) for link in links)


def builder_contact_recipients(transaction_file):
    """Builder contacts currently linked to a file (snapshot-effective names)."""
    from contacts.models import FileContact

    links = FileContact.objects.filter(
        file=transaction_file, role='builder',
    ).select_related('contact').order_by('-pk')
    return _unique_names(_brokerage_contact_display(link) for link in links)


def seller_lawyer_transfer_recipients(transaction_file):
    """Eligible Seller's Lawyer recipients already linked to the file."""
    from contacts.models import FileContact

    links = FileContact.objects.filter(
        file=transaction_file, role__in=['lawyer_seller', 'lawyer_dual'],
    ).select_related('contact').order_by('-pk')
    return _unique_names(_lawyer_contact_display(link) for link in links)


def buyer_deposit_transfer_recipient_map(transaction_file, profile=None):
    return {
        'listing_brokerage': listing_brokerage_transfer_recipients(
            transaction_file, profile=profile,
        ),
        'seller_lawyer': seller_lawyer_transfer_recipients(transaction_file),
    }


def buyer_deposit_transfer_authorized_names(transaction_file, payment_type,
                                            profile=None):
    """All accepted name forms for the chosen Buyer Resale transfer recipient."""
    from contacts.models import FileContact

    names = set()
    if payment_type == 'listing_brokerage':
        links = FileContact.objects.filter(
            file=transaction_file, role='opposite_brokerage',
        ).select_related('contact')
        for link in links:
            names.update(_file_contact_variants(link))
            names.add(_brokerage_contact_display(link).casefold())
        for name in listing_brokerage_transfer_recipients(
            transaction_file, profile=profile,
        ):
            names.add(name.casefold())
    elif payment_type == 'seller_lawyer':
        links = FileContact.objects.filter(
            file=transaction_file, role__in=['lawyer_seller', 'lawyer_dual'],
        ).select_related('contact')
        for link in links:
            names.update(_file_contact_variants(link))
            names.add(_lawyer_contact_display(link).casefold())
        for name in seller_lawyer_transfer_recipients(transaction_file):
            names.add(name.casefold())
    names.discard('')
    return names


def authorized_buyer_deposit_transfer_name(transaction_file, payment_type,
                                           profile=None):
    recipients = buyer_deposit_transfer_recipient_map(
        transaction_file, profile=profile,
    ).get(payment_type) or []
    return recipients[0] if recipients else ''


def authorized_listing_brokerage_name(transaction_file, profile=None):
    """Resolve the first Listing Brokerage already linked in file Contacts."""
    names = listing_brokerage_transfer_recipients(
        transaction_file, profile=profile,
    )
    return names[0] if names else ''


def buyer_deposit_transfer_figures(transaction_file, as_of=None):
    """Authoritative buyer-deposit figures for Buyer Resale transfers.

    Net active-transaction approach: only original posted positive buyer
    trust deposits are principal. System-generated payout reversal credits
    (``reverses_payout``) are excluded from principal totals; their original
    reversed refund/transfer payout is also inactive as of the effective
    reversal date, so a reversal restores the buyer entitlement exactly once.
    Lawyer/builder balance rows and commission receipts are excluded. Negative
    adjustments reduce the available/transferable amount once. Historical
    ``as_of`` calculations use the actual reversal effective date, never only
    current reversal state.
    """
    from transactions.services import WORKFLOW_BUYER_RESALE, transaction_workflow
    is_buyer_resale = transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE
    total_held = 0
    cleared = 0
    negative_adjustments = 0
    for deposit in transaction_file.trust_deposits.all():
        if deposit.is_void or not deposit.is_posted or (deposit.amount_cents or 0) <= 0:
            continue
        if deposit.reverses_payout_id:
            # A system reversal credit restores the ledger/available balance,
            # but it is not a new original buyer deposit principal.
            continue
        if as_of is not None and deposit.date_deposited and deposit.date_deposited > as_of:
            continue
        if deposit_reversed_as_of(deposit, as_of):
            continue
        total_held += deposit.amount_cents
        if deposit.date_cleared and (
            as_of is None or deposit.date_cleared <= as_of
        ):
            cleared += deposit.amount_cents
    pending_clearance = max(0, total_held - cleared)
    for entry in list(transaction_file.trust_deposits.all()) \
            + list(transaction_file.trust_balance_payments.all()):
        if entry.is_void or not entry.is_posted or (entry.amount_cents or 0) >= 0:
            continue
        if as_of is not None and entry.date_deposited and entry.date_deposited > as_of:
            continue
        if isinstance(entry, TrustDeposit):
            if deposit_reversed_as_of(entry, as_of):
                continue
        else:
            if balance_payment_reversed_as_of(entry, as_of):
                continue
        negative_adjustments += abs(entry.amount_cents)
    cleared -= negative_adjustments
    total_held -= negative_adjustments
    transferred = 0
    refunded = 0
    for payout in transaction_file.trust_payouts.all():
        if payout.is_void or not payout.is_posted or payout.is_credit_reversal:
            continue
        if as_of is not None and payout.date_paid and payout.date_paid > as_of:
            continue
        if payout_reversed_as_of(payout, as_of):
            continue
        amount = abs(payout.amount_cents or 0)
        is_buyer_resale_transfer = (
            is_buyer_resale
            and payout.payment_type in {'listing_brokerage', 'seller_lawyer'}
        )
        if is_buyer_resale_transfer:
            transferred += amount
        elif payout.payment_type in {'deposit_refund', 'trust_return'}:
            refunded += amount
    return {
        'total_buyer_deposit_cents': total_held,
        'cleared_buyer_deposit_cents': cleared,
        'pending_clearance_cents': pending_clearance,
        'negative_adjustments_cents': negative_adjustments,
        'transferred_cents': transferred,
        'refunded_cents': refunded,
        'reversed_deposits_cents': 0,
        'remaining_transferable_cents': max(
            0, cleared - transferred - refunded,
        ),
    }

def is_late_deposit(entry):
    deadline = entry_deadline_info(entry)['deadline']
    if deadline is None or entry.date_deposited is None:
        return False
    return entry.date_deposited > deadline


def is_post_dated_cheque(entry):
    return bool(
        entry.cheque_date and entry.date_received
        and entry.cheque_date > entry.date_received
    )


def allocate_receipt_number():
    """Concurrency-safe unique receipt number across both incoming models.

    A singleton counter is advanced with a conditional UPDATE so two
    concurrent requests cannot receive the same receipt number on SQLite or
    PostgreSQL. Existing posted receipt numbers are always respected.
    """
    from django.db import IntegrityError

    deposit_max = TrustDeposit.objects.order_by('-receipt_no').values_list(
        'receipt_no', flat=True,
    ).first() or 0
    balance_max = TrustBalancePayment.objects.order_by('-receipt_no').values_list(
        'receipt_no', flat=True,
    ).first() or 0
    existing_max = max(deposit_max, balance_max)
    with transaction.atomic():
        try:
            TrustReceiptCounter.objects.get_or_create(pk=1)
        except IntegrityError:
            pass
        for _ in range(12):
            row = TrustReceiptCounter.objects.filter(pk=1).only('last_number').first()
            current_stored = row.last_number if row else existing_max
            candidate = max(current_stored, existing_max) + 1
            updated = TrustReceiptCounter.objects.filter(
                pk=1, last_number=current_stored,
            ).update(last_number=candidate)
            if updated:
                return candidate
    raise ValueError('Could not allocate a unique receipt number; please retry.')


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
        if deposit.is_posted and not deposit.is_void:
            rows.append((deposit.date_deposited, 'deposit', deposit.pk, deposit.amount_cents))
    for payment in transaction_file.trust_balance_payments.all():
        if payment.is_posted and not payment.is_void:
            rows.append((payment.date_deposited, 'balance', payment.pk, payment.amount_cents))
    for payout in transaction_file.trust_payouts.all():
        if payout.is_posted and not payout.is_void:
            rows.append((payout.date_paid, 'payout', payout.pk, -abs(payout.amount_cents)))
    if candidate is not None:
        rows.append((candidate['date'], candidate.get('kind', 'candidate'),
                     candidate.get('pk', 10**9), candidate['signed_cents']))
    # Deterministic same-day ordering: incoming credits/positive adjustments
    # first, then debits, each by kind and primary key. This is mirrored by
    # trust_transactions() so ledger reports and validation agree.
    rows.sort(key=lambda row: (
        row[0],
        0 if row[3] >= 0 else 1,
        {'deposit': 0, 'balance': 1, 'adjustment_candidate': 2,
         'payout': 3, 'payout_candidate': 4}.get(row[1], 5),
        row[2],
    ))
    running = 0
    negative_on = None
    for row_date, _kind, _pk, signed in rows:
        running += signed
        if running < 0 and negative_on is None:
            negative_on = row_date
    return negative_on, running


def credit_reversal_active_as_of(reversal, as_of=None):
    """Whether a linked credit-reversal payout is effective by ``as_of``."""
    if reversal is None:
        return False
    if getattr(reversal, 'is_void', False):
        return False
    if not getattr(reversal, 'is_posted', True):
        return False
    if as_of is not None and reversal.date_paid and reversal.date_paid > as_of:
        return False
    return True


def payout_reversal_entry(payout):
    return (
        TrustDeposit.objects.filter(reverses_payout=payout).first()
        or TrustBalancePayment.objects.filter(reverses_payout=payout).first()
    )


def payout_reversal_date(payout):
    """Effective date of the credit that reversed an original payout."""
    reversal = payout_reversal_entry(payout)
    if reversal is None:
        return None
    return reversal.date_deposited or reversal.date_received


def deposit_reversed_as_of(deposit, as_of=None):
    reversal = TrustPayout.objects.filter(reverses_deposit=deposit).first()
    return credit_reversal_active_as_of(reversal, as_of)


def balance_payment_reversed_as_of(payment, as_of=None):
    reversal = TrustPayout.objects.filter(reverses_balance_payment=payment).first()
    return credit_reversal_active_as_of(reversal, as_of)


def payout_reversed_as_of(payout, as_of=None):
    reversal = payout_reversal_entry(payout)
    if reversal is None:
        return False
    reversal_date = payout_reversal_date(payout)
    if as_of is not None and reversal_date and reversal_date > as_of:
        return False
    return True


def entry_voided_as_of(entry, as_of=None):
    """Whether an individually voided pending entry is excluded by ``as_of``."""
    if not getattr(entry, 'is_void', False):
        return False
    if as_of is None:
        return True
    if entry.voided_at is None:
        return True
    return timezone.localdate(entry.voided_at) <= as_of


def cleared_available_cents(transaction_file, as_of=None):
    """Cleared incoming money less ordinary posted issued withdrawals/adjustments.

    An issued ordinary payment reduces available funds immediately, even if it
    has not cleared the bank. An effective posted negative adjustment is a
    debit adjustment and reduces cleared funds from its effective posting date
    even when it has no bank clearance date. A reversal credit for a payout
    adds funds back as a separate posted credit. A credit reversal (NSF/returned
    cheque) is not an ordinary withdrawal: it removes the reversed credit only
    if that credit was actually cleared and included for the date, so reversing
    an uncleared deposit never reduces cleared funds twice. Negative values are
    preserved as genuine shortfalls and are never clamped to zero here.
    """
    credits = 0
    for deposit in transaction_file.trust_deposits.all():
        if deposit.is_void or not deposit.is_posted:
            continue
        amount = deposit.amount_cents or 0
        if amount < 0:
            # A posted negative adjustment is effective from its posting date
            # and is not dependent on a separate bank clearance date.
            if as_of is not None and deposit.date_deposited and deposit.date_deposited > as_of:
                continue
            if deposit_reversed_as_of(deposit, as_of):
                continue
            credits += amount
            continue
        if deposit.date_cleared is None:
            continue
        if as_of is not None and deposit.date_cleared > as_of:
            continue
        if deposit_reversed_as_of(deposit, as_of):
            continue
        credits += amount
    for payment in transaction_file.trust_balance_payments.all():
        if payment.is_void or not payment.is_posted:
            continue
        amount = payment.amount_cents or 0
        if amount < 0:
            if as_of is not None and payment.date_deposited and payment.date_deposited > as_of:
                continue
            if balance_payment_reversed_as_of(payment, as_of):
                continue
            credits += amount
            continue
        if payment.date_cleared is None:
            continue
        if as_of is not None and payment.date_cleared > as_of:
            continue
        if balance_payment_reversed_as_of(payment, as_of):
            continue
        credits += amount
    payouts = 0
    for payout in transaction_file.trust_payouts.all():
        if payout.is_void or not payout.is_posted:
            continue
        if payout.is_credit_reversal:
            continue
        if as_of is not None and payout.date_paid and payout.date_paid > as_of:
            continue
        payouts += abs(payout.amount_cents)
    return credits - payouts


def _cleared_available_event_dates(transaction_file):
    dates = set()
    for entry in list(transaction_file.trust_deposits.all()) \
            + list(transaction_file.trust_balance_payments.all()):
        if entry.is_void:
            continue
        if entry.date_deposited:
            dates.add(entry.date_deposited)
        if entry.date_cleared and (entry.amount_cents or 0) >= 0:
            dates.add(entry.date_cleared)
    for payout in transaction_file.trust_payouts.all():
        if payout.is_void:
            continue
        if payout.date_paid:
            dates.add(payout.date_paid)
        if payout.date_cleared:
            dates.add(payout.date_cleared)
    return dates


def cleared_available_timeline_error(transaction_file, *, date_paid,
                                     amount_cents):
    """Why a new dated payout would make cleared funds negative at any date."""
    dates = {
        value for value in _cleared_available_event_dates(transaction_file)
        if value is not None and value >= date_paid
    }
    dates.add(date_paid)
    for check_date in sorted(dates):
        available = cleared_available_cents(transaction_file, as_of=check_date)
        if amount_cents > available:
            return (
                'This payment would leave available cleared funds below zero on '
                f'{check_date:%B} {check_date.day}, {check_date.year}. '
                'A later-dated adjustment or withdrawal cannot be covered by '
                'uncleared funds.'
            )
    return ''


def negative_adjustment_cleared_funds_error(transaction_file, *,
                                            date_deposited, amount_cents):
    """Reject a discretionary negative adjustment that creates any cleared deficit.

    The proposed signed adjustment is applied once from ``date_deposited``
    onward and checked on the adjustment date and every later affected event
    date, including later payouts, clearances, reversals, NSF events and
    adjustments. A later cleared deposit cannot authorize an earlier
    intermediate cleared-funds shortfall. Actual bank-returned NSF reversals
    create their reversal payout directly and are not routed through this
    discretionary-adjustment check.
    """
    if date_deposited is None or amount_cents is None or amount_cents >= 0:
        return ''
    dates = {
        value for value in _cleared_available_event_dates(transaction_file)
        if value is not None and value >= date_deposited
    }
    dates.add(date_deposited)
    for check_date in sorted(dates):
        available_before = cleared_available_cents(
            transaction_file, as_of=check_date,
        )
        resulting = available_before + amount_cents
        if resulting < 0:
            shortfall = abs(resulting)
            return (
                'This adjustment cannot be recorded because it would create a '
                f'{_plain_money(shortfall)} cleared-funds shortfall on '
                f'{check_date:%B} {check_date.day}, {check_date.year}. '
                'Available cleared funds on that date are '
                f'{_plain_money(available_before)} before the proposed '
                f'adjustment of {_plain_money(amount_cents)}. Review the existing '
                'payments or record the appropriate authorized correction.'
            )
    return ''


def _pending_clearance_cents(transaction_file, as_of=None):
    """Positive posted receipts not yet cleared/reversed as of the selected date."""
    total = 0
    for entry in list(transaction_file.trust_deposits.all()) \
            + list(transaction_file.trust_balance_payments.all()):
        if entry.is_void or not entry.is_posted or (entry.amount_cents or 0) <= 0:
            continue
        if as_of is not None and entry.date_deposited and entry.date_deposited > as_of:
            continue
        if isinstance(entry, TrustDeposit):
            if deposit_reversed_as_of(entry, as_of):
                continue
        else:
            if balance_payment_reversed_as_of(entry, as_of):
                continue
        if entry.date_cleared is None or (
            as_of is not None and entry.date_cleared > as_of
        ):
            total += entry.amount_cents
    return total


def financial_shortfall_state(transaction_file, as_of=None):
    """Authoritative current posted-ledger and cleared-funds shortfall state.

    The actionable shortfall is the greater of the posted ledger deficit and
    the available-cleared-funds deficit, never their sum, so the same missing
    money is not counted twice.
    """
    rows = trust_transactions(transaction_file, as_of=as_of)
    posted_balance = rows[-1]['balance_cents'] if rows else 0
    cleared_balance = cleared_available_cents(transaction_file, as_of=as_of)
    ledger_shortfall = max(0, -posted_balance)
    cleared_shortfall = max(0, -cleared_balance)
    shortfall = max(ledger_shortfall, cleared_shortfall)
    pending_clearance = _pending_clearance_cents(transaction_file, as_of=as_of)
    profile = TrustFileProfile.objects.filter(file_id=transaction_file.pk).first()
    hold_reason = (profile.hold_reason or '').strip() if profile is not None else ''
    hold_text = hold_reason.lower()
    on_hold = bool(profile is not None and profile.status == 'on_hold')
    financial_hold_reason = ('shortfall' in hold_text or 'nsf' in hold_text)
    resolved_pending_review = bool(
        on_hold and financial_hold_reason and shortfall == 0
    )
    return {
        'posted_balance_cents': posted_balance,
        'cleared_available_cents': cleared_balance,
        'pending_clearance_cents': pending_clearance,
        'ledger_shortfall_cents': ledger_shortfall,
        'cleared_shortfall_cents': cleared_shortfall,
        'shortfall_cents': shortfall,
        'on_hold': on_hold,
        'hold_reason': hold_reason,
        'financial_hold_reason': financial_hold_reason,
        'resolved_pending_review': resolved_pending_review,
    }


def financial_shortfall_timeline(transaction_file, *, since_date=None,
                                 as_of=None):
    """Current shortfall plus minimum ledger/cleared balances from a date on.

    Used for genuine NSF/correction reversals, including backdated ones where
    a later clearance may restore the current balance but a temporary
    historical deficit still requires review.
    """
    current = financial_shortfall_state(transaction_file, as_of=as_of)
    rows = trust_transactions(transaction_file, as_of=as_of)
    ledger_min = 0
    ledger_first = None
    for row in rows:
        if since_date is not None and row['date'] < since_date:
            continue
        balance = row['balance_cents']
        if balance < ledger_min:
            ledger_min = balance
            ledger_first = row['date']
    event_dates = _cleared_available_event_dates(transaction_file)
    if as_of is not None:
        event_dates = {value for value in event_dates if value <= as_of}
    if since_date is not None:
        dates = {
            value for value in event_dates
            if value is not None and value >= since_date
        }
        dates.add(since_date)
        if as_of is not None and as_of >= since_date:
            dates.add(as_of)
    else:
        dates = set(event_dates)
        if as_of is not None:
            dates.add(as_of)
        if not dates:
            dates = {timezone.localdate()}
    cleared_min = 0
    cleared_first = None
    for check_date in sorted(dates):
        cleared = cleared_available_cents(transaction_file, as_of=check_date)
        if cleared < cleared_min:
            cleared_min = cleared
            cleared_first = check_date
    historical_ledger = max(0, -ledger_min)
    historical_cleared = max(0, -cleared_min)
    historical_shortfall = max(historical_ledger, historical_cleared)
    first_dates = [
        value for value in (ledger_first, cleared_first) if value is not None
    ]
    return {
        **current,
        'historical_ledger_shortfall_cents': historical_ledger,
        'historical_cleared_shortfall_cents': historical_cleared,
        'historical_shortfall_cents': historical_shortfall,
        'first_shortfall_date': min(first_dates) if first_dates else None,
    }


def post_trust_deposit(transaction_file, *, amount_cents, date_received,
                       date_deposited, date_cleared=None, payer='', method='cheque',
                       reference='', cheque_date=None, receipt_no=None, notes='',
                       scan=None, late_proof=None, migrated=False, actor=None):
    """Record a money-in entry with the shared receipt/deadline/safety rules."""
    _require_admin_actor(actor)
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a trust deposit amount greater than zero.')
    if date_received is None or date_deposited is None:
        raise ValueError('Date received and date deposited are required.')
    if not (payer or '').strip():
        raise ValueError('Enter the payer for the deposit.')
    validate_trust_credit_fields(
        transaction_file,
        amount_cents=amount_cents,
        date_received=date_received,
        date_deposited=date_deposited,
        date_cleared=date_cleared,
        cheque_date=cheque_date,
        payer=payer,
        method=method,
        reference=reference,
        notes=notes,
        migrated=migrated,
        scan=scan, late_proof=late_proof,
    )
    with transaction.atomic():
        # Serialize receipt allocation before inserting.
        TrustFileProfile.objects.get_or_create(
            file=transaction_file,
            defaults={
                'side': transaction_file.representation,
                'deal_type': transaction_file.deal_type or 'resale',
            },
        )
        TrustFileProfile.objects.filter(file=transaction_file).update(
            updated_at=timezone.now(),
        )
        if date_deposited is not None:
            _check_posting_period(date_deposited)
            validate_trust_credit_fields(
                transaction_file,
                amount_cents=amount_cents,
                date_received=date_received,
                date_deposited=date_deposited,
                date_cleared=date_cleared,
                cheque_date=cheque_date,
                payer=payer,
                method=method,
                reference=reference,
                notes=notes,
                migrated=migrated,
                scan=scan, late_proof=late_proof,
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
            late_proof=late_proof or None,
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
    with transaction.atomic():
        entry = TrustDeposit.objects.select_for_update().get(pk=entry.pk)
        if entry.is_void:
            raise ValueError('A voided entry cannot be marked cleared.')
        if not entry.is_posted:
            raise ValueError('Record the deposit date before marking it cleared.')
        if entry.has_reversal:
            raise ValueError(
                'A returned/NSF or reversed deposit cannot be marked cleared.'
            )
        if entry.date_cleared is not None:
            raise ValueError('This deposit is already marked cleared; posted dates cannot be rewritten.')
        if cleared_date is None or cleared_date < entry.date_deposited:
            raise ValueError('Date cleared must be on or after the deposit date.')
        _check_not_future(cleared_date, 'Date cleared')
        _check_clearance_period(cleared_date)
        entry.date_cleared = cleared_date
        entry.save(update_fields=['date_cleared', 'updated_at'])
        AuditLog.record(
            actor, 'Trust deposit cleared', 'TrustDeposit', entry.pk,
            f'Deposit cleared {cleared_date}; amount unchanged.',
        )
        return entry


def mark_balance_payment_cleared(entry, cleared_date, actor=None):
    _require_admin_actor(actor)
    with transaction.atomic():
        entry = TrustBalancePayment.objects.select_for_update().get(pk=entry.pk)
        if entry.is_void:
            raise ValueError('A voided entry cannot be marked cleared.')
        if not entry.is_posted:
            raise ValueError('Record the deposit date before marking it cleared.')
        if entry.has_reversal:
            raise ValueError(
                'A returned/NSF or reversed balance payment cannot be marked cleared.'
            )
        if entry.date_cleared is not None:
            raise ValueError('This balance payment is already marked cleared; posted dates cannot be rewritten.')
        if cleared_date is None or cleared_date < entry.date_deposited:
            raise ValueError('Date cleared must be on or after the deposit date.')
        _check_not_future(cleared_date, 'Date cleared')
        _check_clearance_period(cleared_date)
        entry.date_cleared = cleared_date
        entry.save(update_fields=['date_cleared', 'updated_at'])
        AuditLog.record(
            actor, 'Trust balance payment cleared', 'TrustBalancePayment', entry.pk,
            f'Balance payment cleared {cleared_date}; amount unchanged.',
        )
        return entry


def mark_payout_cleared(payout, cleared_date, actor=None):
    """Mark an issued payout cleared by the bank without posting a second debit."""
    _require_admin_actor(actor)
    with transaction.atomic():
        payout = TrustPayout.objects.select_for_update().get(pk=payout.pk)
        if payout.is_void:
            raise ValueError('A voided payout cannot be marked cleared.')
        if not payout.is_posted:
            raise ValueError('Enter the payment issue date before marking it cleared.')
        if payout.has_reversal:
            raise ValueError('A reversed payout cannot be marked cleared.')
        if payout.date_cleared is not None:
            raise ValueError('This payment is already marked cleared; posted dates cannot be rewritten.')
        if payout.cheque_date and cleared_date and cleared_date < payout.cheque_date:
            raise ValueError('The recipient deposit cannot precede the cheque date.')
        if cleared_date is None or cleared_date < payout.date_paid:
            raise ValueError('Date cleared must be on or after the payment issue date.')
        _check_not_future(cleared_date, 'Date cleared')
        _check_clearance_period(cleared_date)
        newly_collected = payout.payment_type == 'brokerage_account' and not payout.ledger_date
        payout.date_cleared = cleared_date
        payout.save(update_fields=['date_cleared', 'updated_at'])
        if newly_collected:
            from transactions.services import notify_brokerage_commission_received
            notify_brokerage_commission_received(
                payout.file, event_reference=f'commission-received:trust-payout:{payout.pk}',
            )
        AuditLog.record(
            actor, 'Trust payout cleared', 'TrustPayout', payout.pk,
            f'Payment cleared {cleared_date}. Original amount and issue date retained.',
        )
        return payout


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
                      actor=None, enforce_reviewed_rules=None,
                      refund_deposit_id=None, refund_balance_payment_id=None,
                      instruction_date=None, refund_recipient_type=''):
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
    if date_paid > timezone.localdate():
        raise ValueError('A trust payout cannot be posted in the future.')
    if period_is_locked(date_paid):
        raise ValueError('That trust period is locked. Unlock it with a reason before posting.')
    # Begin a write transaction before reading available funds so concurrent
    # requests on SQLite serialize instead of both passing the same balance.
    with transaction.atomic():
        TrustFileProfile.objects.get_or_create(
            file=transaction_file,
            defaults={
                'side': transaction_file.representation,
                'deal_type': transaction_file.deal_type or 'resale',
            },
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
            refund_deposit_id=refund_deposit_id,
            refund_balance_payment_id=refund_balance_payment_id,
            instruction_date=instruction_date,
            refund_recipient_type=refund_recipient_type,
        )


def _post_trust_payout_locked(transaction_file, *, payment_type, amount_cents,
                              date_paid, paid_to, method, reference, cheque_date,
                              notes, date_cleared, scan, migrated, actor,
                              enforce_reviewed_rules=None, refund_deposit_id=None,
                              refund_balance_payment_id=None, instruction_date=None,
                              refund_recipient_type=''):
    # All paths use the same mandatory safety rules; the legacy flag cannot
    # disable uncleared-funds, hold, lock, future-date, historical-balance or
    # purpose protections.
    validate_trust_payout_fields(
        transaction_file,
        payment_type=payment_type,
        amount_cents=amount_cents,
        date_paid=date_paid,
        date_cleared=date_cleared,
        paid_to=paid_to,
        method=method,
        reference=reference,
        notes=notes,
        scan=scan,
        cheque_date=cheque_date,
        migrated=migrated,
        refund_deposit_id=refund_deposit_id,
        refund_balance_payment_id=refund_balance_payment_id,
        instruction_date=instruction_date,
        refund_recipient_type=refund_recipient_type,
    )
    with transaction.atomic():
        plan = refund_plan_for_payment(
            transaction_file, payment_type=payment_type, payee=paid_to,
            amount_cents=amount_cents, date_paid=date_paid, scan=scan,
            refund_deposit_id=refund_deposit_id,
            refund_balance_payment_id=refund_balance_payment_id,
        )
        primary = refund_primary_fields(plan)
        payout = TrustPayout.objects.create(
            file=transaction_file,
            payment_type=payment_type,
            amount_cents=amount_cents,
            paid_to=paid_to.strip(),
            date_paid=date_paid,
            cheque_date=cheque_date,
            date_cleared=date_cleared,
            method=method or 'cheque',
            reference=(reference or '').strip(),
            notes=(notes or '').strip(),
            scan=scan or None,
            migrated=migrated,
            refund_of_deposit=primary['refund_of_deposit'],
            refund_of_balance_payment=primary['refund_of_balance_payment'],
            refund_recipient_type=(
                refund_recipient_type or primary['refund_recipient_type']
            ),
            instruction_date=instruction_date,
            created_by=actor,
        )
        if plan:
            create_refund_allocations(payout, plan, actor=actor)
        AuditLog.record(
            actor, 'Trust payout posted', 'TrustPayout', payout.pk,
            f'{transaction_file.file_number}: {amount_cents} cents '
            f'{payout.entry_type} to {payout.paid_to} dated {date_paid}.',
        )
        if payment_type == 'brokerage_account':
            from transactions.services import (
                WORKFLOW_BUYER_NEW_HOME, notify_brokerage_commission_received,
                transaction_workflow,
            )
            from transactions.services import resale_settlement
            if resale_settlement(transaction_file) or transaction_workflow(transaction_file) == WORKFLOW_BUYER_NEW_HOME:
                notify_brokerage_commission_received(
                    transaction_file,
                    event_reference=f'commission-received:trust-payout:{payout.pk}',
                )
        return payout


def transaction_file_completed(transaction_file):
    return bool(getattr(transaction_file, 'completed_at', None))


def _reversal_date_error(reversal_date, original_date, label):
    if reversal_date < original_date:
        return (
            f'{label} cannot be earlier than the original deposit date of '
            f'{original_date:%B} {original_date.day}, {original_date.year}.'
        )
    return ''


def _shortfall_actor_label(actor):
    if actor is None:
        return ''
    return (actor.get_full_name() or actor.username or '').strip()


def _activate_financial_shortfall_hold(*, transaction_file, payout,
                                       original_entry, state, actor):
    """Place/annotate an automatic financial hold after an NSF/correction reversal."""
    shortfall_cents = (
        state.get('shortfall_cents') or state.get('historical_shortfall_cents') or 0
    )
    if shortfall_cents <= 0:
        return None
    posted_balance = state.get('posted_balance_cents') or 0
    cleared_balance = state.get('cleared_available_cents') or 0
    earliest = state.get('first_shortfall_date')
    label = 'deposit' if payout.reverses_deposit_id else 'balance payment'
    kind = (
        'NSF / returned' if payout.reversal_kind == 'nsf' else 'documented correction'
    )
    original_label = f'{label} #{original_entry.pk}' if original_entry else label
    reference = payout.reference or '—'
    actor_label = _shortfall_actor_label(actor)
    profile = trust_profile_for(transaction_file)
    previous_status = profile.status
    existing_reason = (profile.hold_reason or '').strip()
    if state.get('shortfall_cents', 0) > 0:
        financial_message = (
            f'Urgent shortfall: {kind} {label} reversal #{payout.pk} '
            f'({reference}) created a financial shortfall of '
            f'{_plain_money(shortfall_cents)}. Current Trust '
            f'{_plain_money(posted_balance)}; Available cleared funds '
            f'{_plain_money(cleared_balance)}.'
        )
    else:
        earliest_text = (
            f'{earliest:%B} {earliest.day}, {earliest.year}'
            if earliest is not None else 'an affected historical date'
        )
        financial_message = (
            f'Urgent shortfall: {kind} {label} reversal #{payout.pk} '
            f'({reference}) created a temporary historical shortfall of '
            f'{_plain_money(shortfall_cents)} on {earliest_text}. Current Trust '
            f'{_plain_money(posted_balance)}; Available cleared funds '
            f'{_plain_money(cleared_balance)}. Administrator review required.'
        )
    existing_hold_preserved = bool(
        profile.status == 'on_hold' and existing_reason
    )
    if existing_hold_preserved:
        # Preserve the original dispute/compliance/administrative hold reason.
        profile.updated_by = actor
        profile.save(update_fields=['updated_by', 'updated_at'])
        AuditLog.record(
            actor, 'Trust financial shortfall recorded', 'TransactionFile',
            transaction_file.pk,
            f'{transaction_file.file_number}: additional financial shortfall '
            f'{_plain_money(shortfall_cents)} from {kind} {label} reversal '
            f'#{payout.pk} ({reference}) for original {original_label} dated '
            f'{original_entry.date_deposited if original_entry else "—"}; Current Trust '
            f'{_plain_money(posted_balance)}; Available cleared funds '
            f'{_plain_money(cleared_balance)}; existing hold reason preserved: '
            f'{existing_reason}; recorded by {actor_label}.',
        )
        return profile
    profile.status = 'on_hold'
    profile.hold_reason = financial_message[:300]
    profile.updated_by = actor
    profile.save(update_fields=[
        'status', 'hold_reason', 'updated_by', 'updated_at',
    ])
    AuditLog.record(
        actor, 'Trust file placed on hold', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number}: {kind} {label} reversal #{payout.pk} '
        f'({reference}) for original {original_label} dated '
        f'{original_entry.date_deposited if original_entry else "—"} created an '
        f'urgent shortfall of {_plain_money(shortfall_cents)}; Current Trust '
        f'{_plain_money(posted_balance)}; Available cleared funds '
        f'{_plain_money(cleared_balance)}; status {previous_status} -> on_hold; '
        f'administrator {actor_label}.',
    )
    return profile


def _create_credit_reversal_payout(*, transaction_file, payment_type,
                                   amount_cents, reversal_date, paid_to,
                                   reference, reason, reversal_kind, actor,
                                   reverses_deposit=None,
                                   reverses_balance_payment=None):
    with transaction.atomic():
        payout = TrustPayout.objects.create(
            file=transaction_file,
            payment_type=payment_type,
            amount_cents=abs(amount_cents),
            paid_to=(paid_to or 'Original depositor')[:150],
            date_paid=reversal_date,
            method='other',
            reference=reference,
            notes=reason,
            reverses_deposit=reverses_deposit,
            reverses_balance_payment=reverses_balance_payment,
            reversal_kind=reversal_kind,
            created_by=actor,
        )
        original_entry = reverses_deposit or reverses_balance_payment
        state = financial_shortfall_timeline(
            transaction_file, since_date=reversal_date,
        )
        if (
            state['shortfall_cents'] > 0
            or state['historical_shortfall_cents'] > 0
        ):
            _activate_financial_shortfall_hold(
                transaction_file=transaction_file, payout=payout,
                original_entry=original_entry, state=state, actor=actor,
            )
        return payout


def reverse_deposit_nsf(deposit, reversal_date=None, actor=None, reason='',
                        reversal_type='nsf'):
    """Reverse a deposited credit once (NSF/returned cheque or correction)."""
    _require_admin_actor(actor)
    reversal_type = (reversal_type or 'nsf').strip().lower()
    if reversal_type not in {'nsf', 'correction'}:
        raise ValueError('Choose NSF / returned cheque or documented correction.')
    reversal_date = reversal_date or timezone.localdate()
    with transaction.atomic():
        deposit = TrustDeposit.objects.select_for_update().get(pk=deposit.pk)
        existing = TrustPayout.objects.filter(reverses_deposit=deposit).first()
        if existing is not None:
            return existing, True
        if deposit.is_void:
            raise ValueError('A voided deposit cannot be reversed.')
        if not deposit.is_posted:
            raise ValueError('Only a posted deposit can be reversed.')
        if (deposit.amount_cents or 0) <= 0:
            raise ValueError(
                'Only a positive posted deposit can be returned or reversed. '
                'Use a documented correction workflow for adjustments.'
            )
        _check_not_future(reversal_date, 'Reversal date')
        error = _reversal_date_error(
            reversal_date, deposit.date_deposited, 'Reversal date',
        )
        if error:
            raise ValueError(error)
        _check_posting_period(reversal_date)
        reason = (reason or '').strip()
        if not reason:
            raise ValueError('Enter a reason for the NSF / returned deposit reversal.')
        if transaction_file_completed(deposit.file):
            raise ValueError('This file is Completed and locked against financial corrections.')
        transaction_file = deposit.file
        payment_type = 'nsf_reversal' if reversal_type == 'nsf' else 'correction_reversal'
        prefix = 'NSF' if reversal_type == 'nsf' else 'REV'
        payout = _create_credit_reversal_payout(
            transaction_file=transaction_file,
            payment_type=payment_type,
            amount_cents=deposit.amount_cents,
            reversal_date=reversal_date,
            paid_to=deposit.payer,
            reference=f'{prefix}-{deposit.pk}',
            reason=reason,
            reversal_kind=reversal_type,
            actor=actor,
            reverses_deposit=deposit,
        )
        AuditLog.record(
            actor,
            'Trust deposit reversed (NSF)' if reversal_type == 'nsf'
            else 'Trust deposit reversed (correction)',
            'TrustDeposit', deposit.pk,
            f'{transaction_file.file_number}: reversal payout #{payout.pk} for '
            f'{payout.amount_cents} cents. Reason: {reason}',
        )
        return payout, False


@transaction.atomic
def correct_trust_deposit(proposed, *, scan, remove_scan, actor):
    """Keep the original receipt and post its correction as one transaction."""
    from transactions.models import CommissionPayoutState

    _require_admin_actor(actor)
    deposit = TrustDeposit.objects.select_for_update().get(pk=proposed.pk)
    file = deposit.file
    if not deposit.can_correct_deposit or file.status == 'void' or file.is_completed:
        raise ValueError('This deposit is no longer available for editing.')
    fields = ('amount_cents', 'payer', 'method', 'reference', 'date_received',
              'date_deposited', 'cheque_date', 'notes')
    changes = [name for name in fields if getattr(proposed, name) != getattr(deposit, name)]
    if not changes and not deposit.scan and scan:
        deposit.scan = scan
        deposit.save(update_fields=['scan'])
        AuditLog.record(actor, 'Deposit copy attached', 'TrustDeposit', deposit.pk,
                        f'{file.file_number} — supporting document added.')
        return deposit
    if scan or remove_scan:
        changes.append('scan')
    if not changes:
        raise ValueError('No deposit details have changed.')
    if not proposed.amount_cents or proposed.amount_cents <= 0:
        raise ValueError('Enter a positive deposit amount.')
    _check_profile_open(trust_profile_for(file), action='deposit correction')
    withdrawals = TrustPayout.objects.filter(file=file, is_void=False, date_paid__isnull=False)
    if (file.status == 'cancelled' or file.agent_payouts.exists()
            or CommissionPayoutState.objects.filter(file=file).exists()
            or withdrawals.exclude(payment_type__in=['correction_reversal', 'nsf_reversal']).exists()):
        raise ValueError('The deposit amount is locked after cancellation or payout activity.')
    reason = f"Deposit #{deposit.pk} corrected fields: {', '.join(changes)}."
    if 'amount_cents' in changes:
        reason += f' {_plain_money(deposit.amount_cents)} to {_plain_money(proposed.amount_cents)}.'
    offset, already = reverse_deposit_nsf(
        deposit, reversal_date=deposit.date_deposited, actor=actor,
        reason=reason, reversal_type='correction',
    )
    if already:
        raise ValueError('This deposit has already been reversed.')
    # Roll back both the debit and any resulting shortfall hold.
    _check_profile_open(trust_profile_for(file), action='deposit correction')
    copy = scan or ('' if remove_scan else deposit.scan.name)
    cleared = proposed.date_deposited
    if deposit.date_deposited == proposed.date_deposited and deposit.date_cleared:
        cleared = deposit.date_cleared
    details = {name: getattr(proposed, name) for name in fields}
    validate_trust_credit_fields(
        file, **details, date_cleared=cleared, migrated=deposit.migrated,
        scan=copy, late_proof=deposit.late_proof, exclude_pk=deposit.pk,
    )
    if 'date_received' not in changes:
        # A different receipt date needs a newly calculated deposit deadline.
        for name in ('deadline_date', 'deadline_source_date', 'deadline_holiday_revision',
                     'deadline_calculated_at', 'deadline_corrected_date',
                     'deadline_correction_reason', 'deadline_corrected_by_id',
                     'deadline_corrected_at'):
            details[name] = getattr(deposit, name)
    replacement = TrustDeposit.objects.create(
        file=file, **details, deposited=bool(proposed.date_deposited),
        date_cleared=cleared, is_opening=deposit.is_opening, migrated=deposit.migrated,
        scan=copy, late_proof=deposit.late_proof.name,
        receipt_no=allocate_receipt_number() if proposed.date_deposited else None,
        created_by=actor,
    )
    AuditLog.record(actor, 'Trust deposit corrected', 'TrustDeposit', replacement.pk,
                    f'{file.file_number} — {reason} Offset #{offset.pk}.')
    return replacement


def reverse_balance_payment(payment, reversal_date=None, actor=None, reason='',
                            reversal_type='nsf'):
    """Reverse a posted lawyer/builder balance payment once, never editing it."""
    _require_admin_actor(actor)
    reversal_type = (reversal_type or 'nsf').strip().lower()
    if reversal_type not in {'nsf', 'correction'}:
        raise ValueError('Choose NSF / returned cheque or documented correction.')
    reversal_date = reversal_date or timezone.localdate()
    with transaction.atomic():
        payment = TrustBalancePayment.objects.select_for_update().get(pk=payment.pk)
        existing = TrustPayout.objects.filter(reverses_balance_payment=payment).first()
        if existing is not None:
            return existing, True
        if payment.is_void:
            raise ValueError('A voided balance payment cannot be reversed.')
        if not payment.is_posted:
            raise ValueError('Only a posted balance payment can be reversed.')
        if (payment.amount_cents or 0) <= 0:
            raise ValueError(
                'Only a positive posted balance payment can be returned or '
                'reversed. Use a documented correction workflow for adjustments.'
            )
        _check_not_future(reversal_date, 'Reversal date')
        error = _reversal_date_error(
            reversal_date, payment.date_deposited, 'Reversal date',
        )
        if error:
            raise ValueError(error)
        _check_posting_period(reversal_date)
        reason = (reason or '').strip()
        if not reason:
            raise ValueError('Enter a reason for the balance payment reversal.')
        if transaction_file_completed(payment.file):
            raise ValueError('This file is Completed and locked against financial corrections.')
        transaction_file = payment.file
        payment_type = 'nsf_reversal' if reversal_type == 'nsf' else 'correction_reversal'
        prefix = 'NSF-BAL' if reversal_type == 'nsf' else 'REV-BAL'
        payout = _create_credit_reversal_payout(
            transaction_file=transaction_file,
            payment_type=payment_type,
            amount_cents=payment.amount_cents,
            reversal_date=reversal_date,
            paid_to=payment.payer or payment.received_from,
            reference=f'{prefix}-{payment.pk}',
            reason=reason,
            reversal_kind=reversal_type,
            actor=actor,
            reverses_balance_payment=payment,
        )
        AuditLog.record(
            actor,
            'Trust balance payment reversed (NSF)' if reversal_type == 'nsf'
            else 'Trust balance payment reversed (correction)',
            'TrustBalancePayment', payment.pk,
            f'{transaction_file.file_number}: reversal payout #{payout.pk} for '
            f'{payout.amount_cents} cents. Reason: {reason}',
        )
        return payout, False


def reverse_payout(payout, reversal_date=None, actor=None, reason=''):
    """Credit back a posted payout via a reversal deposit, once."""
    _require_admin_actor(actor)
    reversal_date = reversal_date or timezone.localdate()
    with transaction.atomic():
        payout = TrustPayout.objects.select_for_update().get(pk=payout.pk)
        existing = (
            TrustDeposit.objects.filter(reverses_payout=payout).first()
            or TrustBalancePayment.objects.filter(reverses_payout=payout).first()
        )
        if existing is not None:
            return existing, True
        if payout.is_void:
            raise ValueError('A voided payout cannot be reversed.')
        if not payout.is_posted:
            raise ValueError('Only a posted payout can be reversed.')
        if payout.is_credit_reversal:
            raise ValueError('A reversal entry cannot itself be reversed.')
        _check_not_future(reversal_date, 'Reversal date')
        if reversal_date < payout.date_paid:
            raise ValueError(
                'Reversal date cannot be earlier than the original payout issue '
                f'date of {payout.date_paid:%B} {payout.date_paid.day}, {payout.date_paid.year}.'
            )
        ledger_date = payout.ledger_date
        if ledger_date and reversal_date < ledger_date:
            raise ValueError('Reversal date cannot be earlier than the original cheque clearance.')
        _check_posting_period(reversal_date)
        reason = (reason or '').strip()
        if not reason:
            raise ValueError('Enter a reason for the reversal.')
        if transaction_file_completed(payout.file):
            raise ValueError('This file is Completed and locked against financial corrections.')
        receipt_no = allocate_receipt_number()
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
            receipt_no=receipt_no,
            deposited=True,
            created_by=actor,
        )
        AuditLog.record(
            actor, 'Trust payout reversed', 'TrustPayout', payout.pk,
            f'{payout.file.file_number}: reversal credit #{entry.pk} for '
            f'{entry.amount_cents} cents. Reason: {reason}',
        )
        return entry, False


def void_trust_entry(entry, *, reason, actor=None):
    """Void an unposted financial entry without deleting its history."""
    _require_admin_actor(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter a reason before voiding this entry.')
    model = type(entry)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=entry.pk)
        if locked.is_void:
            return locked, True
        if locked.is_posted:
            raise ValueError(
                'Posted financial transactions cannot be voided. '
                'Use a linked reversal with a reason.'
            )
        locked.is_void = True
        locked.voided_at = timezone.now()
        locked.voided_by = actor
        locked.void_reason = reason
        locked.save(update_fields=[
            'is_void', 'voided_at', 'voided_by', 'void_reason', 'updated_at',
        ])
        label = {
            'TrustDeposit': 'deposit',
            'TrustBalancePayment': 'balance payment',
            'TrustPayout': 'payout',
        }.get(model.__name__, 'entry')
        AuditLog.record(
            actor, f'Trust {label} voided', model.__name__, locked.pk,
            f'{locked.file.file_number}: unposted {label} #{locked.pk} voided; '
            f'amount {locked.amount_cents or 0} cents preserved; reason: {reason}',
        )
        return locked, False

def trust_close_balance_message(balance_cents):
    return (
        'This trust file cannot be closed because it has a remaining balance of '
        f'{_plain_money(balance_cents)}. Please settle all trust transactions '
        'before closing.'
    )


def close_trust_file(transaction_file, actor=None):
    _require_admin_actor(actor)
    profile = trust_profile_for(transaction_file)
    if profile.status == 'on_hold':
        raise ValueError(
            'This trust file is on hold. Resolve the shortfall or dispute and '
            'release the hold with a documented reason before closing.'
        )
    balance = trust_current_balance_cents(transaction_file)
    if balance != 0:
        raise ValueError(
            f'{trust_close_balance_message(balance)} '
            '(A trust file can close only at zero balance.)'
        )
    available_cleared = cleared_available_cents(transaction_file)
    if available_cleared < 0:
        raise ValueError(
            'This trust file cannot close while available cleared funds show a '
            f'shortfall of {format_cad_cents(abs(available_cleared))}. '
            'Resolve the cleared-funds shortfall before closing.'
        )
    previous_status = profile.status
    profile.status = 'closed'
    profile.hold_reason = ''
    profile.updated_by = actor
    profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
    AuditLog.record(
        actor, 'Trust file closed', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number} closed at zero trust balance '
        f'({previous_status} -> closed).',
    )
    return profile


def set_trust_hold(transaction_file, reason, actor=None):
    _require_admin_actor(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('A reason is required to place a trust file on hold.')
    profile = trust_profile_for(transaction_file)
    previous_status = profile.status
    profile.status = 'on_hold'
    profile.hold_reason = reason
    profile.updated_by = actor
    profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
    AuditLog.record(
        actor, 'Trust file placed on hold', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number}: status {previous_status} -> on_hold. '
        f'Reason: {reason}',
    )
    return profile


def release_trust_hold(transaction_file, reason, actor=None):
    _require_admin_actor(actor)
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('A reason is required to release a trust hold.')
    profile = trust_profile_for(transaction_file)
    if profile.status != 'on_hold':
        raise ValueError('This trust file is not on hold.')
    shortfall = financial_shortfall_state(transaction_file)
    if shortfall['shortfall_cents'] > 0:
        raise ValueError(
            'This trust hold cannot be released while a financial shortfall of '
            f'{_plain_money(shortfall["shortfall_cents"])} remains '
            f'(Current Trust {_plain_money(shortfall["posted_balance_cents"])}; '
            f'Available cleared funds {_plain_money(shortfall["cleared_available_cents"])}). '
            'Resolve the shortfall before releasing the hold.'
        )
    previous_status = profile.status
    profile.status = 'open'
    profile.hold_reason = ''
    profile.updated_by = actor
    profile.save(update_fields=['status', 'hold_reason', 'updated_by', 'updated_at'])
    AuditLog.record(
        actor, 'Trust hold released', 'TransactionFile', transaction_file.pk,
        f'{transaction_file.file_number}: status {previous_status} -> open. '
        f'Reason: {reason}',
    )
    return profile


def chequing_receipts_editable(file):
    return (
        file.representation == 'buyer' and file.deal_type != 'new_home'
        and file.status in {'active', 'sold'} and file.review_status == 'approved'
        and not file.is_completed and not file.is_payout_locked
    )


@transaction.atomic
def record_non_trust_receipt(transaction_file, *, amount_cents, received_on,
                             source='buyer_commission', reference='', notes='',
                             payer='', method='', scan=None, actor=None,
                             cheque_date=None, deposited_on=None, received_time=None):
    """Record money received directly to chequing; never a trust entry."""
    _require_admin_actor(actor)
    transaction_file = TransactionFile.objects.select_for_update().get(pk=transaction_file.pk)
    if transaction_file.status == 'cancelled' or (
        transaction_file.representation == 'buyer' and transaction_file.is_payout_locked
    ):
        raise ValueError('Receipts are locked after payout or cancellation.')
    if amount_cents is None or amount_cents <= 0:
        raise ValueError('Enter a non-trust receipt amount greater than zero.')
    if received_on is None:
        raise ValueError('Enter the date the non-trust money was received.')
    _check_not_future(received_on, 'Received date')
    now = timezone.localtime()
    if received_on == now.date() and received_time and received_time > now.time():
        raise ValueError('Received time cannot be in the future.')
    if method != 'cheque':
        cheque_date = None
    _check_not_future(cheque_date, 'Cheque date for a confirmed receipt')
    if deposited_on:
        _check_not_future(deposited_on, 'Deposit date')
        if deposited_on < received_on or (cheque_date and deposited_on < cheque_date):
            raise ValueError('Deposit date cannot precede receipt or the cheque date.')
    if source not in dict(NonTrustReceipt.SOURCE_CHOICES):
        raise ValueError('Choose a valid non-trust receipt source.')
    if transaction_file_completed(transaction_file):
        raise ValueError('This file is Completed / 100% and locked against financial changes.')
    if transaction_file.status == 'void':
        raise ValueError('Non-trust receipts cannot be recorded on a voided file.')
    duplicate = NonTrustReceipt.objects.filter(
        file=transaction_file,
        source=source,
        amount_cents=amount_cents,
        received_on=received_on,
        reference__iexact=(reference or '').strip(),
    ).exists()
    if duplicate:
        raise ValueError(
            'A matching non-trust commission receipt was already recorded; '
            'this looks like a duplicate submission.'
        )
    receipt = NonTrustReceipt.objects.create(
        file=transaction_file, source=source, amount_cents=amount_cents,
        received_on=received_on, received_time=received_time,
        cheque_date=cheque_date, deposited_on=deposited_on,
        payer=(payer or '').strip(), payment_method=(method or '').strip(),
        reference=(reference or '').strip(), notes=(notes or '').strip(),
        scan=scan or '', created_by=actor,
    )
    AuditLog.record(
        actor, 'Non-trust receipt recorded', 'NonTrustReceipt', receipt.pk,
        f'{transaction_file.file_number}: {amount_cents} cents received outside trust '
        f'({receipt.get_source_display()}).',
    )
    if source == 'buyer_commission':
        from transactions.services import notify_brokerage_commission_received
        notify_brokerage_commission_received(
            transaction_file,
            event_reference=f'commission-received:non-trust:{receipt.pk}',
        )
    return receipt


@transaction.atomic
def correct_chequing_receipt(file, receipt_pk, *, actor, changes=None):
    """Retire one current entry and optionally post its corrected replacement."""
    _require_admin_actor(actor)
    file = TransactionFile.objects.select_for_update().get(pk=file.pk)
    if not chequing_receipts_editable(file):
        raise ValueError('This file is locked for receipt changes.')
    original = NonTrustReceipt.objects.select_for_update().filter(file=file, pk=receipt_pk).first()
    if not original:
        raise ValueError('This receipt has already changed. Reload the file.')
    if not NonTrustReceipt.objects.filter(file=file, pk=original.pk).update(removed_at=timezone.now()):
        raise ValueError('This receipt has already changed. Reload the file.')
    replacement = None
    if changes is not None:
        replacement = record_non_trust_receipt(
            file, actor=actor, source=original.source, payer=original.payer,
            method=original.payment_method, reference=original.reference,
            notes=original.notes, scan=original.scan.name,
            amount_cents=changes['amount_cents'], received_on=changes['received_on'],
            received_time=changes.get('received_time'), cheque_date=changes.get('cheque_date'),
            deposited_on=changes.get('deposited_on'),
        )
    AuditLog.record(
        actor, 'Chequing receipt edited' if replacement else 'Chequing receipt deleted',
        'NonTrustReceipt', original.pk,
        f'{file.file_number}: {original.amount_cents} cents removed from collection.'
        + (f' Replaced by receipt #{replacement.pk} for {replacement.amount_cents} cents.'
           if replacement else ''),
    )
    return replacement


# -- reports (all read-only, based on existing trust rows) -----------------

def _date_in_range(value, start, end):
    if value is None:
        return False
    if start and value < start:
        return False
    if end and value > end:
        return False
    return True


def receipts_journal(date_from=None, date_to=None, as_of=None):
    status_date = as_of if as_of is not None else date_to
    rows = []

    def _receipt_row(entry, kind):
        is_reversal = bool(entry.reverses_payout_id)
        if kind == 'deposit':
            returned = bool(not is_reversal and deposit_reversed_as_of(entry, status_date))
        else:
            returned = bool(
                not is_reversal and balance_payment_reversed_as_of(entry, status_date)
            )
        payer = trust_entry_payer_display(entry)
        cleared_effective = bool(
            entry.date_cleared
            and (status_date is None or entry.date_cleared <= status_date)
        )
        if is_reversal:
            classification = 'payout_reversal_credit'
            status = 'Payout reversal credit'
        elif returned and entry.reversal_payout.reversal_kind == 'correction':
            classification = 'corrected_receipt'
            status = 'Corrected'
        elif returned:
            classification = 'returned_cheque'
            status = 'Returned / NSF'
        elif cleared_effective:
            classification = 'ordinary_receipt'
            status = 'Cleared'
        else:
            classification = 'ordinary_receipt'
            status = 'Deposited / uncleared'
        deadline_info = entry_deadline_info(entry)
        return {
            'date': entry.date_deposited,
            'date_received': entry.date_received,
            # Never leak a later clearance date into a historical report.
            'date_cleared': entry.date_cleared if cleared_effective else None,
            'actual_date_cleared': entry.date_cleared,
            'file': entry.file,
            'file_number': entry.file.file_number or f'Draft {entry.file.pk}',
            'property_address': entry.file.address,
            'receipt_no': entry.receipt_no,
            'payer': payer,
            'method': entry.get_method_display(),
            'reference': entry.reference,
            'amount_cents': entry.amount_cents,
            'late': False if is_reversal else is_late_deposit(entry),
            'deadline': deadline_info['deadline'],
            'deadline_basis': deadline_info['basis'],
            'original_deadline': deadline_info['original_deadline'],
            'migrated': entry.migrated,
            'kind': kind,
            'entry': entry,
            'is_reversal': is_reversal,
            'reversal_of': entry.reverses_payout_id,
            'classification': classification,
            'status': status,
            'clearance_status': status,
        }

    for entry in TrustDeposit.objects.select_related('file').order_by(
        'date_deposited', 'pk',
    ):
        if not entry.is_posted or entry.amount_cents <= 0:
            continue
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        if status_date is not None and entry.date_deposited and entry.date_deposited > status_date:
            continue
        rows.append(_receipt_row(entry, 'deposit'))
    for entry in TrustBalancePayment.objects.select_related('file').order_by(
        'date_deposited', 'pk',
    ):
        if not entry.is_posted or entry.amount_cents <= 0:
            continue
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        if status_date is not None and entry.date_deposited and entry.date_deposited > status_date:
            continue
        rows.append(_receipt_row(entry, 'balance'))
    rows.sort(key=lambda row: (row['date'], row['file_number'], row['kind']))
    ordinary_total = sum(
        row['amount_cents'] for row in rows if not row['is_reversal']
    )
    reversal_credit_total = sum(
        row['amount_cents'] for row in rows if row['is_reversal']
    )
    return {
        'rows': rows,
        'total_cents': sum(row['amount_cents'] for row in rows),
        'ordinary_total_cents': ordinary_total,
        'reversal_credit_cents': reversal_credit_total,
        'count': len(rows),
        'date_from': date_from,
        'date_to': date_to,
        'as_of': status_date,
    }


def disbursements_journal(date_from=None, date_to=None, as_of=None):
    status_date = as_of if as_of is not None else date_to
    rows = []
    payouts = TrustPayout.objects.select_related('file').order_by(
        'reference', 'date_paid', 'pk',
    )
    numeric_refs = []
    for payout in payouts:
        bank_date = payout.ledger_date
        if payout.is_void or not payout.is_posted or not bank_date or not _date_in_range(bank_date, date_from, date_to):
            continue
        if as_of is not None and bank_date > as_of:
            continue
        ref = (payout.reference or '').strip()
        # Only cheque-like references are used for gap review; unrelated
        # electronic payment sequences are not treated as missing cheques.
        is_cheque_ref = (
            payout.method == 'cheque'
            or ref.upper().startswith('CHQ')
            or ref.upper().startswith('CHEQUE')
        )
        digits = ''.join(ch for ch in ref if ch.isdigit()) if is_cheque_ref else ''
        numeric = int(digits) if digits else None
        if numeric is not None:
            numeric_refs.append(numeric)
        if payout.is_credit_reversal:
            if payout.reversal_kind == 'correction' \
                    or payout.payment_type == 'correction_reversal':
                classification = 'correction_reversal'
                clearance_status = 'Documented correction reversal'
            elif payout.reverses_balance_payment_id and not payout.reverses_deposit_id:
                classification = 'balance_payment_reversal'
                clearance_status = 'Returned / NSF reversal'
            else:
                classification = 'deposit_return_nsf'
                clearance_status = 'Returned / NSF reversal'
            reversed_as_of = False
        else:
            classification = 'ordinary_disbursement'
            reversed_as_of = bool(payout_reversed_as_of(payout, status_date))
            if reversed_as_of:
                clearance_status = 'Reversed'
            elif payout.date_cleared and (
                status_date is None or payout.date_cleared <= status_date
            ):
                clearance_status = 'Cleared'
            else:
                clearance_status = 'Issued / outstanding'
        cleared_effective = bool(
            payout.date_cleared
            and (status_date is None or payout.date_cleared <= status_date)
        )
        is_buyer_resale_transfer = (
            payout.payment_type in {'listing_brokerage', 'seller_lawyer'}
            and payout.file.representation == 'buyer'
            and (payout.file.deal_type or 'resale') == 'resale'
            and not payout.is_credit_reversal
        )
        if is_buyer_resale_transfer:
            purpose_label = (
                'Deposit transferred to Listing Brokerage'
                if payout.payment_type == 'listing_brokerage'
                else "Deposit transferred to Seller's Lawyer"
            )
        elif (
            payout.payment_type == 'brokerage_account'
            and payout.file.representation == 'buyer'
            and (payout.file.deal_type or 'resale') == 'new_home'
            and not payout.is_credit_reversal
        ):
            purpose_label = 'Transfer to Chequing'
        else:
            purpose_label = payout.entry_type
        rows.append({
            'date': bank_date,
            'date_cleared': payout.date_cleared if cleared_effective else None,
            'actual_date_cleared': payout.date_cleared,
            'file': payout.file,
            'file_number': payout.file.file_number or f'Draft {payout.file.pk}',
            'property_address': payout.file.address,
            'payee': payout.paid_to,
            'purpose': purpose_label,
            'method': payout.get_method_display(),
            'reference': ref,
            'numeric_ref': numeric,
            'clearance_status': clearance_status,
            'status': clearance_status,
            'classification': classification,
            'is_credit_reversal': payout.is_credit_reversal,
            'is_reversed_as_of': reversed_as_of,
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
    ordinary_total = sum(
        row['amount_cents'] for row in rows if not row['is_credit_reversal']
    )
    credit_reversal_total = sum(
        row['amount_cents'] for row in rows if row['is_credit_reversal']
    )
    return {
        'rows': rows,
        'total_cents': sum(row['amount_cents'] for row in rows),
        'ordinary_total_cents': ordinary_total,
        'credit_reversal_total_cents': credit_reversal_total,
        'count': len(rows),
        'gap_count': sum(1 for row in rows if row['gap_before']),
        'gap_note': 'Possible gaps in cheque/reference numbering are flagged for review; a gap is not necessarily an error.',
        'date_from': date_from,
        'date_to': date_to,
        'as_of': status_date,
    }


def _user_label(user):
    if user is None:
        return ''
    return (user.get_full_name() or user.username or '').strip()


def adjustments_journal(date_from=None, date_to=None, as_of=None, file=None):
    """Signed standalone adjustments and reversals breakdown, never ordinary receipts."""
    status_date = as_of if as_of is not None else date_to
    rows = []
    for model, kind, label in (
        (TrustDeposit, 'deposit', 'Trust deposit adjustment'),
        (TrustBalancePayment, 'balance', 'Balance payment adjustment'),
    ):
        queryset = model.objects.select_related('file', 'created_by').order_by(
            'date_deposited', 'pk',
        )
        if file is not None:
            queryset = queryset.filter(
                file_id=file.pk if hasattr(file, 'pk') else file,
            )
        for entry in queryset:
            if entry.is_void or not entry.is_posted or (entry.amount_cents or 0) >= 0:
                continue
            if not _date_in_range(entry.date_deposited, date_from, date_to):
                continue
            if status_date is not None and entry.date_deposited and entry.date_deposited > status_date:
                continue
            if kind == 'deposit':
                related = TrustPayout.objects.filter(reverses_deposit=entry).first()
            else:
                related = TrustPayout.objects.filter(
                    reverses_balance_payment=entry,
                ).first()
            related_text = (
                f'Reversal payout #{related.pk}'
                + (f' ({related.reference})' if related.reference else '')
                if related is not None else ''
            )
            rows.append({
                'date': entry.date_deposited,
                'effective_date': entry.date_deposited,
                'file': entry.file,
                'file_number': entry.file.file_number or f'Draft {entry.file.pk}',
                'property_address': entry.file.address,
                'original_reference': entry.reference,
                'reference': entry.reference,
                'adjustment_type': label,
                'kind': kind,
                'amount_cents': entry.amount_cents,
                'signed_cents': entry.amount_cents,
                'debit_cents': abs(entry.amount_cents),
                'credit_cents': None,
                'debit_credit': 'Debit',
                'reason': (entry.notes or '').strip(),
                'administrator': _user_label(entry.created_by),
                'created_at': entry.created_at,
                'related_reversal': related_text,
                'related_reversal_id': related.pk if related is not None else None,
                'entry': entry,
                'is_reversal': False,
            })
    rows.sort(key=lambda row: (row['date'], row['file_number'], row['kind']))
    net = sum(row['signed_cents'] for row in rows)
    return {
        'rows': rows,
        'net_cents': net,
        'total_cents': net,
        'debit_total_cents': abs(net),
        'count': len(rows),
        'date_from': date_from,
        'date_to': date_to,
        'as_of': status_date,
    }


def journal_reconciliation(date_from=None, date_to=None, as_of=None,
                           receipts=None, disbursements=None, adjustments=None):
    """Prove opening + every ledger movement classification = closing = trial balance."""
    status_as_of = as_of if as_of is not None else date_to
    if receipts is None:
        receipts = receipts_journal(date_from, date_to, as_of=as_of)
    if disbursements is None:
        disbursements = disbursements_journal(date_from, date_to, as_of=as_of)
    if adjustments is None:
        adjustments = adjustments_journal(date_from, date_to, as_of=as_of)
    ledger_dates = [value for value in (status_as_of, date_to) if value is not None]
    ledger_to = min(ledger_dates) if ledger_dates else None
    opening_cents = (
        actual_portal_trust_balance_cents(date_from - timedelta(days=1))
        if date_from is not None else 0
    )
    report = trust_account_report(
        date_from=date_from, date_to=ledger_to,
    )
    ledger_closing_cents = report['closing_total_cents']
    trial_closing_cents = trust_ledger_trial_balance(
        as_of=ledger_to if ledger_to is not None else date.max,
    )['all_total_cents']
    ordinary_receipts_cents = receipts.get('ordinary_total_cents')
    if ordinary_receipts_cents is None:
        ordinary_receipts_cents = receipts['total_cents'] - sum(
            row['amount_cents'] for row in receipts['rows'] if row.get('is_reversal')
        )
    payout_reversal_credit_cents = receipts.get('reversal_credit_cents')
    if payout_reversal_credit_cents is None:
        payout_reversal_credit_cents = sum(
            row['amount_cents'] for row in receipts['rows'] if row.get('is_reversal')
        )
    ordinary_disbursements_cents = disbursements.get('ordinary_total_cents')
    if ordinary_disbursements_cents is None:
        ordinary_disbursements_cents = disbursements['total_cents'] - sum(
            row['amount_cents'] for row in disbursements['rows']
            if row.get('is_credit_reversal')
        )
    credit_reversal_debits_cents = disbursements.get('credit_reversal_total_cents')
    if credit_reversal_debits_cents is None:
        credit_reversal_debits_cents = sum(
            row['amount_cents'] for row in disbursements['rows']
            if row.get('is_credit_reversal')
        )
    adjustments_net_cents = adjustments.get('net_cents', adjustments['total_cents'])
    calculated_closing_cents = (
        opening_cents
        + receipts['total_cents']
        - disbursements['total_cents']
        + adjustments_net_cents
    )
    difference_cents = calculated_closing_cents - ledger_closing_cents
    trial_difference_cents = trial_closing_cents - ledger_closing_cents
    ledger_matches_trial = trial_difference_cents == 0
    reconciled = difference_cents == 0 and ledger_matches_trial
    discrepancy_for_label = (
        difference_cents if difference_cents != 0 else trial_difference_cents
    )
    status_label = (
        'Ledger totals matched'
        if reconciled
        else f'Ledger discrepancy — {_plain_money(discrepancy_for_label)}'
    )
    return {
        'date_from': date_from,
        'date_to': date_to,
        'as_of': status_as_of,
        'opening_cents': opening_cents,
        'ordinary_receipts_cents': ordinary_receipts_cents,
        'payout_reversal_credit_cents': payout_reversal_credit_cents,
        'receipts_total_cents': receipts['total_cents'],
        'ordinary_disbursements_cents': ordinary_disbursements_cents,
        'credit_reversal_debits_cents': credit_reversal_debits_cents,
        'disbursements_total_cents': disbursements['total_cents'],
        'adjustments_net_cents': adjustments_net_cents,
        'additional_reversals_cents': 0,
        'calculated_closing_cents': calculated_closing_cents,
        'ledger_closing_cents': ledger_closing_cents,
        'trial_balance_closing_cents': trial_closing_cents,
        'difference_cents': difference_cents,
        'trial_difference_cents': trial_difference_cents,
        'ledger_matches_trial_balance': ledger_matches_trial,
        'reconciled': reconciled,
        'status_label': status_label,
        'receipts': receipts,
        'disbursements': disbursements,
        'adjustments': adjustments,
    }


def outstanding_items(as_of=None):
    """Outstanding items as of a historical date when supplied.

    A cheque that cleared or was reversed after ``as_of`` was still outstanding
    on that date; an item that had not occurred yet is excluded. Individually
    voided pending entries are included only for dates before their void.
    """
    undeposited, uncleared, uncleared_cheques = [], [], []
    for entry in TrustDeposit.objects.select_related('file').order_by('date_received', 'pk'):
        if not entry.is_posted and entry.amount_cents:
            if entry_voided_as_of(entry, as_of):
                continue
            if as_of is not None and entry.date_received and entry.date_received > as_of:
                continue
            undeposited.append({
                'kind': 'Deposit / cheque', 'entry': entry, 'file': entry.file,
                'date': entry.date_received, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
        elif entry.is_posted and entry.amount_cents > 0:
            if as_of is not None and entry.date_deposited and entry.date_deposited > as_of:
                continue
            if deposit_reversed_as_of(entry, as_of):
                continue
            if entry.date_cleared is None or (as_of is not None and entry.date_cleared > as_of):
                uncleared.append({
                    'kind': 'Deposit', 'entry': entry, 'file': entry.file,
                    'date': entry.date_deposited, 'amount_cents': entry.amount_cents,
                    'reference': entry.reference,
                })
    for entry in TrustBalancePayment.objects.select_related('file').order_by('date_received', 'pk'):
        if not entry.is_posted and entry.amount_cents:
            if entry_voided_as_of(entry, as_of):
                continue
            if as_of is not None and entry.date_received and entry.date_received > as_of:
                continue
            undeposited.append({
                'kind': 'Balance payment', 'entry': entry, 'file': entry.file,
                'date': entry.date_received, 'amount_cents': entry.amount_cents,
                'reference': entry.reference,
            })
        elif entry.is_posted and entry.amount_cents > 0:
            if as_of is not None and entry.date_deposited and entry.date_deposited > as_of:
                continue
            if balance_payment_reversed_as_of(entry, as_of):
                continue
            if entry.date_cleared is None or (as_of is not None and entry.date_cleared > as_of):
                uncleared.append({
                    'kind': 'Balance payment', 'entry': entry, 'file': entry.file,
                    'date': entry.date_deposited, 'amount_cents': entry.amount_cents,
                    'reference': entry.reference,
                })
    for payout in TrustPayout.objects.select_related('file').order_by('date_paid', 'pk'):
        if not payout.is_posted or payout.is_void or payout.is_credit_reversal:
            continue
        if as_of is not None and payout.date_paid and payout.date_paid > as_of:
            continue
        if payout_reversed_as_of(payout, as_of):
            continue
        if payout.date_cleared is None or (as_of is not None and payout.date_cleared > as_of):
            uncleared_cheques.append({
                'kind': payout.entry_type, 'entry': payout, 'file': payout.file,
                'date': payout.date_paid, 'amount_cents': abs(payout.amount_cents),
                'reference': payout.reference,
                'date_cleared': payout.date_cleared,
            })
    return {
        'undeposited': undeposited,
        'uncleared_deposits': uncleared,
        'uncleared_payouts': uncleared_cheques,
        'count': len(undeposited) + len(uncleared) + len(uncleared_cheques),
        'as_of': as_of,
    }

def late_deposits(date_from=None, date_to=None, as_of=None):
    as_of = as_of or timezone.localdate()
    rows = []
    source_queryset = dict(
        is_void=False,
        date_received__isnull=False,
        date_deposited__isnull=False,
        amount_cents__gt=0,
        reverses_payout__isnull=True,
    )
    sources = list(TrustDeposit.objects.select_related('file').filter(
        **source_queryset,
    ).order_by('date_received', 'pk'))
    sources += list(TrustBalancePayment.objects.select_related('file').filter(
        **source_queryset,
    ).order_by('date_received', 'pk'))
    for entry in sources:
        if not _date_in_range(entry.date_deposited, date_from, date_to):
            continue
        if as_of and entry.date_deposited > as_of:
            continue
        deadline_info = entry_deadline_info(entry)
        deadline = deadline_info['deadline']
        if deadline and entry.date_deposited > deadline:
            rows.append({
                'file': entry.file,
                'file_number': entry.file.file_number or f'Draft {entry.file.pk}',
                'address': entry.file.address,
                'date_received': entry.date_received,
                'deadline': deadline,
                'deadline_basis': deadline_info['basis'],
                'original_deadline': deadline_info['original_deadline'],
                'date_deposited': entry.date_deposited,
                'days_late': (entry.date_deposited - deadline).days,
                'note': entry.notes,
                'payer': trust_entry_payer_display(entry),
                'administrator': (
                    entry.created_by.get_full_name() or entry.created_by.username
                    if entry.created_by else ''
                ),
                'amount_cents': entry.amount_cents,
                'entry': entry,
            })
    pending_overdue = []
    pending_sources = list(TrustDeposit.objects.select_related('file').filter(
        date_received__isnull=False, date_deposited__isnull=True,
        amount_cents__gt=0, reverses_payout__isnull=True,
    ).order_by('date_received', 'pk'))
    pending_sources += list(TrustBalancePayment.objects.select_related('file').filter(
        date_received__isnull=False, date_deposited__isnull=True,
        amount_cents__gt=0, reverses_payout__isnull=True,
    ).order_by('date_received', 'pk'))
    pending_sources.sort(key=lambda entry: (entry.date_received, entry.pk))
    for entry in pending_sources:
        if entry_voided_as_of(entry, as_of):
            continue
        deadline_info = entry_deadline_info(entry)
        deadline = deadline_info['deadline']
        if deadline and deadline < as_of and (not date_from or deadline >= date_from) \
                and (not date_to or deadline <= date_to):
            pending_overdue.append({
                'file': entry.file,
                'file_number': entry.file.file_number or f'Draft {entry.file.pk}',
                'address': entry.file.address,
                'date_received': entry.date_received,
                'deadline': deadline,
                'deadline_basis': deadline_info['basis'],
                'original_deadline': deadline_info['original_deadline'],
                'date_deposited': None,
                'days_late': (as_of - deadline).days,
                'note': entry.notes,
                'payer': trust_entry_payer_display(entry),
                'administrator': (
                    entry.created_by.get_full_name() or entry.created_by.username
                    if entry.created_by else ''
                ),
                'amount_cents': entry.amount_cents,
                'entry': entry,
            })
    rows.sort(key=lambda row: (row['date_deposited'], row['file_number']))
    return {
        'rows': rows,
        'count': len(rows),
        'pending_overdue': pending_overdue,
        'pending_count': len(pending_overdue),
        'date_from': date_from,
        'date_to': date_to,
    }


def stale_balances(days=None, as_of=None):
    as_of = as_of or timezone.localdate()
    if days is None:
        days = BusinessConfig.get_singleton().trust_stale_days or 90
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
                'file_number': transaction_file.file_number or f'Draft {transaction_file.pk}',
                'address': transaction_file.address,
                'balance_cents': balance,
                'last_activity': last_date,
                'days_inactive': (as_of - last_date).days,
                'trust_status': (
                    profile.get_status_display() if profile is not None else 'Open'
                ),
            })
    rows.sort(key=lambda row: (-row['days_inactive'], row['file_number']))
    return {'rows': rows, 'count': len(rows), 'days': days, 'as_of': as_of}


def file_trust_summary(transaction_file):
    from billing.services import billing_sides_summary, billing_totals_summary
    from agents.models import AgentCommissionRecord
    from transactions.models import AgentPayout

    sides = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides)
    trust_rows = trust_transactions(transaction_file)
    profile = getattr(transaction_file, 'trust_profile', None)
    attachments = []
    for deposit in transaction_file.trust_deposits.all():
        if deposit.scan:
            attachments.append({'label': f'Deposit #{deposit.pk}', 'file': deposit.scan})
        if deposit.late_proof:
            attachments.append({'label': f'Deposit #{deposit.pk} late payment proof', 'file': deposit.late_proof})
    for payment in transaction_file.trust_balance_payments.all():
        if payment.scan:
            attachments.append({'label': f'Balance #{payment.pk}', 'file': payment.scan})
        if payment.late_proof:
            attachments.append({'label': f'Balance #{payment.pk} late payment proof', 'file': payment.late_proof})
    for payout in transaction_file.trust_payouts.all():
        if payout.scan:
            attachments.append({'label': f'Payout #{payout.pk}', 'file': payout.scan})
    for receipt in transaction_file.non_trust_receipts.all():
        if getattr(receipt, 'scan', None):
            attachments.append({'label': f'Commission received #{receipt.pk}', 'file': receipt.scan})
    historical_trust_agent_payments = [
        {
            'agent': payout.created_by.get_full_name() if payout.created_by else '',
            'amount_cents': payout.amount_cents,
            'date': payout.date_paid,
            'payee': payout.paid_to,
            'from_chequing_note': False,
        }
        for payout in transaction_file.trust_payouts.all()
        if payout.payment_type == 'agent_payout'
    ]
    chequing_agent_payments = [
        {
            'agent': payout.agent.full_name,
            'amount_cents': payout.net_payout_cents,
            'date': payout.payout_date,
            'payee': payout.agent.full_name,
            'reference': payout.reference,
            'kind': payout.kind,
            'from_chequing_note': True,
        }
        for payout in transaction_file.agent_payouts.select_related('agent').all()
    ]
    outside_payments = [
        {
            'payee': payout.paid_to,
            'amount_cents': payout.amount_cents,
            'date': payout.date_paid,
            'reference': payout.reference,
            'status': payout.status_label,
        }
        for payout in transaction_file.trust_payouts.all()
        if payout.payment_type == 'outside_brokerage'
    ]
    audit_rows = list(
        AuditLog.objects.filter(
            object_id=str(transaction_file.pk),
            object_type__in=['TransactionFile', 'TrustFileProfile', 'TrustDeposit',
                             'TrustBalancePayment', 'TrustPayout', 'NonTrustReceipt'],
        ).order_by('-created_at')[:20]
    )
    from transactions.services import buyer_commission_collection_summary
    commission_collection = buyer_commission_collection_summary(
        transaction_file, expected_cents=totals.get('total_cents') or 0,
    )
    return {
        'file': transaction_file,
        'profile': profile,
        'representation': transaction_file.get_representation_display(),
        'deal_type': transaction_file.get_deal_type_display(),
        'assigned_agents': transaction_file.assigned_agents_label,
        'billing_sides': sides,
        'commission_totals': totals,
        'commission_records': list(
            transaction_file.commission_records.select_related('agent').all()
        ),
        'trust_rows': trust_rows,
        'current_balance_cents': trust_rows[-1]['balance_cents'] if trust_rows else 0,
        'cleared_available_cents': cleared_available_cents(transaction_file),
        'financial_shortfall': financial_shortfall_state(transaction_file),
        'paid_out_cents': sum(
            abs(payout.amount_cents) for payout in transaction_file.trust_payouts.all()
            if payout.is_posted
        ),
        'trust_deposits': list(transaction_file.trust_deposits.all()),
        'trust_balance_payments': list(transaction_file.trust_balance_payments.all()),
        'trust_payouts': list(transaction_file.trust_payouts.all()),
        'refunds': [
            payout for payout in transaction_file.trust_payouts.all()
            if payout.payment_type in {'deposit_refund', 'trust_return'}
        ],
        'adjustments': [
            row for row in trust_rows if row.get('type_label') == 'Adjustment'
        ],
        'adjustment_details': adjustments_journal(file=transaction_file)['rows'],
        'reversals': [
            row for row in trust_rows
            if 'reversal' in (row.get('type_label') or '').lower()
            or 'nsf' in (row.get('type_label') or '').lower()
        ],
        'outside_brokerage_payments': outside_payments,
        'agent_payments': historical_trust_agent_payments,
        'chequing_agent_payments': chequing_agent_payments,
        'commission_snapshots': list(transaction_file.commission_snapshots.all()),
        'non_trust_receipts': list(transaction_file.non_trust_receipts.all()),
        'commission_collection': commission_collection,
        'attachments': attachments,
        'audit_rows': audit_rows,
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


def year_end_package(fiscal_year_end=None, today=None):
    today = today or timezone.localdate()
    if fiscal_year_end is None:
        _, fiscal_year_end = fiscal_year_bounds(today)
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

    def _period_state(month_end):
        month_start = date(month_end.year, month_end.month, 1)
        if month_end < today:
            return 'previous'
        if month_start <= today <= month_end:
            return 'current'
        return 'future'

    def _period_label(state):
        return {
            'previous': 'Completed month',
            'current': 'In progress',
            'future': 'Not due yet',
        }.get(state, '')

    active_locks = list(
        TrustPeriodLock.objects.filter(
            month_end__gte=start, month_end__lte=fiscal_year_end,
            unlocked_at__isnull=True,
        ).order_by('month_end')
    )
    active_lock_by_month = {lock.month_end: lock for lock in active_locks}
    trial_balances = []
    for month_end in month_ends:
        report = trust_ledger_trial_balance(as_of=month_end)
        state = _period_state(month_end)
        trial_balances.append({
            'month_end': month_end,
            'trial_balance': report,
            'total_cents': report['all_total_cents'],
            'period_state': state,
            'period_status': _period_label(state),
            'is_projected': state == 'future',
        })
    reconciliations = list(
        QuickBooksReconciliation.objects.filter(
            month_end__gte=start, month_end__lte=fiscal_year_end,
        ).order_by('month_end')
    )
    # Reuse the authoritative date-filtered file ledger report. It includes
    # files with opening balances even when there is no activity in the year.
    report = trust_account_report(date_from=start, date_to=fiscal_year_end)
    file_ledgers = []
    for group in report['groups']:
        transaction_file = group['file']
        if group['opening_cents'] == 0 and group['closing_cents'] == 0 and not group['rows']:
            continue
        file_ledgers.append({
            'file': transaction_file,
            'file_number': transaction_file.file_number or f'Draft {transaction_file.pk}',
            'property_address': transaction_file.address,
            'opening_cents': group['opening_cents'],
            'closing_cents': group['closing_cents'],
            'rows': group['rows'],
            'activity_count': len(group['rows']),
            'carried_forward_only': group.get('carried_forward_only', False),
        })
    migrations = list(
        TrustMigrationReview.objects.select_related('approved_by', 'created_by')
        .filter(cutover_date__lte=fiscal_year_end)[:12]
    )
    recon_by_month = {recon.month_end: recon for recon in reconciliations}
    reconciliation_months = []
    missing_recon_months = []
    missing_evidence_months = []
    difference_months = []
    review_required_months = []
    in_progress_months = []
    future_months = []
    for month_end in month_ends:
        period_state = _period_state(month_end)
        recon = recon_by_month.get(month_end)
        actual = actual_portal_trust_balance_cents(month_end)
        has_evidence = bool(recon.uploaded_file) if recon is not None else False
        difference = (
            recon.difference_for_portal(actual) if recon is not None else None
        )
        active_lock = active_lock_by_month.get(month_end)
        raw_status = recon.status_for(actual) if recon is not None else ''
        if period_state == 'future':
            future_months.append(month_end)
            status_code = 'not_due_yet'
            status_label = 'Not due yet'
            actual_display = None
        elif period_state == 'current':
            in_progress_months.append(month_end)
            status_code = 'in_progress'
            status_label = 'In progress'
            actual_display = actual
        else:
            if active_lock is not None:
                status_code = 'locked'
                status_label = 'Locked'
            elif recon is None:
                status_code = 'reconciliation_required'
                status_label = 'Reconciliation required'
                missing_recon_months.append(month_end)
            elif raw_status == 'Reconciled':
                status_code = 'reconciled'
                status_label = 'Reconciled'
            elif raw_status == 'Discrepancy':
                status_code = 'difference_detected'
                status_label = 'Difference detected'
            elif raw_status == 'Supporting Document Required':
                status_code = 'supporting_evidence_required'
                status_label = 'Supporting evidence required'
            elif raw_status == 'Review Required':
                status_code = 'review_required'
                status_label = 'Review required'
            elif raw_status == 'Incomplete':
                status_code = 'reconciliation_required'
                status_label = 'Reconciliation required'
            else:
                status_code = 'reconciliation_required'
                status_label = 'Reconciliation required'
            actual_display = actual
            if recon is not None:
                if not has_evidence:
                    missing_evidence_months.append(month_end)
                if difference not in (0, None):
                    difference_months.append(month_end)
                if status_code == 'review_required':
                    review_required_months.append(month_end)
        reconciliation_months.append({
            'month_end': month_end,
            'period_state': period_state,
            'period_status': _period_label(period_state),
            'actual_portal_cents': actual_display,
            'projected_portal_cents': actual if period_state == 'future' else None,
            'quickbooks_cents': (
                recon.trust_account_balance_cents if recon is not None else None
            ),
            'difference_cents': difference,
            'has_evidence': has_evidence,
            'status': status_label,
            'status_code': status_code,
            'raw_status': raw_status,
            'recon': recon,
            'locked': active_lock is not None,
        })
    previous_months = [
        item for item in reconciliation_months
        if item['period_state'] == 'previous'
    ]
    previous_codes = [item['status_code'] for item in previous_months]
    if not previous_months:
        if in_progress_months:
            quickbooks_status_code = 'in_progress'
            quickbooks_status_label = 'In progress'
        else:
            quickbooks_status_code = 'not_due_yet'
            quickbooks_status_label = 'Not due yet'
        quickbooks_pending = False
    elif 'reconciliation_required' in previous_codes:
        quickbooks_status_code = 'reconciliation_required'
        quickbooks_status_label = 'Reconciliation required'
        quickbooks_pending = True
    elif 'difference_detected' in previous_codes:
        quickbooks_status_code = 'difference_detected'
        quickbooks_status_label = 'Difference detected'
        quickbooks_pending = True
    elif 'review_required' in previous_codes:
        quickbooks_status_code = 'review_required'
        quickbooks_status_label = 'Review required'
        quickbooks_pending = True
    elif 'supporting_evidence_required' in previous_codes:
        quickbooks_status_code = 'supporting_evidence_required'
        quickbooks_status_label = 'Supporting evidence required'
        quickbooks_pending = True
    elif all(code == 'locked' for code in previous_codes):
        quickbooks_status_code = 'locked'
        quickbooks_status_label = 'Locked'
        quickbooks_pending = False
    else:
        quickbooks_status_code = 'reconciled'
        quickbooks_status_label = 'Reconciled'
        quickbooks_pending = False
    fiscal_year_in_progress = fiscal_year_end >= today
    messages = []
    if missing_recon_months:
        messages.append(
            'Reconciliation required for: ' + ', '.join(
                f'{value:%B %Y}' for value in missing_recon_months
            ) + '.'
        )
    if missing_evidence_months:
        messages.append(
            'Supporting reconciliation evidence required for: ' + ', '.join(
                f'{value:%B %Y}' for value in missing_evidence_months
            ) + '.'
        )
    if difference_months:
        messages.append(
            'Unresolved reconciliation differences remain for: ' + ', '.join(
                f'{value:%B %Y}' for value in difference_months
            ) + '.'
        )
    if review_required_months:
        messages.append(
            'Months requiring renewed reconciliation review: ' + ', '.join(
                f'{value:%B %Y}' for value in review_required_months
            ) + '.'
        )
    if fiscal_year_in_progress:
        status_code = 'in_progress'
        status_label = 'In progress'
        complete = False
        messages.append(
            'Fiscal year in progress. Year-end package incomplete until the '
            'fiscal year ends and all required reconciliation conditions are '
            'satisfied.'
        )
    elif review_required_months:
        status_code = 'review_required'
        status_label = 'Review required'
        complete = False
    elif missing_recon_months or missing_evidence_months or difference_months \
            or any(code not in {'reconciled', 'locked'} for code in previous_codes):
        status_code = 'incomplete'
        status_label = 'Incomplete'
        complete = False
    else:
        status_code = 'complete'
        status_label = 'Complete'
        complete = True
    if not complete and not fiscal_year_in_progress:
        messages.append(
            'This year-end package is incomplete. Do not present it as complete '
            'until all reconciliation items are resolved.'
        )
    reconciliation_completeness = {
        'complete': complete,
        'status_code': status_code,
        'status_label': status_label,
        'fiscal_year_in_progress': fiscal_year_in_progress,
        'months': reconciliation_months,
        'missing_reconciliation_months': missing_recon_months,
        'missing_evidence_months': missing_evidence_months,
        'difference_months': difference_months,
        'review_required_months': review_required_months,
        'in_progress_months': in_progress_months,
        'future_months': future_months,
        'not_due_months': future_months,
        'quickbooks_status_code': quickbooks_status_code,
        'quickbooks_status_label': quickbooks_status_label,
        'quickbooks_reconciliation_pending': quickbooks_pending,
        'messages': messages,
        'today': today,
    }
    receipts = receipts_journal(start, fiscal_year_end, as_of=fiscal_year_end)
    disbursements = disbursements_journal(start, fiscal_year_end, as_of=fiscal_year_end)
    adjustments = adjustments_journal(start, fiscal_year_end, as_of=fiscal_year_end)
    journal_recon = journal_reconciliation(
        start, fiscal_year_end, as_of=fiscal_year_end,
        receipts=receipts, disbursements=disbursements, adjustments=adjustments,
    )
    if not journal_recon['reconciled']:
        if reconciliation_completeness['status_code'] == 'complete':
            reconciliation_completeness['status_code'] = 'incomplete'
            reconciliation_completeness['status_label'] = 'Incomplete'
        reconciliation_completeness['complete'] = False
        discrepancy_message = (
            f'Internal ledger discrepancy — '
            f'{_plain_money(journal_recon["difference_cents"])}. '
            'Do not present this year-end package as complete until the journals '
            'and ledger reconcile.'
        )
        if discrepancy_message not in reconciliation_completeness['messages']:
            reconciliation_completeness['messages'].append(discrepancy_message)
    opening_total_cents = sum(item['opening_cents'] for item in file_ledgers)
    closing_total_cents = sum(item['closing_cents'] for item in file_ledgers)
    ledger_credit_total_cents = sum(
        row.get('credit_cents') or 0
        for ledger in file_ledgers for row in ledger['rows']
    )
    ledger_debit_total_cents = sum(
        row.get('debit_cents') or 0
        for ledger in file_ledgers for row in ledger['rows']
    )
    ledger_adjustment_debit_total_cents = sum(
        row.get('debit_cents') or 0
        for ledger in file_ledgers for row in ledger['rows']
        if getattr(row.get('entry'), 'is_adjustment', False)
    )
    ledger_payout_debit_total_cents = (
        ledger_debit_total_cents - ledger_adjustment_debit_total_cents
    )
    trial_closing_total_cents = trial_balances[-1]['total_cents'] if trial_balances else 0
    trial_opening_total_cents = trust_ledger_trial_balance(
        as_of=start - timedelta(days=1),
    )['all_total_cents']
    validation = {
        'closing_total_matches_trial_balance': closing_total_cents == trial_closing_total_cents,
        'opening_total_matches_previous_close': opening_total_cents == trial_opening_total_cents,
        'receipts_match_ledger_credits': receipts['total_cents'] == ledger_credit_total_cents,
        'disbursements_match_ledger_debits': disbursements['total_cents'] == ledger_payout_debit_total_cents,
        'adjustments_match_ledger_debits': abs(adjustments['net_cents']) == ledger_adjustment_debit_total_cents,
        'journal_reconciliation_matched': journal_recon['reconciled'],
        'ledger_discrepancy_cents': journal_recon['difference_cents'],
        'ledger_status_label': journal_recon['status_label'],
        'trial_closing_total_cents': trial_closing_total_cents,
        'file_ledger_closing_total_cents': closing_total_cents,
        'trial_opening_total_cents': trial_opening_total_cents,
        'file_ledger_opening_total_cents': opening_total_cents,
    }
    return {
        'fiscal_year_start': start,
        'fiscal_year_end': fiscal_year_end,
        'fiscal_year_in_progress': fiscal_year_in_progress,
        'today': today,
        'month_ends': month_ends,
        'trial_balances': trial_balances,
        'receipts': receipts,
        'disbursements': disbursements,
        'adjustments': adjustments,
        'journal_reconciliation': journal_recon,
        'outstanding': outstanding_items(as_of=fiscal_year_end),
        'file_ledgers': file_ledgers,
        'reconciliations': reconciliations,
        'reconciliation_completeness': reconciliation_completeness,
        'validation': validation,
        'migration_reviews': migrations,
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


def record_migration_review(*, cutover_date, portal_trust_balance_cents=None,
                            quickbooks_trust_balance_cents,
                            unresolved_issues='', notes='', approve=False,
                            actor=None):
    """Record an administrator cut-over review; never trusts manual portal balance.

    The actual portal balance is always recalculated from the authoritative
    trial-balance service as of the cut-over date. Any submitted portal value
    is ignored. Blank QuickBooks balance is stored as missing, not zero.
    """
    _require_admin_actor(actor)
    if cutover_date is None:
        raise ValueError('Enter the historical migration cut-over date.')
    actual_portal = actual_portal_trust_balance_cents(cutover_date)
    current_fingerprint = ledger_fingerprint(cutover_date)
    review = TrustMigrationReview.objects.create(
        cutover_date=cutover_date,
        portal_trust_balance_cents=actual_portal,
        quickbooks_trust_balance_cents=quickbooks_trust_balance_cents,
        unresolved_issues=(unresolved_issues or '').strip(),
        notes=(notes or '').strip(),
        ledger_fingerprint=current_fingerprint,
        ledger_fingerprint_version=LEDGER_FINGERPRINT_VERSION,
        created_by=actor,
    )
    if approve:
        today = timezone.localdate()
        if cutover_date > today:
            review.approved = False
            review.save(update_fields=['approved'])
            raise ValueError(
                'Migration cannot be marked complete for a future cut-over date.'
            )
        if review.quickbooks_trust_balance_cents is None:
            review.approved = False
            review.save(update_fields=['approved'])
            raise ValueError(
                'Migration cannot be marked complete until an explicit QuickBooks balance is entered.'
            )
        if review.difference_cents != 0 or review.unresolved_issues:
            review.approved = False
            review.save(update_fields=['approved'])
            raise ValueError(
                'Migration cannot be marked complete until the actual portal and '
                'QuickBooks balances agree and unresolved issues are cleared.'
            )
        review.approved = True
        review.approved_by = actor
        review.approved_at = timezone.now()
        review.save(update_fields=['approved', 'approved_by', 'approved_at'])
    AuditLog.record(
        actor, 'Trust historical migration reviewed', 'TrustMigrationReview', review.pk,
        f'Cut-over {cutover_date}: actual portal {review.portal_trust_balance_cents} cents, '
        f'QuickBooks {review.quickbooks_trust_balance_cents} cents, '
        f'difference {review.difference_cents} cents, ledger revision '
        f'{current_fingerprint}; {review.approved_status}.',
    )
    return review

def record_outside_brokerage_agreement(transaction_file, *,
                                       original_entitlement_cents,
                                       agreed_amount_cents, agreement_date,
                                       supporting_document=None, reason='',
                                       commission_snapshot=None, actor=None):
    """Record an administrator-only agreed outside-brokerage settlement.

    The original Billing/commission calculation is never rewritten. Posting
    releases remain under the existing outside-brokerage workflow until the
    brokerage/accountant confirms any additional shortfall-release authority.
    """
    _require_admin_actor(actor)
    from transactions.models import CommissionCalculationSnapshot, OutsideBrokerageAgreement
    if original_entitlement_cents is None or original_entitlement_cents < 0:
        raise ValueError('Enter a non-negative original outside brokerage entitlement.')
    if agreed_amount_cents is None or agreed_amount_cents < 0:
        raise ValueError('Agreed settlement amount cannot be negative.')
    if agreed_amount_cents > original_entitlement_cents:
        raise ValueError('Agreed settlement amount cannot exceed the original entitlement.')
    if agreement_date is None:
        raise ValueError('Enter the agreement date.')
    _check_not_future(agreement_date, 'Agreement date')
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Enter the reason or explanation for the agreement.')
    if supporting_document is not None:
        suffix = '.' + supporting_document.name.rsplit('.', 1)[-1].lower() if '.' in supporting_document.name else ''
        if suffix not in {'.pdf', '.jpg', '.jpeg', '.png'}:
            raise ValueError('Agreement supporting documents must be PDF, JPG or PNG files.')
        if supporting_document.size > 10 * 1024 * 1024:
            raise ValueError('Agreement supporting documents must be 10 MB or smaller.')
    already_paid = _outside_brokerage_paid_cents(transaction_file)
    if agreed_amount_cents < already_paid:
        raise ValueError(
            'The agreement cannot reduce the outside brokerage amount below payments '
            'already recorded. Use the authorized correction workflow instead.'
        )
    if commission_snapshot is None:
        commission_snapshot = CommissionCalculationSnapshot.objects.filter(
            file=transaction_file,
        ).order_by('-version', '-pk').first()
        if commission_snapshot is None:
            from transactions.services import capture_commission_snapshot
            commission_snapshot = capture_commission_snapshot(
                transaction_file, actor=actor,
            )
    elif commission_snapshot.file_id != transaction_file.pk:
        raise ValueError('The commission snapshot must belong to this transaction file.')
    agreement = OutsideBrokerageAgreement.objects.create(
        file=transaction_file,
        commission_snapshot=commission_snapshot,
        original_entitlement_cents=original_entitlement_cents,
        agreed_amount_cents=agreed_amount_cents,
        agreement_date=agreement_date,
        supporting_document=supporting_document or None,
        reason=reason,
        created_by=actor,
    )
    AuditLog.record(
        actor, 'Outside brokerage agreement recorded', 'OutsideBrokerageAgreement',
        agreement.pk,
        f'{transaction_file.file_number}: original entitlement '
        f'{original_entitlement_cents} cents, agreed amount {agreed_amount_cents} cents, '
        f'agreement date {agreement_date}. Original commission calculation unchanged.',
    )
    return agreement

