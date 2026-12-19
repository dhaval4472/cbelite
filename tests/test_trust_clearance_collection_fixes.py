from tests.helpers import push_file_payout_with_preview
"""Focused regression tests for final clearance and commission-collection fixes."""
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.test import Client

from core.money import to_cents
from tests.test_trust_six_fixes import SixFixesTestBase, add_billing_side
from transactions.models import (
    NonTrustReceipt, QuickBooksReconciliation, TrustBalancePayment,
    TrustDeposit, TrustMigrationReview, TrustPayout,
)
from transactions.operations import (
    file_completion_blockers, payout_push_preview, push_file_payout,
    sync_file_assignments,
)
from transactions.services import (
    buyer_commission_collection_summary, trust_current_balance_cents,
    trust_ledger_trial_balance, trust_transactions,
)
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, cleared_available_cents,
    ledger_fingerprint, lock_period, mark_balance_payment_cleared,
    mark_deposit_cleared, mark_payout_cleared, outstanding_items,
    period_is_locked, post_trust_deposit, post_trust_payout,
    record_migration_review, save_reconciliation_record, unlock_period,
)

NOV_DEPOSIT = date(2026, 11, 10)
NOV_PAYOUT = date(2026, 11, 15)
NOV_MONTH_END = date(2026, 11, 30)
DEC_CLEARED = date(2026, 12, 2)


