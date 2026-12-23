"""Focused regression tests for the final three trust financial integrity corrections."""
import io
from datetime import date
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone

from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents
from tests.test_trust_six_fixes import SixFixesTestBase, add_billing_side
from transactions.models import (
    QuickBooksReconciliation, TrustBalancePayment, TrustDeposit,
    TrustFileProfile, TrustPayout, TrustPeriodLock, TrustRefundAllocation,
)
from transactions.services import (
    commission_payout_summary, transaction_workflow,
    trust_current_balance_cents,
)
from transactions.trust_workflow import (
    buyer_deposit_transfer_figures, cleared_available_cents,
    close_trust_file, financial_shortfall_state,
    journal_reconciliation, ledger_fingerprint, lock_period,
    mark_deposit_cleared, post_trust_deposit, post_trust_payout,
    release_trust_hold, reverse_balance_payment, reverse_deposit_nsf,
    reverse_payout, save_reconciliation_record, trust_profile_for,
)

NOV10 = date(2026, 11, 10)
NOV11 = date(2026, 11, 11)
NOV12 = date(2026, 11, 12)
NOV14 = date(2026, 11, 14)
NOV15 = date(2026, 11, 15)
NOV16 = date(2026, 11, 16)
NOV17 = date(2026, 11, 17)
NOV20 = date(2026, 11, 20)
NOV30 = date(2026, 11, 30)
DEC5 = date(2026, 12, 5)


class FinalEdgeCaseBase(SixFixesTestBase):
    def setUp(self):
        super().setUp()
        self.assertGreaterEqual(self.today, date(2026, 12, 18))

    def _deposit(self, file, amount, *, payer='Customer A', received=NOV10,
                 deposited=NOV10, cleared=NOV10, reference='DEP-1'):
        return post_trust_deposit(
            file, amount_cents=to_cents(amount), date_received=received,
            date_deposited=deposited, date_cleared=cleared, payer=payer,
            method='cheque', reference=reference, actor=self.admin,
        )

    def _balance(self, file, amount, *, payer='Lawyer LLP', received=NOV10,
                 deposited=NOV10, cleared=NOV10, reference='BAL-1'):
        return TrustBalancePayment.objects.create(
            file=file, amount_cents=to_cents(amount), received_from=payer,
            payer=payer, method='cheque', reference=reference,
            date_received=received, date_deposited=deposited,
            date_cleared=cleared, created_by=self.admin,
        )

    def _refund(self, file, amount, payee, *, date_paid, reference='REF-1'):
        return post_trust_payout(
            file, payment_type='deposit_refund', amount_cents=to_cents(amount),
            date_paid=date_paid, paid_to=payee, method='cheque',
            reference=reference, actor=self.admin,
        )

    def _post_adjustment(self, file, amount, *, effective=NOV11,
                         deposit=True, reference='ADJ-1'):
        payload = {
            'amount': amount, 'method': 'cheque',
            'date_received': effective.isoformat(),
            'date_deposited': effective.isoformat(),
            'date_cleared': '', 'reference': reference,
            'notes': 'Adjustment test reason',
        }
        if deposit:
            payload['payer'] = 'Office adjustment'
            url = f'/files/{file.pk}/trust/deposit/'
        else:
            payload['received_from'] = 'Office adjustment'
            payload['payer'] = 'Office adjustment'
            url = f'/files/{file.pk}/trust/balance/'
        return self.client.post(url, payload)

    def _balanced_refund_scenario(self, address='Edge A Backdated Road',
                                  later_cleared=False):
        file = self.make_file(address)
        cleared = self._deposit(
            file, '1000', payer='Customer A', reference='CLEARED-1',
        )
        self._deposit(
            file, '800', payer='Customer B', cleared=None, reference='UNCLEARED-1',
        )
        self._refund(
            file, '500', 'Customer A', date_paid=NOV12, reference='REFUND-500',
        )
        if later_cleared:
            self._deposit(
                file, '5000', payer='Later Depositor', received=NOV20,
                deposited=NOV20, cleared=NOV20, reference='LATER-5000',
            )
        return file, cleared

    def _buyer_resale_file(self, address):
        file = self.make_file(address, representation='buyer')
        return file


