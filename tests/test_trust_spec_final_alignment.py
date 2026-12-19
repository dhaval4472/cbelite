from tests.helpers import push_file_payout_with_preview
"""Focused regression tests for final client trust-specification alignment."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client
from django.utils import timezone

from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents
from tests.test_trust_six_fixes import SixFixesTestBase, add_billing_side
from transactions.models import (
    NonTrustReceipt, QuickBooksReconciliation, TrustBalancePayment,
    TrustDeposit, TrustPayout, TrustRefundAllocation,
)
from transactions.operations import push_file_payout, sync_file_assignments
from transactions.services import (
    trust_current_balance_cents, trust_history_rows,
    trust_ledger_trial_balance, trust_transactions,
)
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, cleared_available_cents,
    ledger_fingerprint, lock_period,
    mark_balance_payment_cleared, mark_deposit_cleared, mark_payout_cleared,
    outstanding_items, period_is_locked, post_trust_deposit,
    post_trust_payout, record_outside_brokerage_agreement,
    reverse_balance_payment, reverse_deposit_nsf, reverse_payout,
    trust_profile_for, void_trust_entry, year_end_package,
)

NOV10 = date(2026, 11, 10)
NOV15 = date(2026, 11, 15)
NOV30 = date(2026, 11, 30)
DEC2 = date(2026, 12, 2)
DEC5 = date(2026, 12, 5)
NOV14 = date(2026, 11, 14)


class FinalTrustSpecificationTests(SixFixesTestBase):
    def setUp(self):
        super().setUp()
        self.assertGreater(self.today, DEC5)

    def _deposit(self, file, amount='1000', *, cleared=None, payer='Depositor',
                 deposited=NOV10, received=NOV10, reference='DEP-1'):
        return post_trust_deposit(
            file, amount_cents=to_cents(amount), date_received=received,
            date_deposited=deposited, date_cleared=cleared, payer=payer,
            method='cheque', reference=reference, actor=self.admin,
        )

    def _balance(self, file, amount='1000', *, cleared=None, payer='Lawyer LLPLaw'):
        response = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': amount, 'received_from': payer, 'payer': payer,
            'method': 'cheque', 'reference': f'BAL-{amount}',
            'date_received': NOV10.isoformat(),
            'date_deposited': NOV10.isoformat(),
            'date_cleared': cleared.isoformat() if cleared else '', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        return TrustBalancePayment.objects.filter(file=file).order_by('-pk').first()

    def _refund(self, file, amount, payee, *, method='cheque', reference='REF-1',
                date_paid=DEC5, scan=None, **extra):
        payload = {
            'payment_type': 'deposit_refund', 'amount': amount,
            'paid_to': payee, 'method': method,
            'date_paid': date_paid.isoformat(), 'reference': reference,
            'notes': 'Refund', 'refund_recipient_type': '',
            'instruction_date': '',
        }
        payload.update(extra)
        if scan is not None:
            payload['scan'] = scan
        return self.client.post(f'/files/{file.pk}/trust/payout/', payload)

    # 1-4: NSF handling and historical reporting
    def test_01_04_uncleared_nsf_cleared_available_and_historical_reports(self):
        file = self.make_file('NSF Uncleared Road')
        deposit = self._deposit(file, '1000', cleared=None)
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file), 0)
        reversal, already = reverse_deposit_nsf(
            deposit, reversal_date=DEC5, actor=self.admin,
            reason='Bank returned cheque NSF',
        )
        self.assertFalse(already)
        self.assertFalse(reversal.payment_type == 'other')
        self.assertEqual(reversal.reverses_deposit, deposit)
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(len(trust_transactions(file)), 2)
        # Duplicate reversal prevented and original preserved.
        again, already_again = reverse_deposit_nsf(
            deposit, reversal_date=DEC5, actor=self.admin,
            reason='Retry',
        )
        self.assertTrue(already_again)
        self.assertEqual(again.pk, reversal.pk)
        self.assertEqual(TrustPayout.objects.filter(reverses_deposit=deposit).count(), 1)
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount_cents, to_cents('1000'))
        self.assertIsNone(deposit.date_cleared)
        # Current outstanding no longer includes returned cheque.
        self.assertNotIn(deposit.pk, [
            row['entry'].pk for row in outstanding_items()['uncleared_deposits']
        ])
        # November 30 historical report still shows deposited uncleared money.
        self.assertIn(deposit.pk, [
            row['entry'].pk
            for row in outstanding_items(as_of=NOV30)['uncleared_deposits']
        ])
        self.assertEqual(
            trust_ledger_trial_balance(as_of=NOV30)['all_total_cents'],
            to_cents('1000'),
        )
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), 1)
        # Replacement cleared cheque works correctly.
        replacement = self._deposit(
            file, '1000', cleared=DEC5, reference='DEP-REPL',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file), to_cents('1000'))

    def test_02_03_nsf_after_payout_preserves_genuine_shortfall_and_blocks_payouts(self):
        file = self.make_file('NSF Payout Road')
        deposit = self._deposit(file, '5000', cleared=NOV10)
        response = self._refund(
            file, '3000', 'Depositor', date_paid=NOV15, reference='REF-NSF',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trust_current_balance_cents(file), to_cents('2000'))
        reverse_deposit_nsf(
            deposit, reversal_date=DEC5, actor=self.admin,
            reason='Returned cheque after payout',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('-3000'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('urgent shortfall', profile.hold_reason.lower())
        self.assertIn('3,000.00', profile.hold_reason)
        # Further ordinary payout blocked by hold/cleared funds.
        with self.assertRaises(ValueError):
            post_trust_payout(
                file, payment_type='deposit_refund', amount_cents=to_cents('100'),
                date_paid=DEC5, paid_to='Depositor', method='cheque',
                reference='AFTER-NFSF', actor=self.admin,
            )
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 2)

    # 5-8: deposit-specific, collapse and firm-sale refunds
    def test_05_multiple_depositors_cannot_refund_uncleared_depositor_from_other_funds(self):
        file = self.make_file('Multiple Depositors Road')
        self._deposit(file, '1000', cleared=NOV10, payer='Customer A', reference='A-1')
        self._deposit(file, '1000', cleared=None, payer='Customer B', reference='B-1')
        response = self._refund(
            file, '1000', 'Customer B', reference='REF-B',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'uncleared')
        self.assertFalse(file.trust_payouts.exists())
        self.assertEqual(cleared_available_cents(file), to_cents('1000'))
        # Customer A's cleared deposit remains refundable.
        response = self._refund(
            file, '1000', 'Customer A', reference='REF-A',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(file.trust_payouts.count(), 1)

    def test_06_partial_refunds_respect_individual_source_remaining_amounts(self):
        file = self.make_file('Partial Refund Road')
        deposit = self._deposit(file, '5000', cleared=NOV10, payer='Customer A')
        first = self._refund(
            file, '2000', 'Customer A', date_paid=NOV15, reference='PART-1',
        )
        self.assertEqual(first.status_code, 302)
        payout = file.trust_payouts.get()
        self.assertEqual(payout.refund_of_deposit, deposit)
        self.assertEqual(
            sum(a.amount_cents for a in payout.refund_allocations.all()),
            to_cents('2000'),
        )
        response = self._refund(
            file, '3500', 'Customer A', date_paid=NOV15, reference='PART-2',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'exceeds the original refundable amount')
        self.assertEqual(file.trust_payouts.count(), 1)
        response = self._refund(
            file, '3000', 'Customer A', date_paid=NOV15, reference='PART-3',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(file.trust_payouts.count(), 2)
        self.assertEqual(cleared_available_cents(file), 0)
        # Duplicate submission of the last refund is rejected.
        response = self._refund(
            file, '3000', 'Customer A', date_paid=NOV15, reference='PART-3',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(file.trust_payouts.count(), 2)

    def test_07_08_firm_sale_requires_verified_contacts_and_rejects_third_party_depositor(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        file = self.make_file('Firm Sale Contacts Road', representation='buyer')
        self._deposit(
            file, '5000', cleared=NOV10, payer='Third Party Ltd.',
            reference='THIRD-1',
        )
        profile = trust_profile_for(file)
        profile.condition_status = 'satisfied'
        profile.seller_lawyer = 'Profile Lawyer Should Not Authorize'
        profile.save(update_fields=['condition_status', 'seller_lawyer'])

        def scan(name='instructions.pdf'):
            return SimpleUploadedFile(
                name, b'%PDF-1.4 written instructions',
                content_type='application/pdf',
            )

        # No verified contacts -> blocked with Contacts-tab guidance.
        response = self._refund(
            file, '5000', 'Seller Lawyer LLP', date_paid=NOV15,
            reference='FIRM-NOCONTACT', scan=scan(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Contacts tab')
        self.assertFalse(file.trust_payouts.exists())

        purchaser = Contact.objects.create(first_name='Customer', last_name='A')
        FileContact.objects.create(file=file, contact=purchaser, role='buyer')
        lawyer = Contact.objects.create(company='Seller Lawyer LLP')
        FileContact.objects.create(file=file, contact=lawyer, role='lawyer_seller')

        # Third Party Ltd is original depositor but not a verified purchaser or seller lawyer.
        response = self._refund(
            file, '5000', 'Third Party Ltd.', date_paid=NOV15,
            reference='FIRM-THIRD', scan=scan(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'verified purchaser')
        self.assertFalse(file.trust_payouts.exists())

        # Written instructions required.
        response = self._refund(
            file, '5000', 'Seller Lawyer LLP', date_paid=NOV15,
            reference='FIRM-NOSCAN',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'written instructions')
        self.assertFalse(file.trust_payouts.exists())

        # Verified seller's lawyer with written instructions is authorized.
        response = self._refund(
            file, '5000', 'Seller Lawyer LLP', date_paid=NOV15,
            reference='FIRM-OK', scan=scan(), instruction_date=NOV14.isoformat(),
            refund_recipient_type='seller_lawyer',
        )
        self.assertEqual(response.status_code, 302)
        payout = file.trust_payouts.get()
        self.assertEqual(payout.refund_recipient_type, 'seller_lawyer')
        self.assertEqual(payout.refund_of_deposit.amount_cents, to_cents('5000'))
        self.assertEqual(trust_current_balance_cents(file), 0)

    # 9-10: reversal dates and protected periods
    def test_09_invalid_reversal_date_rejected_for_deposit_balance_and_payout(self):
        file = self.make_file('Invalid Reversal Dates Road')
        deposit = self._deposit(file, '5000', cleared=NOV15, deposited=NOV15, received=NOV15)
        with self.assertRaisesRegex(
            ValueError,
            r'Reversal date cannot be earlier than the original deposit date of November 15, 2026',
        ):
            reverse_deposit_nsf(
                deposit, reversal_date=NOV10, actor=self.admin,
                reason='Invalid backdated reversal',
            )
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 0)

        balance = self._balance(file, '2000', cleared=NOV15)
        # Balance payment date is NOV10 in helper; use backdate before it.
        with self.assertRaisesRegex(ValueError, 'cannot be earlier'):
            reverse_balance_payment(
                balance, reversal_date=date(2026, 11, 9), actor=self.admin,
                reason='Invalid backdated balance reversal',
            )
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 0)

        payout = post_trust_payout(
            file, payment_type='deposit_refund', amount_cents=to_cents('500'),
            date_paid=NOV15, paid_to='Depositor', method='cheque',
            reference='PAY-REV', actor=self.admin,
        )
        with self.assertRaisesRegex(
            ValueError,
            r'Reversal date cannot be earlier than the original payout issue date of November 15, 2026',
        ):
            reverse_payout(
                payout, reversal_date=NOV10, actor=self.admin,
                reason='Invalid backdated payout reversal',
            )

    def test_10_reversal_locked_protected_period_rejected_and_no_extra_records(self):
        file = self.make_file('Locked Reversal Road')
        deposit = self._deposit(file, '5000', cleared=None, deposited=NOV10)
        response = self.post_reconciliation(NOV30, to_cents('5000'))
        self.assertEqual(response.status_code, 302)
        lock_period(NOV30, actor=self.admin)
        self.assertTrue(period_is_locked(NOV30))
        with self.assertRaisesRegex(ValueError, 'locked accounting period|locked'):
            reverse_deposit_nsf(
                deposit, reversal_date=date(2026, 11, 20), actor=self.admin,
                reason='Attempt to alter locked month',
            )
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 0)
        self.assertTrue(period_is_locked(NOV30))
        deposit.refresh_from_db()
        self.assertFalse(deposit.has_reversal)

    # 11: void pending financial entries
    def test_11_void_pending_entry_preserves_record_and_excludes_active_totals(self):
        file = self.make_file('Void Pending Road')
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '750', 'payer': 'Pending Depositor', 'method': 'cheque',
            'date_received': self.today.isoformat(), 'date_deposited': '',
            'reference': 'PEND-1', 'notes': 'Not yet deposited',
        })
        self.assertEqual(response.status_code, 302)
        entry = file.trust_deposits.get()
        self.assertFalse(entry.is_posted)
        self.assertIn(entry.pk, [
            row['entry'].pk for row in outstanding_items()['undeposited']
        ])
        self.assertEqual(file.trust_deposits.count(), 1)
        response = self.client.post(
            f'/files/{file.pk}/trust/deposit/{entry.pk}/void/', {
                'reason': 'Cheque cancelled by client',
            },
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertTrue(entry.is_void)
        self.assertEqual(entry.voided_by, self.admin)
        self.assertIsNotNone(entry.voided_at)
        self.assertEqual(entry.void_reason, 'Cheque cancelled by client')
        self.assertEqual(entry.amount_cents, to_cents('750'))
        self.assertEqual(entry.payer, 'Pending Depositor')
        self.assertEqual(entry.reference, 'PEND-1')
        self.assertFalse(outstanding_items()['undeposited'])
        self.assertTrue(AuditLog.objects.filter(action='Trust deposit voided').exists())
        history = trust_history_rows(file)
        self.assertTrue(history[0]['is_void'])
        # Posted entries cannot be voided.
        posted_file = self.make_file('Void Posted Road')
        posted = self._deposit(posted_file, '100', cleared=NOV10)
        with self.assertRaisesRegex(ValueError, 'Posted financial transactions cannot be voided'):
            void_trust_entry(posted, reason='Attempt posted void', actor=self.admin)
        posted.refresh_from_db()
        self.assertFalse(posted.is_void)

    # 12: approved withdrawal methods
    def test_12_money_order_and_other_rejected_for_ordinary_withdrawals(self):
        file = self.make_file('Withdrawal Method Road')
        self._deposit(file, '5000', cleared=NOV10, payer='Depositor')
        for method in ('money_order', 'other'):
            response = self._refund(
                file, '100', 'Depositor', method=method,
                reference=f'BAD-{method}',
            )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(file.trust_payouts.exists())
            with self.assertRaises(ValueError):
                post_trust_payout(
                    file, payment_type='deposit_refund', amount_cents=to_cents('100'),
                    date_paid=NOV15, paid_to='Depositor', method=method,
                    reference='SERVICE-BAD', actor=self.admin,
                )
        response = self._refund(
            file, '100', 'Depositor', method='e_transfer', reference='GOOD-ET',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(file.trust_payouts.count(), 1)

    # 13: balance payment reversal
    def test_13_balance_payment_reversal_preserves_original_and_prevents_duplicate(self):
        file = self.make_file('Balance Reversal Road')
        payment = self._balance(file, '10000', cleared=NOV10)
        self.assertEqual(trust_current_balance_cents(file), to_cents('10000'))
        self.assertEqual(cleared_available_cents(file), to_cents('10000'))
        reversal, already = reverse_balance_payment(
            payment, reversal_date=DEC5, actor=self.admin,
            reason='Lawyer cheque returned by bank',
            reversal_type='nsf',
        )
        self.assertFalse(already)
        self.assertEqual(reversal.payment_type, 'nsf_reversal')
        self.assertEqual(reversal.reverses_balance_payment, payment)
        payment.refresh_from_db()
        self.assertEqual(payment.amount_cents, to_cents('10000'))
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(len(trust_transactions(file)), 2)
        self.assertEqual(
            TrustPayout.objects.filter(reverses_balance_payment=payment).count(), 1,
        )
        again, already_again = reverse_balance_payment(
            payment, reversal_date=DEC5, actor=self.admin,
            reason='Duplicate attempt',
        )
        self.assertTrue(already_again)
        self.assertEqual(again.pk, reversal.pk)
        with self.assertRaisesRegex(ValueError, 'cannot be marked cleared'):
            mark_balance_payment_cleared(payment, DEC5, actor=self.admin)
        self.assertEqual(cleared_available_cents(file), 0)

    # 14: year-end package opening balance
    def test_14_year_end_package_includes_file_with_opening_balance_and_no_activity(self):
        file = self.make_file('Year End Opening Road')
        early = date(2026, 5, 15)
        post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=early,
            date_deposited=early, date_cleared=early, payer='Opening Depositor',
            method='cheque', reference='YE-OPEN', actor=self.admin,
        )
        package = year_end_package(date(2027, 5, 31))
        ledger = next(item for item in package['file_ledgers'] if item['file'].pk == file.pk)
        self.assertEqual(ledger['opening_cents'], to_cents('5000'))
        self.assertEqual(ledger['closing_cents'], to_cents('5000'))
        self.assertEqual(ledger['rows'], [])
        self.assertTrue(ledger['carried_forward_only'])
        self.assertTrue(package['validation']['closing_total_matches_trial_balance'])
        self.assertTrue(package['validation']['opening_total_matches_previous_close'])
        self.assertEqual(package['trial_balances'][-1]['total_cents'], to_cents('5000'))
        self.assertIn(
            package['trial_balances'][0]['month_end'], [date(2026, 6, 30)],
        )
        # Package must not present missing reconciliation months as complete.
        self.assertFalse(package['reconciliation_completeness']['complete'])
        self.assertTrue(package['reconciliation_completeness']['missing_reconciliation_months'])

    # 17: historical data model fields/defaults preserved (migration behavior)
    def test_17_existing_financial_records_preserve_new_audit_fields_defaults(self):
        file = self.make_file('Historical Upgrade Fields Road')
        deposit = self._deposit(file, '1000', cleared=NOV10)
        self.assertFalse(deposit.is_void)
        self.assertIsNone(deposit.voided_at)
        self.assertFalse(TrustPayout.objects.exists())
        # Duplicate void/reversal behavior is idempotent, not destructive.
        mark_deposit_cleared  # imported check
        response = self.client.post(
            f'/files/{file.pk}/trust/deposit/{deposit.pk}/reverse/', {
                'reversal_date': DEC5.isoformat(),
                'reason': 'Returned',
            },
        )
        self.assertEqual(response.status_code, 302)
        duplicate = self.client.post(
            f'/files/{file.pk}/trust/deposit/{deposit.pk}/reverse/', {
                'reversal_date': DEC5.isoformat(),
                'reason': 'Returned again',
            },
        )
        self.assertEqual(duplicate.status_code, 302)
        self.assertEqual(TrustPayout.objects.filter(reverses_deposit=deposit).count(), 1)


# Separate targeted checks for refund/reversal/void duplicate idempotency.
class DuplicateSubmissionTests(SixFixesTestBase):
    def _deposit(self, file, amount='1000', *, cleared=None, payer='Depositor',
                 deposited=NOV10, received=NOV10, reference='DEP-1'):
        return post_trust_deposit(
            file, amount_cents=to_cents(amount), date_received=received,
            date_deposited=deposited, date_cleared=cleared, payer=payer,
            method='cheque', reference=reference, actor=self.admin,
        )

    def _refund(self, file, amount, payee, *, date_paid=DEC5, reference='REF-1',
                **extra):
        payload = {
            'payment_type': 'deposit_refund', 'amount': amount,
            'paid_to': payee, 'method': extra.pop('method', 'cheque'),
            'date_paid': date_paid.isoformat(), 'reference': reference,
            'notes': 'Refund', 'refund_recipient_type': '',
            'instruction_date': '',
        }
        payload.update(extra)
        return self.client.post(f'/files/{file.pk}/trust/payout/', payload)

    def test_18_duplicate_refund_reversal_and_void_actions_record_once(self):
        file = self.make_file('Duplicate Action Road')
        deposit = self._deposit(file, '1000', cleared=NOV10, payer='Depositor')
        first = self._refund(
            file, '500', 'Depositor', date_paid=NOV15, reference='DUP-REF',
        )
        self.assertEqual(first.status_code, 302)
        second = self._refund(
            file, '500', 'Depositor', date_paid=NOV15, reference='DUP-REF',
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(file.trust_payouts.count(), 1)
        # Void double-submit is idempotent.
        pending_file = self.make_file('Duplicate Void Road')
        self.client.post(f'/files/{pending_file.pk}/trust/deposit/', {
            'amount': '200', 'payer': 'Pending', 'method': 'cheque',
            'date_received': self.today.isoformat(), 'date_deposited': '',
            'reference': 'P-VOID', 'notes': '',
        })
        pending = pending_file.trust_deposits.get()
        for _ in range(2):
            response = self.client.post(
                f'/files/{pending_file.pk}/trust/deposit/{pending.pk}/void/', {
                    'reason': 'Duplicate void click',
                },
            )
            self.assertEqual(response.status_code, 302)
        pending.refresh_from_db()
        self.assertTrue(pending.is_void)
        self.assertEqual(
            AuditLog.objects.filter(
                action='Trust deposit voided', object_id=str(pending.pk),
                object_type='TrustDeposit',
            ).count(),
            1,
        )
        # Reversal double-submit produces one reversal entry.
        rev_file = self.make_file('Duplicate Reversal Road')
        rev_dep = self._deposit(rev_file, '300', cleared=NOV10, payer='Depositor')
        for _ in range(2):
            response = self.client.post(
                f'/files/{rev_file.pk}/trust/deposit/{rev_dep.pk}/reverse/', {
                    'reversal_date': DEC5.isoformat(), 'reason': 'Duplicate',
                },
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(TrustPayout.objects.filter(reverses_deposit=rev_dep).count(), 1)


# Boundary check for outside-brokerage-first workflow preservation.
class OutsideBrokeragePriorityTests(SixFixesTestBase):
    def test_15_brokerage_transfer_blocked_until_outside_brokerage_recorded(self):
        file = self.make_file('Outside Priority Road')
        add_billing_side(file, 'buyer', '4285.71')
        add_billing_side(file, 'seller', '10000')
        self.post_deposit(file, '15000', cleared=self.base)
        self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '10500',
                'paid_to': 'CB Elite', 'date_paid': self.base.isoformat(),
                'method': 'direct_transfer', 'reference': 'TRF-1',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'outside brokerage share')
        self.assertFalse(file.trust_payouts.exists())

    def test_outside_brokerage_agreement_records_without_rewriting_calculation(self):
        file = self.make_file('Outside Agreement Road')
        add_billing_side(file, 'buyer', '4285.71')
        add_billing_side(file, 'seller', '10000')
        self.post_deposit(file, '15000', cleared=self.base)
        from transactions.models import OutsideBrokerageAgreement
        with self.assertRaisesRegex(ValueError, 'cannot be negative'):
            record_outside_brokerage_agreement(
                file, original_entitlement_cents=to_cents('4500'),
                agreed_amount_cents=-100, agreement_date=self.base,
                reason='Invalid negative', actor=self.admin,
            )
        agreement = record_outside_brokerage_agreement(
            file, original_entitlement_cents=to_cents('4500'),
            agreed_amount_cents=to_cents('3000'),
            agreement_date=self.base,
            reason='Reduced share agreed in writing', actor=self.admin,
        )
        self.assertEqual(agreement.original_entitlement_cents, to_cents('4500'))
        self.assertEqual(agreement.agreed_amount_cents, to_cents('3000'))
        self.assertIsNotNone(agreement.commission_snapshot)
        self.assertEqual(OutsideBrokerageAgreement.objects.filter(file=file).count(), 1)
        # Original saved Billing entitlement remains unchanged.
        from billing.models import BillingSide
        self.assertEqual(
            BillingSide.objects.get(file=file, side='buyer').total_cents,
            to_cents('4500'),
        )
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Outside brokerage reduced-settlement agreement record')


class BuyerCommissionCollectionSpecTests(SixFixesTestBase):
    def test_16_other_receipt_does_not_satisfy_and_buyer_commission_no_trust_credit(self):
        file = self.make_file('Buyer Commission Spec Road', representation='buyer')
        add_billing_side(file, 'buyer', '14285.71')
        add_billing_side(file, 'seller', '0')
        sync_file_assignments(file, actor=self.admin)
        NonTrustReceipt.objects.create(
            file=file, source='other', amount_cents=to_cents('15000'),
            received_on=DEC2, payer='Unrelated', payment_method='e_transfer',
            reference='OTHER-1', created_by=self.admin,
        )
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(trust_current_balance_cents(file), 0)
        preview = __import__('transactions.operations', fromlist=['payout_push_preview']).payout_push_preview(file)
        self.assertFalse(preview['can_push'])
        with self.assertRaises(ValueError):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=DEC5,
                reference='BLOCKED', confirmed=True,
            )
        NonTrustReceipt.objects.create(
            file=file, source='buyer_commission', amount_cents=to_cents('15000'),
            received_on=DEC2, payer='Listing Brokerage', payment_method='e_transfer',
            reference='ELIG-1', created_by=self.admin,
        )
        preview = __import__('transactions.operations', fromlist=['payout_push_preview']).payout_push_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), 0)