class ClearanceFingerprintTests(SixFixesTestBase):
    def setUp(self):
        super().setUp()
        self.assertGreater(self.today, DEC_CLEARED)

    def _reconcile_and_lock_november(self, file, qb_cents):
        response = self.post_reconciliation(NOV_MONTH_END, qb_cents)
        self.assertEqual(response.status_code, 302)
        lock_period(NOV_MONTH_END, actor=self.admin)
        recon = QuickBooksReconciliation.objects.get(month_end=NOV_MONTH_END)
        recon.refresh_from_db()
        return recon

    def _assert_later_clearance_preserves_november(self, recon, fingerprint_before):
        recon.refresh_from_db()
        self.assertEqual(ledger_fingerprint(NOV_MONTH_END), fingerprint_before)
        self.assertEqual(recon.ledger_fingerprint, fingerprint_before)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(NOV_MONTH_END)),
            'Reconciled',
        )
        self.assertTrue(period_is_locked(NOV_MONTH_END))

    def test_later_month_deposit_clearance_preserves_november_lock(self):
        file = self.make_file('Later Deposit Clearance Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=NOV_DEPOSIT,
            date_deposited=NOV_DEPOSIT, date_cleared=None, payer='Depositor',
            method='cheque', reference='NOV-DEP', actor=self.admin,
        )
        recon = self._reconcile_and_lock_november(file, to_cents('5000'))
        fingerprint_before = ledger_fingerprint(NOV_MONTH_END)
        tx_count = len(trust_transactions(file))
        balance_before = trust_current_balance_cents(file)

        mark_deposit_cleared(entry, DEC_CLEARED, actor=self.admin)
        entry.refresh_from_db()
        self.assertEqual(entry.date_cleared, DEC_CLEARED)
        self._assert_later_clearance_preserves_november(recon, fingerprint_before)
        self.assertEqual(len(trust_transactions(file)), tx_count)
        self.assertEqual(trust_current_balance_cents(file), balance_before)
        self.assertEqual(cleared_available_cents(file), to_cents('5000'))
        # Historical reports keep November's uncleared state; December reflects it.
        nov_outstanding = outstanding_items(as_of=NOV_MONTH_END)
        self.assertIn(entry.pk, [
            row['entry'].pk for row in nov_outstanding['uncleared_deposits']
        ])
        dec_outstanding = outstanding_items(as_of=DEC_CLEARED)
        self.assertNotIn(entry.pk, [
            row['entry'].pk for row in dec_outstanding['uncleared_deposits']
        ])

    def test_later_month_balance_payment_clearance_preserves_november_lock(self):
        file = self.make_file('Later Balance Clearance Road')
        response = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '5000', 'received_from': 'Depositor', 'payer': 'Depositor',
            'method': 'cheque', 'reference': 'NOV-BAL',
            'date_received': NOV_DEPOSIT.isoformat(),
            'date_deposited': NOV_DEPOSIT.isoformat(),
            'date_cleared': '', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        entry = TrustBalancePayment.objects.get(file=file)
        recon = self._reconcile_and_lock_november(file, to_cents('5000'))
        fingerprint_before = ledger_fingerprint(NOV_MONTH_END)
        mark_balance_payment_cleared(entry, DEC_CLEARED, actor=self.admin)
        entry.refresh_from_db()
        self.assertEqual(entry.date_cleared, DEC_CLEARED)
        self._assert_later_clearance_preserves_november(recon, fingerprint_before)
        self.assertEqual(trust_current_balance_cents(file), to_cents('5000'))
        nov_outstanding = outstanding_items(as_of=NOV_MONTH_END)
        self.assertIn(entry.pk, [
            row['entry'].pk for row in nov_outstanding['uncleared_deposits']
        ])
        dec_outstanding = outstanding_items(as_of=DEC_CLEARED)
        self.assertNotIn(entry.pk, [
            row['entry'].pk for row in dec_outstanding['uncleared_deposits']
        ])

    def test_later_month_payout_clearance_preserves_november_lock(self):
        file = self.make_file('Later Payout Clearance Road')
        post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=NOV_DEPOSIT,
            date_deposited=NOV_DEPOSIT, date_cleared=NOV_DEPOSIT,
            payer='Depositor', method='cheque', reference='NOV-PAY-DEP',
            actor=self.admin,
        )
        payout = post_trust_payout(
            file, payment_type='deposit_refund', amount_cents=to_cents('1000'),
            date_paid=NOV_PAYOUT, paid_to='Depositor', method='cheque',
            reference='NOV-CHQ', actor=self.admin,
        )
        recon = self._reconcile_and_lock_november(file, to_cents('4000'))
        fingerprint_before = ledger_fingerprint(NOV_MONTH_END)
        payout_count = file.trust_payouts.count()
        deposit_count = file.trust_deposits.count()

        mark_payout_cleared(payout, DEC_CLEARED, actor=self.admin)
        payout.refresh_from_db()
        self.assertEqual(payout.date_cleared, DEC_CLEARED)
        self._assert_later_clearance_preserves_november(recon, fingerprint_before)
        self.assertEqual(file.trust_payouts.count(), payout_count)
        self.assertEqual(file.trust_deposits.count(), deposit_count)
        self.assertEqual(trust_current_balance_cents(file), to_cents('4000'))
        nov_outstanding = outstanding_items(as_of=NOV_MONTH_END)
        self.assertIn(payout.pk, [
            row['entry'].pk for row in nov_outstanding['uncleared_payouts']
        ])
        dec_outstanding = outstanding_items(as_of=DEC_CLEARED)
        self.assertNotIn(payout.pk, [
            row['entry'].pk for row in dec_outstanding['uncleared_payouts']
        ])

    def test_clearance_inside_unlocked_reviewed_month_invalidates_reconciliation(self):
        file = self.make_file('In Period Clearance Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=NOV_DEPOSIT,
            date_deposited=NOV_DEPOSIT, date_cleared=None, payer='Depositor',
            method='cheque', reference='NOV-IN-PERIOD', actor=self.admin,
        )
        # Holiday date check: clearance stays inside November and is allowed.
        clearance_inside = date(2026, 11, 20)
        response = self.post_reconciliation(NOV_MONTH_END, to_cents('5000'))
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=NOV_MONTH_END)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(NOV_MONTH_END)),
            'Reconciled',
        )
        old_fp = ledger_fingerprint(NOV_MONTH_END)
        mark_deposit_cleared(entry, clearance_inside, actor=self.admin)
        self.assertNotEqual(ledger_fingerprint(NOV_MONTH_END), old_fp)
        recon.refresh_from_db()
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(NOV_MONTH_END)),
            'Review Required',
        )
        with self.assertRaisesRegex(ValueError, 'Financial activity has changed'):
            lock_period(NOV_MONTH_END, actor=self.admin)
        self.assertFalse(period_is_locked(NOV_MONTH_END))

    def test_clearance_after_cutover_does_not_invalidate_migration_approval(self):
        file = self.make_file('Migration Clearance Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=NOV_DEPOSIT,
            date_deposited=NOV_DEPOSIT, date_cleared=None, payer='Depositor',
            method='cheque', reference='MIG-CLR', actor=self.admin,
        )
        actual = actual_portal_trust_balance_cents(NOV_MONTH_END)
        review = record_migration_review(
            cutover_date=NOV_MONTH_END,
            quickbooks_trust_balance_cents=actual,
            unresolved_issues='', approve=True, actor=self.admin,
        )
        self.assertEqual(review.approved_status, 'Approved')
        mark_deposit_cleared(entry, DEC_CLEARED, actor=self.admin)
        review.refresh_from_db()
        self.assertEqual(review.approved_status, 'Approved')
        self.assertEqual(review.portal_trust_balance_cents, actual)
        self.assertEqual(review.current_portal_balance_cents(), actual)