class ExactReproductionTests(FinalEdgeCaseBase):
    def test_a1_backdated_negative_adjustment_creating_cleared_shortfall_rejected(self):
        file = self.make_file('Edge A1 Backdated Adjustment Road')
        self._deposit(file, '1000', payer='Customer A', reference='A1-CLEARED')
        self._deposit(
            file, '800', payer='Customer B', cleared=None, reference='A1-UNCLEARED',
        )
        self._refund(
            file, '500', 'Customer A', date_paid=NOV12, reference='A1-REFUND',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1300'))
        self.assertEqual(cleared_available_cents(file), to_cents('500'))
        response = self._post_adjustment(
            file, '-750', effective=NOV11, reference='A1-ADJ',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '$250.00 cleared-funds shortfall')
        self.assertContains(response, 'November 12, 2026')
        self.assertContains(response, 'cleared-funds shortfall')
        self.assertFalse(file.trust_deposits.filter(amount_cents__lt=0).exists())
        self.assertEqual(trust_current_balance_cents(file), to_cents('1300'))
        self.assertEqual(cleared_available_cents(file), to_cents('500'))
        self.assertEqual(file.trust_payouts.count(), 1)

    def test_b1_buyer_refund_reversal_restores_money_once(self):
        file = self._buyer_resale_file('Edge B1 Buyer Refund Reversal Road')
        self._deposit(file, '1000', payer='Buyer Depositor', reference='B1-DEP')
        refund = self._refund(
            file, '500', 'Buyer Depositor', date_paid=NOV12, reference='B1-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file), to_cents('1000'))
        self.assertEqual(figures['total_buyer_deposit_cents'], to_cents('1000'))
        self.assertEqual(figures['cleared_buyer_deposit_cents'], to_cents('1000'))
        self.assertEqual(figures['refunded_cents'], 0)
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('1000'))

    def test_c1_nsf_shortfall_masked_by_uncleared_money_places_hold(self):
        file = self.make_file('Edge C1 NSF Masked Shortfall Road')
        original = self._deposit(
            file, '1000', payer='Customer A', reference='C1-CLEARED',
        )
        self._deposit(
            file, '800', payer='Customer B', cleared=None, reference='C1-UNCLEARED',
        )
        self._refund(
            file, '500', 'Customer A', date_paid=NOV12, reference='C1-REFUND',
        )
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('shortfall', profile.hold_reason.lower())
        state = financial_shortfall_state(file)
        self.assertEqual(state['posted_balance_cents'], to_cents('300'))
        self.assertEqual(state['cleared_available_cents'], to_cents('-500'))
        self.assertEqual(state['pending_clearance_cents'], to_cents('800'))
        self.assertEqual(state['shortfall_cents'], to_cents('500'))
        self.assertTrue(state['on_hold'])
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Urgent NSF shortfall')
        self.assertContains(page, 'Available cleared funds are short by $500.00.')
        self.assertContains(
            page,
            'Current Trust includes $800.00 awaiting bank clearance.',
        )
        self.assertContains(
            page,
            'This file is on financial hold. Ordinary payments are blocked until '
            'the shortfall is resolved and reviewed.',
        )


class GroupANegativeAdjustmentTimelineTests(FinalEdgeCaseBase):
    def test_a2_valid_backdated_adjustment_allowed_at_boundary(self):
        file, _cleared = self._balanced_refund_scenario('Edge A2 Valid Boundary Road')
        response = self._post_adjustment(
            file, '-500', effective=NOV11, reference='A2-ADJ',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trust_current_balance_cents(file), to_cents('800'))
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertTrue(
            file.trust_deposits.filter(amount_cents=to_cents('-500')).exists()
        )

    def test_a3_one_cent_over_boundary_rejected(self):
        file, _cleared = self._balanced_refund_scenario('Edge A3 Cent Boundary Road')
        response = self._post_adjustment(
            file, '-500.01', effective=NOV11, reference='A3-ADJ',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '$0.01 cleared-funds shortfall')
        self.assertFalse(file.trust_deposits.filter(amount_cents__lt=0).exists())
        self.assertEqual(trust_current_balance_cents(file), to_cents('1300'))
        self.assertEqual(cleared_available_cents(file), to_cents('500'))

    def test_a4_negative_balance_payment_adjustment_rejected_identically(self):
        file, _cleared = self._balanced_refund_scenario('Edge A4 Balance Adjustment Road')
        response = self._post_adjustment(
            file, '-750', effective=NOV11, deposit=False, reference='A4-BAL-ADJ',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '$250.00 cleared-funds shortfall')
        self.assertFalse(
            file.trust_balance_payments.filter(amount_cents__lt=0).exists()
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1300'))
        self.assertEqual(cleared_available_cents(file), to_cents('500'))

    def test_a5_intermediate_deficit_rejected_even_when_later_deposit_restores(self):
        file, _cleared = self._balanced_refund_scenario(
            'Edge A5 Historical Deficit Restored Road', later_cleared=True,
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('6300'))
        self.assertEqual(cleared_available_cents(file), to_cents('5500'))
        response = self._post_adjustment(
            file, '-750', effective=NOV11, reference='A5-ADJ',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '$250.00 cleared-funds shortfall')
        self.assertContains(response, 'November 12, 2026')
        self.assertFalse(file.trust_deposits.filter(amount_cents__lt=0).exists())
        self.assertEqual(trust_current_balance_cents(file), to_cents('6300'))
        self.assertEqual(cleared_available_cents(file), to_cents('5500'))

    def test_a6_protected_accounting_period_rejects_adjustment_without_changes(self):
        file = self.make_file('Edge A6 Protected Period Road')
        self._deposit(file, '1000', payer='Customer A', reference='A6-DEP')
        actual = to_cents('1000')
        save_reconciliation_record(
            month_end=NOV30, trust_account_balance_cents=actual,
            upload=SimpleUploadedFile(
                'a6-evidence.pdf', b'%PDF-1.4 evidence',
                content_type='application/pdf',
            ),
            actor=self.admin,
        )
        lock_period(NOV30, actor=self.admin)
        recon = QuickBooksReconciliation.objects.get(month_end=NOV30)
        fingerprint = ledger_fingerprint(NOV30)
        response = self._post_adjustment(
            file, '-100', effective=NOV20, reference='A6-ADJ',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'locked')
        self.assertFalse(file.trust_deposits.filter(amount_cents__lt=0).exists())
        recon.refresh_from_db()
        self.assertEqual(ledger_fingerprint(NOV30), fingerprint)
        self.assertEqual(recon.ledger_fingerprint, fingerprint)
        self.assertTrue(TrustPeriodLock.objects.filter(
            month_end=NOV30, unlocked_at__isnull=True,
        ).exists())

    def test_a7_real_nsf_exception_still_allowed_and_hold_activated(self):
        file, original = self._balanced_refund_scenario('Edge A7 Real NSF Exception Road')
        payout, already = reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Actual bank-returned cheque NSF',
        )
        self.assertFalse(already)
        self.assertEqual(payout.payment_type, 'nsf_reversal')
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('shortfall', profile.hold_reason.lower())
        self.assertTrue(AuditLog.objects.filter(
            action='Trust file placed on hold',
            object_type='TransactionFile', object_id=str(file.pk),
            summary__icontains='shortfall',
        ).exists())


class GroupBBuyerRefundAndTransferReversalTests(FinalEdgeCaseBase):
    def test_b2_full_refund_reversal_does_not_double_principal(self):
        file = self._buyer_resale_file('Edge B2 Full Buyer Reversal Road')
        self._deposit(file, '5000', payer='Buyer Depositor', reference='B2-DEP')
        refund = self._refund(
            file, '5000', 'Buyer Depositor', date_paid=NOV12, reference='B2-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['total_buyer_deposit_cents'], to_cents('5000'))
        self.assertEqual(figures['cleared_buyer_deposit_cents'], to_cents('5000'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('5000'))

    def test_b3_multiple_partial_refunds_reverse_only_selected_refund(self):
        file = self._buyer_resale_file('Edge B3 Multiple Partial Reversals Road')
        self._deposit(file, '10000', payer='Buyer Depositor', reference='B3-DEP')
        refund_a = self._refund(
            file, '2000', 'Buyer Depositor', date_paid=NOV12, reference='B3-REFA',
        )
        self._refund(
            file, '1000', 'Buyer Depositor', date_paid=NOV14, reference='B3-REFB',
        )
        reverse_payout(
            refund_a, reversal_date=NOV16, actor=self.admin, reason='Refund A returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['refunded_cents'], to_cents('1000'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('9000'))
        self.assertEqual(figures['total_buyer_deposit_cents'], to_cents('10000'))

    def test_b4_listing_brokerage_transfer_reversal_restores_once(self):
        file = self._buyer_resale_file('Edge B4 Listing Transfer Reversal Road')
        listing = Contact.objects.create(company='Listing Realty Ltd.')
        FileContact.objects.create(
            file=file, contact=listing, role='opposite_brokerage',
        )
        profile = trust_profile_for(file)
        profile.acceptance_date = date(2026, 11, 1)
        profile.save(update_fields=['acceptance_date'])
        self._deposit(file, '5000', payer='Buyer Depositor', reference='B4-DEP')
        transfer = post_trust_payout(
            file, payment_type='listing_brokerage', amount_cents=to_cents('3000'),
            date_paid=NOV12, paid_to='Listing Realty Ltd.', method='cheque',
            reference='B4-TRANSFER', actor=self.admin,
        )
        reverse_payout(
            transfer, reversal_date=NOV16, actor=self.admin,
            reason='Listing transfer returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['total_buyer_deposit_cents'], to_cents('5000'))
        self.assertEqual(figures['transferred_cents'], 0)
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('5000'))
        self.assertEqual(cleared_available_cents(file), to_cents('5000'))

    def test_b5_historical_reversal_uses_effective_date(self):
        file = self._buyer_resale_file('Edge B5 Historical Buyer Reversal Road')
        self._deposit(file, '1000', payer='Buyer Depositor', reference='B5-DEP')
        refund = self._refund(
            file, '500', 'Buyer Depositor', date_paid=NOV12, reference='B5-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        for check_date, expected in (
            (date(2026, 11, 11), to_cents('1000')),
            (date(2026, 11, 13), to_cents('500')),
            (date(2026, 11, 15), to_cents('500')),
            (NOV16, to_cents('1000')),
            (date(2026, 11, 17), to_cents('1000')),
        ):
            figures = buyer_deposit_transfer_figures(file, as_of=check_date)
            self.assertEqual(
                figures['remaining_transferable_cents'], expected,
                f'date {check_date}',
            )

    def test_b6_duplicate_reversal_is_idempotent(self):
        file = self._buyer_resale_file('Edge B6 Duplicate Buyer Reversal Road')
        self._deposit(file, '1000', payer='Buyer Depositor', reference='B6-DEP')
        refund = self._refund(
            file, '500', 'Buyer Depositor', date_paid=NOV12, reference='B6-REF',
        )
        first, already = reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        self.assertFalse(already)
        second, already_again = reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Duplicate click',
        )
        self.assertTrue(already_again)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(
            TrustDeposit.objects.filter(reverses_payout=refund).count(), 1,
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('1000'))

    def test_b7_negative_adjustment_and_refund_reversal_combined(self):
        file = self._buyer_resale_file('Edge B7 Adjustment Reversal Road')
        self._deposit(file, '5000', payer='Buyer Depositor', reference='B7-DEP')
        response = self._post_adjustment(
            file, '-1000', effective=NOV12, reference='B7-ADJ',
        )
        self.assertEqual(response.status_code, 302)
        refund = self._refund(
            file, '1000', 'Buyer Depositor', date_paid=NOV16, reference='B7-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV20, actor=self.admin, reason='Refund returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(cleared_available_cents(file), to_cents('4000'))
        self.assertEqual(figures['cleared_buyer_deposit_cents'], to_cents('4000'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('4000'))

    def test_b8_mixed_sources_exclude_unrelated_balance_payment(self):
        file = self._buyer_resale_file('Edge B8 Mixed Sources Road')
        self._deposit(file, '5000', payer='Buyer Depositor', reference='B8-DEP')
        self._balance(
            file, '3000', payer='Lawyer LLP', cleared=NOV10, reference='B8-BAL',
        )
        refund = self._refund(
            file, '1000', 'Buyer Depositor', date_paid=NOV12, reference='B8-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['total_buyer_deposit_cents'], to_cents('5000'))
        self.assertEqual(figures['cleared_buyer_deposit_cents'], to_cents('5000'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('5000'))

    def test_b9_replacement_refund_after_reversal_reduces_remaining_once(self):
        file = self._buyer_resale_file('Edge B9 Replacement Refund Road')
        self._deposit(file, '1000', payer='Buyer Depositor', reference='B9-DEP')
        refund = self._refund(
            file, '500', 'Buyer Depositor', date_paid=NOV12, reference='B9-REF',
        )
        reverse_payout(
            refund, reversal_date=NOV16, actor=self.admin, reason='Refund returned',
        )
        self._refund(
            file, '300', 'Buyer Depositor', date_paid=NOV17, reference='B9-REF2',
        )
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['refunded_cents'], to_cents('300'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('700'))


class GroupCNSFHoldTests(FinalEdgeCaseBase):
    def test_c2_positive_ledger_negative_cleared_blocks_ordinary_payments(self):
        file, _original = self._balanced_refund_scenario('Edge C2 Positive Ledger Block Road')
        original = file.trust_deposits.filter(payer='Customer A').first()
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        with self.assertRaisesRegex(ValueError, 'on hold|shortfall'):
            post_trust_payout(
                file, payment_type='deposit_refund', amount_cents=to_cents('1'),
                date_paid=NOV17, paid_to='Customer A', method='cheque',
                reference='C2-BLOCKED', actor=self.admin,
            )
        self.assertEqual(file.trust_payouts.filter(payment_type='deposit_refund').count(), 1)
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')

    def test_c3_zero_ledger_negative_cleared_hold_and_closure_blocked(self):
        file = self.make_file('Edge C3 Zero Ledger Negative Cleared Road')
        original = self._deposit(
            file, '1000', payer='Customer A', reference='C3-CLEARED',
        )
        self._deposit(
            file, '1000', payer='Customer B', cleared=None, reference='C3-UNCLEARED',
        )
        self._refund(
            file, '1000', 'Customer A', date_paid=NOV12, reference='C3-REFUND',
        )
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), to_cents('-1000'))
        state = financial_shortfall_state(file)
        self.assertEqual(state['shortfall_cents'], to_cents('1000'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        with self.assertRaisesRegex(ValueError, 'on hold|shortfall'):
            close_trust_file(file, actor=self.admin)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')

    def test_c4_negative_ledger_and_cleared_shortfall_not_double_counted(self):
        file = self.make_file('Edge C4 Negative Ledger Cleared Road')
        original = self._deposit(
            file, '1000', payer='Customer A', reference='C4-CLEARED',
        )
        self._deposit(
            file, '800', payer='Customer B', cleared=None, reference='C4-UNCLEARED',
        )
        self._refund(
            file, '1000', 'Customer A', date_paid=NOV12, reference='C4-REFUND',
        )
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('-200'))
        self.assertEqual(cleared_available_cents(file), to_cents('-1000'))
        state = financial_shortfall_state(file)
        self.assertEqual(state['ledger_shortfall_cents'], to_cents('200'))
        self.assertEqual(state['cleared_shortfall_cents'], to_cents('1000'))
        self.assertEqual(state['shortfall_cents'], to_cents('1000'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Urgent NSF shortfall')
        self.assertContains(page, 'Available cleared funds are short by $1,000.00.')

    def test_c5_returned_balance_payment_masked_shortfall_places_hold(self):
        file = self.make_file('Edge C5 Returned Balance Payment Road')
        payment = self._balance(
            file, '1000', payer='Lawyer LLP', cleared=NOV10, reference='C5-BAL',
        )
        self._deposit(
            file, '800', payer='Customer B', cleared=None, reference='C5-UNCLEARED',
        )
        self._refund(
            file, '500', 'Lawyer LLP', date_paid=NOV12, reference='C5-REFUND',
        )
        reverse_balance_payment(
            payment, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned lawyer cheque NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')

    def test_c6_uncleared_nsf_creates_no_false_shortfall_or_hold(self):
        file = self.make_file('Edge C6 Uncleared NSF No False Hold Road')
        original = self._deposit(
            file, '1000', payer='Customer A', cleared=None, reference='C6-UNCLEARED',
        )
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned uncleared cheque NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), 0)
        state = financial_shortfall_state(file)
        self.assertEqual(state['shortfall_cents'], 0)
        self.assertFalse(state['on_hold'])
        self.assertFalse(AuditLog.objects.filter(
            action='Trust financial shortfall recorded',
            object_type='TransactionFile', object_id=str(file.pk),
        ).exists())

    def test_c7_restoring_funds_does_not_silent_release_and_allows_reviewed_release(self):
        file, _original = self._balanced_refund_scenario('Edge C7 Restore Shortfall Road')
        original = file.trust_deposits.filter(payer='Customer A').first()
        uncleared = file.trust_deposits.filter(payer='Customer B').first()
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        mark_deposit_cleared(uncleared, NOV20, actor=self.admin)
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('300'))
        state = financial_shortfall_state(file)
        self.assertEqual(state['shortfall_cents'], 0)
        self.assertTrue(state['resolved_pending_review'])
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Financial shortfall resolved')
        self.assertContains(
            page,
            'Financial shortfall resolved. Administrator review is required before '
            'releasing the hold.',
        )
        released = release_trust_hold(
            file, 'Reviewed clearing of replacement funds', actor=self.admin,
        )
        self.assertEqual(released.status, 'open')
        self.assertEqual(released.hold_reason, '')
        self.assertTrue(AuditLog.objects.filter(
            action='Trust hold released', object_type='TransactionFile',
            object_id=str(file.pk),
        ).exists())

    def test_c8_premature_release_rejected_while_shortfall_exists(self):
        file, _original = self._balanced_refund_scenario('Edge C8 Premature Release Road')
        original = file.trust_deposits.filter(payer='Customer A').first()
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        with self.assertRaisesRegex(ValueError, 'cannot be released while a financial shortfall'):
            release_trust_hold(file, 'Trying to release too early', actor=self.admin)
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        response = self.client.post(f'/files/{file.pk}/trust/hold/', {
            'action': 'open', 'reason': 'Attempt through endpoint',
        })
        self.assertEqual(response.status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        profile_response = self.post_profile(
            file, status='open', hold_reason='Attempt through header form',
        )
        self.assertEqual(profile_response.status_code, 200)
        self.assertContains(profile_response, 'cannot be released while a financial shortfall')
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')

    def test_c9_existing_dispute_hold_reason_preserved_and_shortfall_logged(self):
        file = self.make_file('Edge C9 Existing Hold Preserved Road')
        original = self._deposit(file, '1000', payer='Customer A', reference='C9-CLEARED')
        self._deposit(file, '800', payer='Customer B', cleared=None, reference='C9-UN')
        self._refund(file, '500', 'Customer A', date_paid=NOV12, reference='C9-REF')
        profile = trust_profile_for(file)
        profile.status = 'on_hold'
        profile.hold_reason = 'Dispute — client complaint pending review'
        profile.save(update_fields=['status', 'hold_reason', 'updated_at'])
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertEqual(
            profile.hold_reason, 'Dispute — client complaint pending review',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        self.assertTrue(AuditLog.objects.filter(
            action='Trust financial shortfall recorded',
            object_type='TransactionFile', object_id=str(file.pk),
            summary__icontains='existing hold reason preserved',
        ).exists())
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Urgent NSF shortfall')
        self.assertContains(page, 'Available cleared funds are short by $500.00.')

    def test_c10_duplicate_nsf_submission_moves_and_logs_once(self):
        file, original = self._balanced_refund_scenario('Edge C10 Duplicate NSF Road')
        first, already = reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        self.assertFalse(already)
        second, already_again = reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Duplicate submission',
        )
        self.assertTrue(already_again)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(
            TrustPayout.objects.filter(reverses_deposit=original).count(), 1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='Trust file placed on hold',
                object_type='TransactionFile', object_id=str(file.pk),
            ).count(),
            1,
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('300'))
        self.assertEqual(cleared_available_cents(file), to_cents('-500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')

    def test_c11_backdated_nsf_temporary_historical_deficit_flagged(self):
        file = self.make_file('Edge C11 Backdated NSF Historical Deficit Road')
        original = self._deposit(
            file, '1000', payer='Customer A', cleared=NOV10, reference='C11-CLEARED',
        )
        self._refund(file, '500', 'Customer A', date_paid=NOV12, reference='C11-REFUND')
        self._deposit(
            file, '5000', payer='Later Depositor', received=NOV20,
            deposited=NOV20, cleared=NOV20, reference='C11-LATER',
        )
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Backdated bank-returned cheque NSF',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('4500'))
        self.assertEqual(cleared_available_cents(file), to_cents('4500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('temporary historical shortfall', profile.hold_reason.lower())
        self.assertIn('$500.00', profile.hold_reason)
        state = financial_shortfall_state(file)
        self.assertEqual(state['shortfall_cents'], 0)
        self.assertTrue(state['resolved_pending_review'])
        self.assertTrue(AuditLog.objects.filter(
            action='Trust file placed on hold',
            object_type='TransactionFile', object_id=str(file.pk),
            summary__icontains='shortfall',
        ).exists())

    def test_c12_genuine_incoming_replacement_payment_allowed_while_on_hold(self):
        file, _original = self._balanced_refund_scenario('Edge C12 Incoming While Hold Road')
        original = file.trust_deposits.filter(payer='Customer A').first()
        reverse_deposit_nsf(
            original, reversal_date=NOV17, actor=self.admin,
            reason='Bank returned original deposit NSF',
        )
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '5000', 'payer': 'Replacement Depositor', 'method': 'cheque',
            'date_received': NOV20.isoformat(), 'date_deposited': NOV20.isoformat(),
            'date_cleared': NOV20.isoformat(), 'reference': 'C12-REPLACEMENT',
            'notes': 'Replacement cleared funds',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            file.trust_deposits.filter(amount_cents=to_cents('5000')).exists()
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('5300'))
        self.assertEqual(cleared_available_cents(file), to_cents('4500'))
        profile = trust_profile_for(file)
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        state = financial_shortfall_state(file)
        self.assertEqual(state['shortfall_cents'], 0)
        self.assertTrue(state['resolved_pending_review'])


class GroupDRegressionProtectionTests(FinalEdgeCaseBase):
    def test_d1_previous_backdated_double_refund_still_blocked(self):
        file = self.make_file('Edge D1 Backdated Double Refund Road')
        deposit = self._deposit(file, '1000', payer='Customer A', reference='D1-DEP')
        self._refund(file, '1000', 'Customer A', date_paid=NOV20, reference='D1-REF20')
        with self.assertRaisesRegex(ValueError, 'already been fully refunded'):
            self._refund(
                file, '1000', 'Customer A', date_paid=NOV15, reference='D1-REF15',
            )
        self.assertEqual(file.trust_payouts.count(), 1)
        self.assertEqual(
            sum(a.amount_cents for a in TrustRefundAllocation.objects.filter(deposit=deposit)),
            to_cents('1000'),
        )

    def test_d2_d3_live_style_14280_and_journal_reconciliation(self):
        file = self.make_file('Edge D2 D3 Live Style Road')
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10, reference='D2-DEP')
        response = self._post_adjustment(
            file, '-4999', effective=NOV12, reference='D2-ADJ',
        )
        self.assertEqual(response.status_code, 302)
        self._balance(
            file, '14279', payer='Lawyer LLP', received=date(2026, 11, 13),
            deposited=date(2026, 11, 13), cleared=None, reference='D2-BAL',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('14280'))
        self.assertEqual(cleared_available_cents(file), to_cents('1'))
        state = financial_shortfall_state(file)
        self.assertEqual(state['pending_clearance_cents'], to_cents('14279'))
        self.assertEqual(state['shortfall_cents'], 0)
        recon = journal_reconciliation(date(2026, 11, 1), NOV30, as_of=NOV30)
        self.assertEqual(recon['opening_cents'], 0)
        self.assertEqual(recon['receipts_total_cents'], to_cents('19279'))
        self.assertEqual(recon['disbursements_total_cents'], 0)
        self.assertEqual(recon['adjustments_net_cents'], to_cents('-4999'))
        self.assertEqual(recon['calculated_closing_cents'], to_cents('14280'))
        self.assertEqual(recon['ledger_closing_cents'], to_cents('14280'))
        self.assertEqual(recon['trial_balance_closing_cents'], to_cents('14280'))
        self.assertEqual(recon['difference_cents'], 0)
        self.assertTrue(recon['reconciled'])
        self.assertEqual(recon['status_label'], 'Ledger totals matched')

    def test_d4_historical_november_reports_unchanged_by_december_reversal(self):
        file = self.make_file('Edge D4 Historical December Reversal Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10, reference='D4-DEP')
        refund = self._refund(
            file, '500', 'Customer A', date_paid=NOV12, reference='D4-REF',
        )
        november_cleared = cleared_available_cents(file, as_of=NOV30)
        november_balance = trust_current_balance_cents(file)
        reverse_payout(
            refund, reversal_date=DEC5, actor=self.admin, reason='December reversal',
        )
        self.assertEqual(cleared_available_cents(file, as_of=NOV30), november_cleared)
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
        self.assertEqual(november_cleared, to_cents('500'))
        self.assertEqual(november_balance, to_cents('500'))

    def test_d5_protected_period_remains_protected(self):
        file = self.make_file('Edge D5 Protected Period Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10, reference='D5-DEP')
        actual = to_cents('1000')
        save_reconciliation_record(
            month_end=NOV30, trust_account_balance_cents=actual,
            upload=SimpleUploadedFile(
                'd5-evidence.pdf', b'%PDF-1.4 evidence',
                content_type='application/pdf',
            ),
            actor=self.admin,
        )
        lock_period(NOV30, actor=self.admin)
        with self.assertRaisesRegex(ValueError, 'locked'):
            self._deposit(
                file, '100', payer='Customer B', received=NOV20, deposited=NOV20,
                cleared=NOV20, reference='D5-LATE',
            )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))

    def test_d6_conditional_refund_recipient_restriction_enforced(self):
        file = self.make_file('Edge D6 Refund Recipient Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10, reference='D6-DEP')
        with self.assertRaisesRegex(ValueError, 'original depositor'):
            self._refund(
                file, '500', 'Someone Else', date_paid=NOV12, reference='D6-REF',
            )
        self.assertEqual(file.trust_payouts.count(), 0)

    def test_d7_builder_lawyer_validation_remains_enforced(self):
        file = self.make_file(
            'Edge D7 Builder Lawyer Road', representation='buyer', deal_type='new_home',
        )
        add_billing_side(file, 'buyer', '14285.71')
        self.post_builder_balance(file, '20000', received=NOV10, deposited=NOV10,
                                  cleared=NOV10, reference='D7-DEP')
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000',
                'paid_to': 'Builder Lawyer LLP', 'method': 'cheque',
                'date_paid': NOV12.isoformat(), 'reference': 'D7-EX',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "Please add the builder's lawyer under the Contacts tab",
        )
        self.assertFalse(file.trust_payouts.exists())

    def test_d8_non_trust_commission_receipt_restrictions_remain(self):
        file = self.make_file(
            'Edge D8 Non Trust Receipts Road', representation='buyer',
        )
        add_billing_side(file, 'buyer', '14285.71')
        add_billing_side(file, 'seller', '0')
        from transactions.models import NonTrustReceipt
        NonTrustReceipt.objects.create(
            file=file, source='other', amount_cents=to_cents('15000'),
            received_on=date(2026, 11, 10), payer='Unrelated',
            payment_method='e_transfer', reference='D8-OTHER', created_by=self.admin,
        )
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(
            transaction_workflow(file), 'buyer_resale',
        )
        from transactions.services import buyer_commission_collection_summary
        collection = buyer_commission_collection_summary(file, expected_cents=to_cents('15000'))
        self.assertEqual(collection['eligible_received_cents'], 0)
        self.assertFalse(collection['collection_complete'])

    def test_d9_audit_command_detects_new_inconsistencies_and_is_read_only(self):
        bad_file = self.make_file('Edge D9 Bad Adjustment Audit Road')
        self._deposit(bad_file, '1000', payer='Private Customer A', cleared=NOV10, reference='D9-CLR')
        self._deposit(bad_file, '800', payer='Private Customer B', cleared=None, reference='D9-UNC')
        self._refund(bad_file, '500', 'Private Customer A', date_paid=NOV12, reference='D9-REF')
        # Bypass validation to represent pre-existing historical bad data.
        TrustDeposit.objects.create(
            file=bad_file, amount_cents=to_cents('-750'),
            date_received=NOV11, date_deposited=NOV11,
            payer='Office adjustment', method='cheque', reference='D9-BAD-ADJ',
            notes='Historical invalid adjustment', created_by=self.admin,
        )
        buyer_file = self.make_file(
            'Edge D9 Buyer Reversal Audit Road', representation='buyer',
        )
        self._deposit(buyer_file, '1000', payer='Buyer Depositor', cleared=NOV10, reference='D9-BUY-DEP')
        self._refund(buyer_file, '500', 'Buyer Depositor', date_paid=NOV12, reference='D9-BUY-REF')
        # An unlinked reversal-looking credit represents historical double-count risk.
        TrustDeposit.objects.create(
            file=buyer_file, amount_cents=to_cents('500'),
            date_received=NOV16, date_deposited=NOV16, date_cleared=NOV16,
            payer='Buyer Depositor', method='other', reference='REV-9999',
            notes='Unlinked historical reversal credit', created_by=self.admin,
        )
        counts_before = {
            model: model.objects.count()
            for model in (
                TrustDeposit, TrustBalancePayment, TrustPayout,
                TrustRefundAllocation, TrustFileProfile, TrustPeriodLock, AuditLog,
            )
        }
        values_before = list(
            TrustDeposit.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'date_received', 'date_deposited',
                'date_cleared', 'payer', 'reference',
            )
        )
        statuses_before = list(
            TrustFileProfile.objects.order_by('pk').values_list(
                'pk', 'status', 'hold_reason',
            )
        )
        out = io.StringIO()
        call_command(
            'audit_trust_integrity', as_of=NOV30.isoformat(), stdout=out,
        )
        output = out.getvalue()
        self.assertEqual(
            counts_before,
            {
                model: model.objects.count()
                for model in (
                    TrustDeposit, TrustBalancePayment, TrustPayout,
                    TrustRefundAllocation, TrustFileProfile, TrustPeriodLock,
                    AuditLog,
                )
            },
        )
        self.assertEqual(
            values_before,
            list(TrustDeposit.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'date_received', 'date_deposited',
                'date_cleared', 'payer', 'reference',
            )),
        )
        self.assertEqual(
            statuses_before,
            list(TrustFileProfile.objects.order_by('pk').values_list(
                'pk', 'status', 'hold_reason',
            )),
        )
        self.assertIn('READ-ONLY', output)
        self.assertIn('Negative adjustment(s)', output)
        self.assertIn('historical cleared-funds overdraft', output)
        self.assertIn('masked by a positive posted trust balance', output)
        self.assertIn('Unresolved financial shortfall', output)
        self.assertIn('Unlinked payout reversal credit', output)
        self.assertIn('No database records were created, changed, unlocked or approved.', output)
        self.assertNotIn('Private Customer A', output)

    def test_d10_agent_permissions_unchanged(self):
        file = self.make_file('Edge D10 Agent Permissions Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10, reference='D10-DEP')
        from django.test import Client
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['tab'], 'details')
        self.assertFalse(page.context['trust_visible'])
        for url in (
            f'/files/{file.pk}/trust/deposit/',
            f'/files/{file.pk}/trust/balance/',
            f'/files/{file.pk}/trust/payout/',
            f'/files/{file.pk}/trust/profile/',
            f'/files/{file.pk}/trust/hold/',
        ):
            response = agent_client.post(url, {})
            self.assertIn(response.status_code, {302, 403})
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