class ClearancePeriodProtectionTests(SixFixesTestBase):
    def setUp(self):
        super().setUp()
        self.assertGreater(self.today, DEC_CLEARED)

    def _locked_november(self, file, qb_cents):
        response = self.post_reconciliation(NOV_MONTH_END, qb_cents)
        self.assertEqual(response.status_code, 302)
        lock_period(NOV_MONTH_END, actor=self.admin)
        self.assertTrue(period_is_locked(NOV_MONTH_END))
        return QuickBooksReconciliation.objects.get(month_end=NOV_MONTH_END)

    def _assert_locked_november_preserved(self, recon, fingerprint_before):
        recon.refresh_from_db()
        self.assertTrue(period_is_locked(NOV_MONTH_END))
        self.assertEqual(ledger_fingerprint(NOV_MONTH_END), fingerprint_before)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(NOV_MONTH_END)),
            'Reconciled',
        )

    def _assert_clearance_blocked(self, callable_fn):
        with self.assertRaisesRegex(
            ValueError,
            r'clearance date would change the financial records of the locked '
            r'accounting period ending November 30, 2026.*Unlock',
        ):
            callable_fn()

    def test_backdated_deposit_clearance_affecting_locked_november_rejected(self):
        file = self.make_file('Backdated Deposit Clearance Road')
        oct_deposit = date(2026, 10, 15)
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=date(2026, 10, 14),
            date_deposited=oct_deposit, date_cleared=None, payer='Depositor',
            method='cheque', reference='OCT-DEP', actor=self.admin,
        )
        recon = self._locked_november(file, to_cents('5000'))
        fp = ledger_fingerprint(NOV_MONTH_END)
        self._assert_clearance_blocked(
            lambda: mark_deposit_cleared(entry, date(2026, 10, 20), actor=self.admin)
        )
        entry.refresh_from_db()
        self.assertIsNone(entry.date_cleared)
        self._assert_locked_november_preserved(recon, fp)
        # Direct HTTP clearance route is also rejected.
        response = self.client.post(
            f'/files/{file.pk}/trust/deposit/{entry.pk}/clear/',
            {'cleared_date': '2026-10-20'},
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertIsNone(entry.date_cleared)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'locked accounting period ending November 30, 2026')

    def test_backdated_balance_payment_clearance_rejected(self):
        file = self.make_file('Backdated Balance Clearance Road')
        oct_deposit = date(2026, 10, 15)
        response = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '5000', 'received_from': 'Depositor', 'payer': 'Depositor',
            'method': 'cheque', 'reference': 'OCT-BAL',
            'date_received': date(2026, 10, 14).isoformat(),
            'date_deposited': oct_deposit.isoformat(),
            'date_cleared': '', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        entry = TrustBalancePayment.objects.get(file=file)
        recon = self._locked_november(file, to_cents('5000'))
        fp = ledger_fingerprint(NOV_MONTH_END)
        self._assert_clearance_blocked(
            lambda: mark_balance_payment_cleared(
                entry, date(2026, 10, 20), actor=self.admin,
            )
        )
        entry.refresh_from_db()
        self.assertIsNone(entry.date_cleared)
        self._assert_locked_november_preserved(recon, fp)

    def test_backdated_payout_clearance_rejected_with_no_extra_debit(self):
        file = self.make_file('Backdated Payout Clearance Road')
        post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=date(2026, 10, 10),
            date_deposited=date(2026, 10, 10), date_cleared=date(2026, 10, 10),
            payer='Depositor', method='cheque', reference='OCT-PAY-DEP',
            actor=self.admin,
        )
        payout = post_trust_payout(
            file, payment_type='deposit_refund', amount_cents=to_cents('1000'),
            date_paid=date(2026, 10, 15), paid_to='Depositor', method='cheque',
            reference='OCT-CHQ', actor=self.admin,
        )
        recon = self._locked_november(file, to_cents('4000'))
        fp = ledger_fingerprint(NOV_MONTH_END)
        payout_count = TrustPayout.objects.count()
        deposit_count = TrustDeposit.objects.count()
        self._assert_clearance_blocked(
            lambda: mark_payout_cleared(payout, date(2026, 10, 20), actor=self.admin)
        )
        payout.refresh_from_db()
        self.assertIsNone(payout.date_cleared)
        self.assertEqual(TrustPayout.objects.count(), payout_count)
        self.assertEqual(TrustDeposit.objects.count(), deposit_count)
        self.assertEqual(trust_current_balance_cents(file), to_cents('4000'))
        self._assert_locked_november_preserved(recon, fp)

    def test_backdated_clearance_affecting_later_reconciled_unlocked_period_blocked(self):
        file = self.make_file('Later Reconciled Unlocked Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=date(2026, 10, 14),
            date_deposited=date(2026, 10, 15), date_cleared=None, payer='Depositor',
            method='cheque', reference='OCT-RECON', actor=self.admin,
        )
        response = self.post_reconciliation(NOV_MONTH_END, to_cents('5000'))
        self.assertEqual(response.status_code, 302)
        with self.assertRaisesRegex(ValueError, 'reconciled accounting period'):
            mark_deposit_cleared(entry, date(2026, 10, 20), actor=self.admin)
        entry.refresh_from_db()
        self.assertIsNone(entry.date_cleared)

    def test_authorized_unlock_clearance_renewal_and_relock_workflow(self):
        file = self.make_file('Authorized Clearance Correction Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=date(2026, 10, 14),
            date_deposited=date(2026, 10, 15), date_cleared=None, payer='Depositor',
            method='cheque', reference='OCT-AUTH', actor=self.admin,
        )
        recon = self._locked_november(file, to_cents('5000'))
        # Unlock requires a reason and marks reconciliation for renewed review.
        with self.assertRaisesRegex(ValueError, 'requires a reason'):
            unlock_period(NOV_MONTH_END, actor=self.admin, reason='')
        unlock_period(
            NOV_MONTH_END, actor=self.admin,
            reason='Correct historical October clearance',
        )
        self.assertFalse(period_is_locked(NOV_MONTH_END))
        recon.refresh_from_db()
        self.assertTrue(recon.requires_review)
        mark_deposit_cleared(entry, date(2026, 10, 20), actor=self.admin)
        entry.refresh_from_db()
        self.assertEqual(entry.date_cleared, date(2026, 10, 20))
        recon.refresh_from_db()
        self.assertTrue(recon.requires_review)
        # Renewed reconciliation saves history and permits relocking.
        renewed = self.post_reconciliation(
            NOV_MONTH_END, to_cents('5000'), uploaded=True, notes='Renewed review',
        )
        self.assertEqual(renewed.status_code, 302)
        recon.refresh_from_db()
        self.assertTrue(recon.uploaded_file)
        from transactions.models import QuickBooksReconciliationHistory
        self.assertTrue(QuickBooksReconciliationHistory.objects.filter(
            month_end=NOV_MONTH_END,
        ).exists())
        lock_period(NOV_MONTH_END, actor=self.admin)
        self.assertTrue(period_is_locked(NOV_MONTH_END))
        from core.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(action='Trust period unlocked').exists())
        self.assertTrue(AuditLog.objects.filter(action='Trust deposit cleared').exists())
        self.assertTrue(AuditLog.objects.filter(action='Trust period locked').exists())

    def test_clearance_date_validation_and_overwrite_protection(self):
        file = self.make_file('Clearance Validation Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=NOV_DEPOSIT,
            date_deposited=NOV_DEPOSIT, date_cleared=None, payer='Depositor',
            method='cheque', reference='VALIDATE-DEP', actor=self.admin,
        )
        with self.assertRaisesRegex(ValueError, 'future'):
            mark_deposit_cleared(
                entry, self.today + timedelta(days=1), actor=self.admin,
            )
        with self.assertRaisesRegex(ValueError, 'on or after the deposit date'):
            mark_deposit_cleared(
                entry, NOV_DEPOSIT - timedelta(days=1), actor=self.admin,
            )
        mark_deposit_cleared(
            entry, NOV_DEPOSIT + timedelta(days=1), actor=self.admin,
        )
        entry.refresh_from_db()
        original_clear = entry.date_cleared
        with self.assertRaisesRegex(ValueError, 'already marked cleared'):
            mark_deposit_cleared(entry, DEC_CLEARED, actor=self.admin)
        entry.date_cleared = DEC_CLEARED
        with self.assertRaises(ValidationError):
            entry.save()
        entry.refresh_from_db()
        self.assertEqual(entry.date_cleared, original_clear)


class BuyerCommissionCollectionTests(SixFixesTestBase):
    def _buyer_resale(self, address='Buyer Collection Road'):
        file = self.make_file(address, representation='buyer')
        add_billing_side(file, 'buyer', '14285.71')
        add_billing_side(file, 'seller', '0')
        sync_file_assignments(file, actor=self.admin)
        return file

    def _receipt(self, file, amount, source, received_on, reference):
        return NonTrustReceipt.objects.create(
            file=file, source=source, amount_cents=to_cents(amount),
            received_on=received_on, payer='Payer', payment_method='e_transfer',
            reference=reference, created_by=self.admin,
        )

    def test_a_other_receipt_only_does_not_satisfy_commission_collection(self):
        file = self._buyer_resale('Other Receipt Only Road')
        self._receipt(file, '15000', 'other', date(2026, 12, 5), 'OTHER-ONLY')
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['expected_cents'], to_cents('15000'))
        self.assertEqual(summary['eligible_received_cents'], 0)
        self.assertEqual(summary['other_receipts_cents'], to_cents('15000'))
        self.assertEqual(summary['outstanding_cents'], to_cents('15000'))
        self.assertIsNone(summary['collection_date'])
        preview = payout_push_preview(file)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any(
            'buyer-side commission received' in blocker.lower()
            for blocker in preview['blockers']
        ))
        with self.assertRaisesRegex(ValueError, 'buyer-side commission received'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.today - timedelta(days=1),
                reference='OTHER-PAY', confirmed=True,
            )
        self.assertFalse(file.agent_payouts.exists())
        blockers = file_completion_blockers(file)
        self.assertTrue(any(
            'commission' in blocker.lower() or 'office collection proof' in blocker.lower()
            for blocker in blockers
        ))
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        buyer = page.context['buyer_trust_summary']
        self.assertEqual(buyer['commission_received_cents'], 0)
        self.assertEqual(buyer['commission_outstanding_cents'], to_cents('15000'))
        self.assertEqual(buyer['other_non_trust_receipts_cents'], to_cents('15000'))
        self.assertEqual(buyer['commission_collection_status'], 'Commission collection outstanding')

    def test_b_partial_eligible_commission_plus_other_still_blocks(self):
        file = self._buyer_resale('Partial Commission Road')
        self._receipt(file, '10000', 'buyer_commission', date(2026, 12, 4), 'ELIG-10')
        self._receipt(file, '5000', 'other', date(2026, 12, 5), 'OTHER-5')
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['eligible_received_cents'], to_cents('10000'))
        self.assertEqual(summary['other_receipts_cents'], to_cents('5000'))
        self.assertEqual(summary['outstanding_cents'], to_cents('5000'))
        self.assertIsNone(summary['collection_date'])
        preview = payout_push_preview(file)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any(
            'less than the expected commission' in blocker.lower()
            for blocker in preview['blockers']
        ))
        with self.assertRaisesRegex(ValueError, 'less than the expected commission'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.today - timedelta(days=1),
                reference='PARTIAL-PAY', confirmed=True,
            )
        self.assertFalse(file.agent_payouts.exists())

    def test_c_fully_collected_eligible_commission_allows_payout_and_duplicate_protection_holds(self):
        file = self._buyer_resale('Fully Collected Commission Road')
        receipt = self._receipt(
            file, '15000', 'buyer_commission', date(2026, 12, 5), 'ELIG-15',
        )
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['eligible_received_cents'], to_cents('15000'))
        self.assertEqual(summary['outstanding_cents'], 0)
        self.assertEqual(summary['status'], 'Commission collected into chequing')
        self.assertEqual(summary['collection_date'], receipt.received_on)
        preview = payout_push_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(preview['required_collection_date'], date(2026, 12, 5))
        with self.assertRaisesRegex(ValueError, 'cannot be earlier'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=date(2026, 12, 4),
                reference='TOO-EARLY', confirmed=True,
            )
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=date(2026, 12, 6),
            reference='COLLECTED-OK', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        payout = file.agent_payouts.get(kind='payout')
        # Same-date repeat is idempotent; another date cannot duplicate/rewrite.
        repeat = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=date(2026, 12, 6),
            reference='COLLECTED-OK', confirmed=True,
        )
        self.assertTrue(repeat['already_posted'])
        self.assertEqual(file.agent_payouts.filter(kind='payout').count(), 1)
        with self.assertRaisesRegex(ValueError, 'already been pushed'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=date(2026, 12, 7),
                reference='DUPLICATE', confirmed=True,
            )
        self.assertEqual(file.agent_payouts.get(kind='payout').pk, payout.pk)

    def test_d_multiple_eligible_receipts_use_date_sufficient_commission_was_received(self):
        file = self._buyer_resale('Multiple Commission Road')
        self._receipt(file, '10000', 'buyer_commission', date(2026, 12, 1), 'M-1')
        second = self._receipt(
            file, '5000', 'buyer_commission', date(2026, 12, 5), 'M-2',
        )
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['eligible_received_cents'], to_cents('15000'))
        self.assertEqual(summary['outstanding_cents'], 0)
        self.assertEqual(summary['collection_date'], second.received_on)
        preview = payout_push_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(preview['required_collection_date'], date(2026, 12, 5))
        with self.assertRaisesRegex(ValueError, 'cannot be earlier'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=date(2026, 12, 4),
                reference='M-EARLY', confirmed=True,
            )
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=date(2026, 12, 5),
            reference='M-OK', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(file.agent_payouts.filter(kind='payout').exists())

    def test_e_later_other_receipt_does_not_block_or_change_collection_date(self):
        file = self._buyer_resale('Later Other Receipt Road')
        self._receipt(file, '15000', 'buyer_commission', date(2026, 12, 5), 'L-ELIG')
        self._receipt(file, '750', 'other', date(2026, 12, 10), 'L-OTHER')
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['collection_date'], date(2026, 12, 5))
        self.assertEqual(summary['other_receipts_cents'], to_cents('750'))
        preview = payout_push_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(preview['required_collection_date'], date(2026, 12, 5))
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=date(2026, 12, 6),
            reference='L-OK', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(file.agent_payouts.filter(kind='payout').exists())

    def test_f_trust_ledger_isolation_for_all_non_trust_receipts(self):
        file = self._buyer_resale('Receipt Trust Isolation Road')
        post_trust_deposit(
            file, amount_cents=to_cents('500'), date_received=date(2026, 11, 10),
            date_deposited=date(2026, 11, 10), date_cleared=date(2026, 11, 10),
            payer='Trust Depositor', method='cheque', reference='TRUST-ISO',
            actor=self.admin,
        )
        before_total = trust_ledger_trial_balance(as_of=date(2026, 12, 15))['all_total_cents']
        before_rows = len(trust_transactions(file))
        self._receipt(file, '10000', 'buyer_commission', date(2026, 12, 4), 'ISO-ELIG')
        self._receipt(file, '5000', 'other', date(2026, 12, 5), 'ISO-OTHER')
        after_total = trust_ledger_trial_balance(as_of=date(2026, 12, 15))['all_total_cents']
        self.assertEqual(after_total, before_total)
        self.assertEqual(trust_current_balance_cents(file), to_cents('500'))
        self.assertEqual(len(trust_transactions(file)), before_rows)
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 0)
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), 1)
